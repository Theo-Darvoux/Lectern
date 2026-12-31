"""OOXML, ODF and EPUB validation and metadata stripping."""

import logging
import posixpath
import re
import xml.etree.ElementTree as StdET
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

import mutagen
from defusedxml import ElementTree as SafeET

from app.config import settings
from app.core.media.mimetypes import ZIP_MIME_TYPES
from app.core.security.async_utils import shielded_to_thread as _shielded_to_thread
from app.core.security.file_security._concurrency import (
    image_guard,
)
from app.core.security.file_security.contracts.sanitizer import FileSanitizer
from app.core.security.file_security.errors import (
    SanitizationError,
    UnsafeFileError,
)
from app.core.security.file_security.formats.svg import _decode_css_escapes, check_svg_safety
from app.core.security.file_security.formats.zip import (
    _ZIP_MAX_ENTRIES,
    _ZIP_MAX_ENTRY_BYTES,
    _ZIP_MAX_TOTAL_BYTES,
    _ZIP_MAX_TOTAL_NAME_CHARS,
    _ZIP_MAX_TRANSFORM_BYTES,
    _canonical_zip_name,
    _read_zip_entry_bounded,
    _sanitize_embedded_image,
    _sanitize_zip_entry_name,
    _sanitized_zip_info,
    _validate_zip_info,
    _validate_zip_name_conflicts,
)
from app.core.security.processing_paths import (
    make_processing_temp_path as _make_temp_path,
)

logger = logging.getLogger(__name__)


_ODF_MIME_PREFIX = "application/vnd.oasis.opendocument."
_EPUB_PRIVATE_ELEMENTS = frozenset(
    {"creator", "contributor", "publisher", "date", "rights", "description", "subject"}
)
_EPUB_PRIVATE_META_NAMES = frozenset(
    {"author", "creator", "contributor", "publisher", "rights", "description", "subject"}
)
_MAX_PACKAGE_XML_BYTES = 1 * 1024 * 1024
_MAX_EPUB_TEXT_BYTES = 8 * 1024 * 1024
_MAX_EMBEDDED_SVG_BYTES = 8 * 1024 * 1024
_OOXML_EMBEDDINGS_DIRECTORY = "embeddings"
_OOXML_ACTIVE_DIRECTORIES = frozenset({"activex", _OOXML_EMBEDDINGS_DIRECTORY})
_OOXML_ACTIVE_RELATIONSHIPS = ("/vbaproject", "/control", "/activexcontrolbinary")
_DDE_FIELDS = frozenset({"dde", "ddeauto"})
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_XML_STARTS = (b"<", b"\xef\xbb\xbf<", b"\xff\xfe<\x00", b"\xfe\xff\x00<")
_OOXML_ACTIVE_FILES = frozenset({"vbaproject.bin", "vbadata.xml"})
_ALLOWED_HYPERLINK_SCHEMES = frozenset({"http", "https", "mailto"})
_PACKAGE_SUFFIXES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
    "application/epub+zip": ".epub",
}
_OOXML_MIME_BY_SUFFIX = {
    suffix: mime for mime, suffix in _PACKAGE_SUFFIXES.items() if "openxmlformats" in mime
}
_PACKAGE_IMAGE_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".webp", ".bmp"}
)
_EPUB_IMAGE_MEDIA_TYPES = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/gif": "GIF",
    "image/webp": "WEBP",
    "image/tiff": "TIFF",
    "image/bmp": "BMP",
}
_EPUB_MARKUP_MEDIA_TYPES = frozenset({"application/xhtml+xml", "text/html"})
_EPUB_MARKUP_EXTENSIONS = frozenset({".xhtml", ".html", ".htm"})
_EPUB_CSS_MEDIA_TYPES = frozenset({"text/css"})
_EPUB_MEDIA_TYPES = {
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/flac": ".flac",
    "audio/wav": ".wav",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}
_PACKAGE_MEDIA_EXTENSIONS = frozenset(
    {".mp3", ".m4a", ".mp4", ".mov", ".aac", ".ogg", ".opus", ".flac", ".wav", ".wma", ".wmv"}
)
_UNSUPPORTED_EMBEDDED_MEDIA_EXTENSIONS = frozenset({".webm", ".avi"})
_EPUB_BLOCKED_PROPERTIES = frozenset({"scripted", "remote-resources"})
_EPUB_BLOCKED_ELEMENTS = frozenset({"script", "iframe", "object", "embed", "foreignobject", "form"})
_DANGEROUS_URI_RE = re.compile(
    r"^(?:javascript|vbscript|data\s*:\s*(?:text/html|application/))",
    re.IGNORECASE,
)


def _validate_external_hyperlink_target(target: str, *, context: str) -> None:
    """Permit only explicitly enabled, browser-safe external hyperlink schemes."""
    parsed = urlsplit(target)
    scheme = parsed.scheme.casefold()
    if (
        not settings.allow_external_document_links
        or scheme not in _ALLOWED_HYPERLINK_SCHEMES
        or (scheme in {"http", "https"} and not parsed.netloc)
        or (scheme == "mailto" and not parsed.path)
        or any(ord(char) < 0x20 for char in target)
    ):
        raise UnsafeFileError(f"{context} contains a prohibited external hyperlink target")


def _parse_package_xml(data: bytes, description: str):
    """Parse security-sensitive package XML and normalize parser failures."""
    try:
        return SafeET.fromstring(data)
    except Exception as exc:
        raise SanitizationError(f"Malformed {description} XML") from exc


def _resolve_epub_href(opf_name: str, href: str) -> str:
    parsed = urlsplit(href)
    if parsed.scheme or parsed.netloc:
        raise UnsafeFileError(f"EPUB manifest contains an external resource: '{href}'")
    decoded_path = unquote(parsed.path)
    if not decoded_path:
        raise SanitizationError("EPUB manifest contains an empty resource path")
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(opf_name), decoded_path))
    if joined.startswith("../") or joined == ".." or joined.startswith("/"):
        raise UnsafeFileError(f"EPUB manifest resource escapes the package: '{href}'")
    return _sanitize_zip_entry_name(joined).casefold()


def _strip_epub_package_metadata(
    data: bytes,
    opf_name: str = "package.opf",
) -> tuple[bytes, dict[str, str]]:
    """Strip private OPF metadata and return its validated manifest mapping."""

    if len(data) > _MAX_PACKAGE_XML_BYTES:
        raise SanitizationError("EPUB package metadata is too large")
    root = _parse_package_xml(data, "EPUB package")
    manifest: dict[str, str] = {}
    manifest_ids: set[str] = set()

    for parent in root.iter():
        for child in list(parent):
            local_name = child.tag.rsplit("}", 1)[-1].lower()
            if local_name in _EPUB_PRIVATE_ELEMENTS:
                parent.remove(child)
                continue
            if local_name == "meta":
                name = (child.attrib.get("name") or child.attrib.get("property") or "").lower()
                if any(private_name in name for private_name in _EPUB_PRIVATE_META_NAMES):
                    parent.remove(child)
                    continue
            if local_name != "item":
                continue

            item_id = child.attrib.get("id", "").strip()
            href = child.attrib.get("href", "").strip()
            media_type = child.attrib.get("media-type", "").strip().casefold()
            properties = frozenset(child.attrib.get("properties", "").casefold().split())
            if not item_id or not href or not media_type:
                raise SanitizationError("EPUB manifest item is missing id, href, or media-type")
            if properties & _EPUB_BLOCKED_PROPERTIES:
                blocked = ", ".join(sorted(properties & _EPUB_BLOCKED_PROPERTIES))
                raise UnsafeFileError(f"EPUB manifest item uses prohibited properties: {blocked}")
            if item_id in manifest_ids:
                raise SanitizationError(f"EPUB manifest contains duplicate id '{item_id}'")
            manifest_ids.add(item_id)
            resource_name = _resolve_epub_href(opf_name, href)
            if resource_name in manifest:
                raise SanitizationError(f"EPUB manifest contains duplicate resource '{href}'")
            manifest[resource_name] = media_type

    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1].casefold() != "itemref":
            continue
        idref = element.attrib.get("idref", "").strip()
        if not idref or idref not in manifest_ids:
            raise SanitizationError(f"EPUB spine references unknown manifest id '{idref}'")

    return StdET.tostring(root, encoding="utf-8", xml_declaration=True), manifest


def _validate_epub_css(data: bytes, entry_name: str) -> None:
    try:
        css = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SanitizationError(f"EPUB CSS '{entry_name}' is not valid UTF-8") from exc
    normalized = _decode_css_escapes(re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)).casefold()
    if "@import" in normalized or "expression(" in normalized:
        raise UnsafeFileError(f"EPUB CSS '{entry_name}' contains prohibited active content")
    if "javascript:" in normalized or "vbscript:" in normalized or "data:text/html" in normalized:
        raise UnsafeFileError(f"EPUB CSS '{entry_name}' contains a dangerous URI")
    for match in re.finditer(r"url\s*\((.*?)\)", normalized, flags=re.DOTALL):
        target = match.group(1).strip().strip("\"'")
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc or target.startswith("//"):
            raise UnsafeFileError(f"EPUB CSS '{entry_name}' references an external resource")


def _validate_epub_markup(data: bytes, entry_name: str) -> None:
    root = _parse_package_xml(data, f"EPUB markup '{entry_name}'")
    for element in root.iter():
        local = element.tag.rsplit("}", 1)[-1].casefold()
        if local in _EPUB_BLOCKED_ELEMENTS:
            raise UnsafeFileError(f"EPUB markup '{entry_name}' contains <{local}>")
        for raw_name, raw_value in element.attrib.items():
            name = raw_name.rsplit("}", 1)[-1].casefold()
            value = _decode_css_escapes(raw_value.strip())
            if name.startswith("on"):
                raise UnsafeFileError(f"EPUB markup '{entry_name}' contains an event handler")
            if _DANGEROUS_URI_RE.match(value):
                raise UnsafeFileError(f"EPUB markup '{entry_name}' contains a dangerous URI")
            if name == "style":
                _validate_epub_css(value.encode(), entry_name)
            resource_attribute = name in {"src", "poster", "data", "action"} or (
                name == "href" and local not in {"a", "area"}
            )
            if resource_attribute:
                parsed = urlsplit(value)
                if parsed.scheme or parsed.netloc or value.startswith("//"):
                    raise UnsafeFileError(
                        f"EPUB markup '{entry_name}' references an external resource"
                    )
            elif name == "href" and local in {"a", "area"}:
                parsed = urlsplit(value)
                if parsed.scheme or parsed.netloc or value.startswith("//"):
                    _validate_external_hyperlink_target(
                        value,
                        context=f"EPUB markup '{entry_name}'",
                    )
        if local == "style" and element.text:
            _validate_epub_css(element.text.encode(), entry_name)
        if local == "meta" and element.attrib.get("http-equiv", "").casefold() == "refresh":
            raise UnsafeFileError(f"EPUB markup '{entry_name}' contains meta refresh")


def _validate_odf_xml_stream(source, description: str) -> None:
    """Reject ODF script/event payloads while allowing the standard empty scripts container."""

    blocked_elements = {"script", "event-listener", "binary-data"}
    try:
        for event, element in SafeET.iterparse(source, events=("start", "end")):
            if event == "start":
                local = element.tag.rsplit("}", 1)[-1].casefold()
                if local in blocked_elements or local.startswith("dde-"):
                    raise UnsafeFileError(
                        f"ODF {description} contains prohibited <{local}> content"
                    )
                for raw_name, raw_value in element.attrib.items():
                    name = raw_name.rsplit("}", 1)[-1].casefold()
                    value = raw_value.strip().casefold()
                    if name.startswith("on") or "macro" in name:
                        raise UnsafeFileError(f"ODF {description} contains a macro/event attribute")
                    if value.startswith(("macro:", "vnd.sun.star.script:")):
                        raise UnsafeFileError(f"ODF {description} contains a script URI")
                    if name == "href":
                        parsed = urlsplit(value)
                        if parsed.scheme or parsed.netloc or value.startswith("//"):
                            if local != "a":
                                raise UnsafeFileError(
                                    f"ODF {description} references an external resource"
                                )
                            _validate_external_hyperlink_target(
                                raw_value.strip(),
                                context=f"ODF {description}",
                            )
            elif event == "end":
                element.clear()
    except (UnsafeFileError, SanitizationError):
        raise
    except Exception as exc:
        raise SanitizationError(f"Malformed ODF {description} XML") from exc


def _sanitize_embedded_media(
    data: bytes,
    entry_name: str,
    *,
    suffix_override: str | None = None,
) -> bytes:
    """Remove tags from supported embedded media without transcoding payload data."""

    suffix = (suffix_override or Path(entry_name).suffix).casefold()
    if suffix in _UNSUPPORTED_EMBEDDED_MEDIA_EXTENSIONS:
        raise UnsafeFileError(f"Embedded media format '{suffix}' is not safely sanitizable")
    if suffix not in _PACKAGE_MEDIA_EXTENSIONS:
        return data

    temp_path = _make_temp_path(suffix=suffix)
    try:
        temp_path.write_bytes(data)
        media_loaders = {
            ".mp3": lambda path: __import__("mutagen.mp3", fromlist=["MP3"]).MP3(path),
            ".flac": lambda path: __import__("mutagen.flac", fromlist=["FLAC"]).FLAC(path),
            ".ogg": lambda path: __import__("mutagen.oggvorbis", fromlist=["OggVorbis"]).OggVorbis(
                path
            ),
            ".opus": lambda path: __import__("mutagen.oggopus", fromlist=["OggOpus"]).OggOpus(path),
            ".wav": lambda path: __import__("mutagen.wave", fromlist=["WAVE"]).WAVE(path),
            ".mp4": lambda path: __import__("mutagen.mp4", fromlist=["MP4"]).MP4(path),
            ".m4a": lambda path: __import__("mutagen.mp4", fromlist=["MP4"]).MP4(path),
            ".mov": lambda path: __import__("mutagen.mp4", fromlist=["MP4"]).MP4(path),
            ".aac": lambda path: __import__("mutagen.aac", fromlist=["AAC"]).AAC(path),
            ".wma": lambda path: __import__("mutagen.asf", fromlist=["ASF"]).ASF(path),
            ".wmv": lambda path: __import__("mutagen.asf", fromlist=["ASF"]).ASF(path),
        }
        loader = media_loaders.get(suffix)
        media = loader(str(temp_path)) if loader is not None else mutagen.File(str(temp_path))
        if media is None:
            raise SanitizationError(f"Embedded media '{entry_name}' could not be validated")
        if media.tags is not None:
            media.delete()
            media.save()
        return temp_path.read_bytes()
    except (UnsafeFileError, SanitizationError):
        raise
    except Exception as exc:
        raise SanitizationError(f"Failed to sanitize embedded media '{entry_name}'") from exc
    finally:
        temp_path.unlink(missing_ok=True)


def _is_ooxml_active_content(path: str) -> bool:
    """Return whether an OOXML entry can execute or embed active content."""
    parts = path.casefold().split("/")
    return parts[-1] in _OOXML_ACTIVE_FILES or any(
        part in _OOXML_ACTIVE_DIRECTORIES for part in parts
    )


def _is_embedded_ooxml_package(path: str) -> bool:
    """Whether an entry is the workbook behind a native chart, or an embedded document."""
    parts = path.casefold().split("/")
    return (
        len(parts) >= 2
        and parts[-2] == _OOXML_EMBEDDINGS_DIRECTORY
        and Path(parts[-1]).suffix in _OOXML_MIME_BY_SUFFIX
    )


def _sanitize_embedded_package(data: bytes, entry_name: str) -> bytes:
    suffix = Path(entry_name).suffix.casefold()
    source_path = _make_temp_path(suffix=suffix)
    clean_path = _make_temp_path(suffix=suffix)
    try:
        source_path.write_bytes(data)
        _zip_strip_file(
            source_path, clean_path, _OOXML_MIME_BY_SUFFIX[suffix], allow_embedded_packages=False
        )
        return clean_path.read_bytes()
    finally:
        source_path.unlink(missing_ok=True)
        clean_path.unlink(missing_ok=True)


def _relationship_attribute(relationship, name: str) -> str:
    wanted = name.casefold()
    return next(
        (
            value
            for attribute_name, value in relationship.attrib.items()
            if attribute_name.rsplit("}", 1)[-1].casefold() == wanted
        ),
        "",
    )


def _reject_unsafe_ooxml_relationships(data: bytes, entry_name: str) -> None:
    """Reject active content, and external resources except allowed hyperlink schemes."""
    root = _parse_package_xml(data, f"OOXML relationship file '{entry_name}'")
    for relationship in root.iter():
        if relationship.tag.rsplit("}", 1)[-1].casefold() != "relationship":
            continue
        relationship_type = _relationship_attribute(relationship, "type")
        if relationship_type.casefold().endswith(_OOXML_ACTIVE_RELATIONSHIPS):
            raise UnsafeFileError(
                f"OOXML relationship file '{entry_name}' references prohibited active content"
            )
        if _relationship_attribute(relationship, "targetmode").strip().casefold() != "external":
            continue

        target = _relationship_attribute(relationship, "target").strip()
        if not relationship_type.casefold().endswith("/hyperlink"):
            raise UnsafeFileError(
                f"OOXML relationship file '{entry_name}' contains a prohibited external relationship"
            )

        _validate_external_hyperlink_target(
            target,
            context=f"OOXML relationship file '{entry_name}'",
        )


def _strip_xlsx_external_link_references(data: bytes, entry_name: str) -> bytes:
    """Remove package references to stripped XLSX external-workbook links."""

    root = _parse_package_xml(data, f"OOXML package part '{entry_name}'")
    normalized_name = entry_name.casefold()

    modified = False
    for parent in root.iter():
        for child in list(parent):
            local_name = child.tag.rsplit("}", 1)[-1].casefold()
            remove = False
            if normalized_name == "xl/workbook.xml":
                remove = local_name == "externalreferences"
            elif normalized_name == "xl/_rels/workbook.xml.rels":
                relationship_type = _relationship_attribute(child, "type").casefold()
                remove = local_name == "relationship" and relationship_type.endswith(
                    "/externallink"
                )
            elif normalized_name == "[content_types].xml":
                part_name = _relationship_attribute(child, "partname").strip().casefold()
                remove = local_name == "override" and part_name.startswith("/xl/externallinks/")
            if remove:
                parent.remove(child)
                modified = True

    if not modified:
        return data

    if "}" in root.tag and root.tag.startswith("{"):
        ns = root.tag[1:].split("}", 1)[0]
        StdET.register_namespace("", ns)

    return StdET.tostring(root, encoding="utf-8", xml_declaration=True)


def _reject_dde_field(instruction: str, description: str) -> None:
    words = instruction.replace('"', " ").split(maxsplit=1)
    if words and words[0].casefold() in _DDE_FIELDS:
        raise UnsafeFileError(f"{description} contains a DDE field")


def _validate_xml_stream(source, description: str) -> None:
    """Stream-parse XML to reject entities, DTDs, malformed parts and Word DDE fields."""

    # Word splits a field instruction over several runs, and fields can be nested.
    open_fields: list[str] = []
    try:
        for _event, element in SafeET.iterparse(source, events=("end",)):
            local = element.tag.rsplit("}", 1)[-1]
            if local == "instrText":
                if open_fields:
                    open_fields[-1] += element.text or ""
                else:
                    _reject_dde_field(element.text or "", description)
            elif local == "fldSimple":
                _reject_dde_field(_relationship_attribute(element, "instr"), description)
            elif local == "fldChar":
                kind = _relationship_attribute(element, "fldCharType")
                if kind == "begin":
                    open_fields.append("")
                elif open_fields:
                    _reject_dde_field(open_fields[-1], description)
                    if kind == "end":
                        open_fields.pop()
            element.clear()
        for instruction in open_fields:
            _reject_dde_field(instruction, description)
    except UnsafeFileError:
        raise
    except Exception as exc:
        raise SanitizationError(f"Malformed {description} XML") from exc


def _zip_strip_file(
    file_path: Path,
    new_path: Path,
    mime_type: str | None = None,
    *,
    allow_embedded_packages: bool = True,
) -> None:
    """Validate and deterministically rewrite an OOXML, ODF, or EPUB package."""

    try:
        with (
            zipfile.ZipFile(file_path, "r") as source_archive,
            zipfile.ZipFile(new_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as output_archive,
        ):
            items = source_archive.infolist()
            if len(items) > _ZIP_MAX_ENTRIES:
                raise SanitizationError(
                    f"ZIP archive contains too many entries (max {_ZIP_MAX_ENTRIES})"
                )
            if sum(item.file_size for item in items) > _ZIP_MAX_TOTAL_BYTES:
                raise SanitizationError("ZIP archive uncompressed content is too large")

            is_odf = bool(mime_type and mime_type.startswith(_ODF_MIME_PREFIX))
            is_epub = mime_type == "application/epub+zip"
            is_ooxml = not is_odf and not is_epub
            if is_epub or is_odf:
                items.sort(key=lambda item: _sanitize_zip_entry_name(item.filename) != "mimetype")

            validated_items: list[tuple[zipfile.ZipInfo, str, str, bool]] = []
            total_name_chars = 0
            for item in items:
                try:
                    _validate_zip_info(item)
                except ValueError as exc:
                    raise SanitizationError(str(exc)) from exc
                safe_name = _sanitize_zip_entry_name(item.filename)
                is_dir = item.is_dir() or safe_name.endswith("/")
                if is_dir and not safe_name.endswith("/"):
                    safe_name = f"{safe_name}/"
                total_name_chars += len(_canonical_zip_name(safe_name))
                if total_name_chars > _ZIP_MAX_TOTAL_NAME_CHARS:
                    raise SanitizationError(
                        "ZIP archive entry names exceed aggregate character limit "
                        f"({_ZIP_MAX_TOTAL_NAME_CHARS})"
                    )
                normalized_name = safe_name.casefold()
                is_embedded_package = allow_embedded_packages and _is_embedded_ooxml_package(
                    safe_name
                )
                if is_ooxml and _is_ooxml_active_content(safe_name) and not is_embedded_package:
                    raise UnsafeFileError(
                        f"OOXML package contains prohibited active content: '{safe_name}'"
                    )
                validated_items.append((item, safe_name, normalized_name, is_dir))

            try:
                _validate_zip_name_conflicts(
                    (safe_name, is_dir)
                    for _item, safe_name, _normalized_name, is_dir in validated_items
                )
            except ValueError as exc:
                raise SanitizationError(str(exc)) from exc

            if is_epub or is_odf:
                mimetype_items = [
                    item
                    for item, _safe_name, normalized_name, is_dir in validated_items
                    if normalized_name == "mimetype" and not is_dir
                ]
                if len(mimetype_items) != 1:
                    raise SanitizationError("Package must contain exactly one mimetype entry")
                with source_archive.open(mimetype_items[0]) as source:
                    declared_mimetype = source.read(256)
                if declared_mimetype != (mime_type or "").encode("ascii"):
                    raise SanitizationError(
                        "Package mimetype entry does not match detected MIME type"
                    )

            epub_manifest: dict[str, str] = {}
            epub_opf_outputs: dict[str, bytes] = {}
            if is_epub:
                for item, safe_name, normalized_name, is_dir in validated_items:
                    if is_dir or Path(safe_name).suffix.casefold() != ".opf":
                        continue
                    with source_archive.open(item) as source:
                        package_data = source.read(_MAX_PACKAGE_XML_BYTES + 1)
                    if len(package_data) > _MAX_PACKAGE_XML_BYTES:
                        raise SanitizationError("EPUB package metadata is too large")
                    stripped_opf, manifest = _strip_epub_package_metadata(
                        package_data,
                        safe_name,
                    )
                    overlap = set(epub_manifest) & set(manifest)
                    if overlap:
                        raise SanitizationError(
                            f"EPUB manifests declare the same resource: {sorted(overlap)[0]}"
                        )
                    epub_manifest.update(manifest)
                    epub_opf_outputs[normalized_name] = stripped_opf

            total_actual = 0
            for item, safe_name, normalized_name, is_dir in validated_items:
                if normalized_name.startswith(("docprops/", "basic/", "scripts/")) or (
                    is_odf and normalized_name == "meta.xml"
                ):
                    continue
                # Spreadsheet formulas may retain links to workbooks on the
                # author's machine. They are not needed to display the cached
                # values, and retaining them would leak paths or trigger remote
                # access. Remove the external-link package parts and their
                # references instead of rejecting an otherwise safe workbook.
                if is_ooxml and normalized_name.startswith("xl/externallinks/"):
                    continue

                if is_dir:
                    output_archive.writestr(
                        _sanitized_zip_info(
                            safe_name,
                            compress_type=zipfile.ZIP_STORED,
                            is_dir=True,
                        ),
                        b"",
                    )
                    continue

                extension = Path(safe_name).suffix.casefold()
                new_info = _sanitized_zip_info(
                    safe_name,
                    compress_type=(
                        zipfile.ZIP_STORED if safe_name == "mimetype" else zipfile.ZIP_DEFLATED
                    ),
                )

                if is_epub and extension == ".opf":
                    package_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_MAX_PACKAGE_XML_BYTES,
                    )
                    total_actual += len(package_data)
                    output_archive.writestr(new_info, epub_opf_outputs[normalized_name])
                    continue

                if is_ooxml and (
                    extension == ".rels" or Path(safe_name).name.casefold() == ".rels"
                ):
                    relationship_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_MAX_PACKAGE_XML_BYTES,
                    )
                    total_actual += len(relationship_data)
                    if len(relationship_data) > _MAX_PACKAGE_XML_BYTES:
                        raise SanitizationError(
                            f"OOXML relationship file '{safe_name}' is too large"
                        )
                    if normalized_name == "xl/_rels/workbook.xml.rels":
                        relationship_data = _strip_xlsx_external_link_references(
                            relationship_data,
                            safe_name,
                        )
                    _reject_unsafe_ooxml_relationships(relationship_data, safe_name)
                    output_archive.writestr(new_info, relationship_data)
                    continue

                if is_ooxml and normalized_name in {"xl/workbook.xml", "[content_types].xml"}:
                    package_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_MAX_PACKAGE_XML_BYTES,
                    )
                    total_actual += len(package_data)
                    output_archive.writestr(
                        new_info,
                        _strip_xlsx_external_link_references(package_data, safe_name),
                    )
                    continue

                if is_ooxml and _is_embedded_ooxml_package(safe_name):
                    embedded_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_ZIP_MAX_TRANSFORM_BYTES,
                    )
                    total_actual += len(embedded_data)
                    output_archive.writestr(
                        new_info, _sanitize_embedded_package(embedded_data, safe_name)
                    )
                    continue

                declared_media = epub_manifest.get(normalized_name) if is_epub else None
                if declared_media in _EPUB_MARKUP_MEDIA_TYPES or (
                    is_epub and extension in _EPUB_MARKUP_EXTENSIONS
                ):
                    markup_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_MAX_EPUB_TEXT_BYTES,
                    )
                    total_actual += len(markup_data)
                    _validate_epub_markup(markup_data, safe_name)
                    output_archive.writestr(new_info, markup_data)
                    continue

                if declared_media in _EPUB_CSS_MEDIA_TYPES or (is_epub and extension == ".css"):
                    css_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_MAX_EPUB_TEXT_BYTES,
                    )
                    total_actual += len(css_data)
                    _validate_epub_css(css_data, safe_name)
                    output_archive.writestr(new_info, css_data)
                    continue

                declared_media_suffix = (
                    _EPUB_MEDIA_TYPES.get(declared_media or "") if is_epub else None
                )
                if (
                    declared_media_suffix is not None
                    or extension in _PACKAGE_MEDIA_EXTENSIONS
                    or extension in _UNSUPPORTED_EMBEDDED_MEDIA_EXTENSIONS
                ):
                    media_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_ZIP_MAX_TRANSFORM_BYTES,
                    )
                    total_actual += len(media_data)
                    sanitized_media = _sanitize_embedded_media(
                        media_data,
                        safe_name,
                        suffix_override=declared_media_suffix,
                    )
                    new_info.compress_type = zipfile.ZIP_STORED
                    output_archive.writestr(new_info, sanitized_media)
                    continue

                expected_image_format = (
                    _EPUB_IMAGE_MEDIA_TYPES.get(declared_media or "") if is_epub else None
                )
                if expected_image_format is not None or extension in _PACKAGE_IMAGE_EXTENSIONS:
                    image_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_ZIP_MAX_TRANSFORM_BYTES,
                    )
                    total_actual += len(image_data)
                    try:
                        sanitized_image = _sanitize_embedded_image(
                            image_data,
                            safe_name,
                            expected_format=expected_image_format,
                        )
                    except ValueError as exc:
                        raise SanitizationError(str(exc)) from exc
                    new_info.compress_type = zipfile.ZIP_STORED
                    output_archive.writestr(new_info, sanitized_image)
                    continue

                if declared_media == "image/svg+xml" or extension == ".svg":
                    svg_data = _read_zip_entry_bounded(
                        source_archive,
                        item,
                        total_actual,
                        max_entry_bytes=_MAX_EMBEDDED_SVG_BYTES,
                    )
                    total_actual += len(svg_data)
                    check_svg_safety(svg_data, safe_name)
                    output_archive.writestr(new_info, svg_data)
                    continue

                with source_archive.open(item) as source:
                    head = source.read(len(_OLE_MAGIC))
                # Office finds a part through its relationships, whatever its name is.
                if is_ooxml and head == _OLE_MAGIC:
                    raise UnsafeFileError(
                        f"OOXML package contains prohibited active content: '{safe_name}'"
                    )
                # Legacy VML drawings are not always well-formed XML.
                is_renamed_xml = is_ooxml and extension != ".vml" and head.startswith(_XML_STARTS)
                if extension == ".xml" or is_renamed_xml:
                    with source_archive.open(item) as xml_source:
                        if is_odf:
                            _validate_odf_xml_stream(xml_source, f"part '{safe_name}'")
                        else:
                            _validate_xml_stream(xml_source, f"package part '{safe_name}'")

                written = 0
                with (
                    source_archive.open(item) as source,
                    output_archive.open(new_info, "w") as dest,
                ):
                    while chunk := source.read(65536):
                        written += len(chunk)
                        total_actual += len(chunk)
                        if written > _ZIP_MAX_ENTRY_BYTES:
                            raise SanitizationError(
                                f"ZIP entry '{item.filename}' expanded beyond limit"
                            )
                        if total_actual > _ZIP_MAX_TOTAL_BYTES:
                            raise SanitizationError(
                                "ZIP archive actual uncompressed content exceeds total limit"
                            )
                        dest.write(chunk)
    except (UnsafeFileError, SanitizationError):
        raise
    except Exception as exc:
        raise SanitizationError("Failed to validate and sanitize document package") from exc


async def _strip_ooxml_from_path(file_path: Path, mime_type: str | None = None) -> Path:
    """Rewrite a document package and remove partial output on every failure."""

    suffix = _PACKAGE_SUFFIXES.get(mime_type or "", file_path.suffix or ".zip")
    new_path = _make_temp_path(suffix=suffix)
    try:
        async with image_guard():
            await _shielded_to_thread(_zip_strip_file, file_path, new_path, mime_type)
        return new_path
    except BaseException:
        new_path.unlink(missing_ok=True)
        raise


class PackageSanitizer(FileSanitizer):
    fail_closed = True

    def handles(self, mime_type: str) -> bool:
        return mime_type in ZIP_MIME_TYPES

    async def strip(self, file_path: Path, mime_type: str) -> Path:
        return await _strip_ooxml_from_path(file_path, mime_type)
