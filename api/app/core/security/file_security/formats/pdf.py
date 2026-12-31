"""PDF security checks and metadata stripping."""

import logging
from pathlib import Path
from typing import Final, cast
from urllib.parse import urlsplit

import pikepdf

from app.config import settings
from app.core.security.async_utils import shielded_to_thread as _shielded_to_thread
from app.core.security.file_security._concurrency import image_guard
from app.core.security.file_security.contracts.sanitizer import FileSanitizer
from app.core.security.file_security.errors import UnreadableFileError
from app.core.security.file_security.formats.jpeg import strip_jpeg_metadata
from app.core.security.processing_paths import (
    make_processing_temp_path as _make_temp_path,
)

logger = logging.getLogger(__name__)

_PDF_DANGEROUS_ACTION_KEYS = frozenset(
    {
        "/AA",
        "/Launch",
        "/SubmitForm",
        "/ImportData",
    }
)

_PDF_ACTIVE_ANNOTATION_SUBTYPES = frozenset(
    {
        "/3D",
        "/FileAttachment",
        "/Movie",
        "/RichMedia",
        "/Screen",
        "/Sound",
    }
)
_ALLOWED_EXTERNAL_LINK_SCHEMES = frozenset({"http", "https", "mailto"})

MAX_PDF_PAGES: Final[int] = 500
MAX_PDF_TREE_DEPTH: Final[int] = 50
MAX_OUTLINE_DEPTH: Final[int] = 100


def _walk_page_tree_for_actions(page_node: pikepdf.Dictionary, depth: int = 0) -> None:
    """Recursively walk the PDF page tree checking for dangerous actions."""
    if depth > MAX_PDF_TREE_DEPTH:
        raise ValueError("PDF page tree exceeds the maximum safe depth")
    for key in ("/AA", "/Launch", "/SubmitForm", "/ImportData"):
        if pikepdf.Name(key) in page_node:
            raise ValueError(f"PDF page contains dangerous action: {key}")
    if pikepdf.Name("/Kids") in page_node:
        kids = page_node["/Kids"]
        for i in range(len(kids)):
            _walk_page_tree_for_actions(cast(pikepdf.Dictionary, kids[i]), depth + 1)


def _validate_goto_action(action: pikepdf.Dictionary, *, context: str, depth: int = 0) -> None:
    """Allow only local GoTo actions, including every chained /Next action."""
    if depth > MAX_PDF_TREE_DEPTH:
        raise ValueError(f"PDF {context} action chain exceeds the maximum safe depth")
    subtype = str(action.get("/S")) if action.get("/S") is not None else None
    if subtype != "/GoTo":
        raise ValueError(f"PDF {context} contains a dangerous action: {subtype or '/A'}")

    next_action = action.get("/Next")
    if next_action is None:
        return
    if isinstance(next_action, pikepdf.Dictionary):
        _validate_goto_action(next_action, context=context, depth=depth + 1)
        return
    if isinstance(next_action, pikepdf.Array):
        for chained in next_action:
            if not isinstance(chained, pikepdf.Dictionary):
                raise ValueError(f"PDF {context} contains a malformed /Next action")
            _validate_goto_action(chained, context=context, depth=depth + 1)
        return
    raise ValueError(f"PDF {context} contains a malformed /Next action")


def _validate_interactive_action(
    action: pikepdf.Dictionary,
    *,
    context: str,
    depth: int = 0,
) -> None:
    """Allow local navigation and, when configured, safe external hyperlinks."""
    if depth > MAX_PDF_TREE_DEPTH:
        raise ValueError(f"PDF {context} action chain exceeds the maximum safe depth")

    subtype = str(action.get("/S")) if action.get("/S") is not None else None
    if subtype == "/GoTo":
        pass
    elif subtype == "/URI" and settings.allow_external_document_links:
        target = str(action.get("/URI") or "").strip()
        parsed = urlsplit(target)
        scheme = parsed.scheme.casefold()
        if (
            scheme not in _ALLOWED_EXTERNAL_LINK_SCHEMES
            or (scheme in {"http", "https"} and not parsed.netloc)
            or (scheme == "mailto" and not parsed.path)
            or any(ord(char) < 0x20 for char in target)
        ):
            raise ValueError(f"PDF {context} contains a prohibited external hyperlink target")
    else:
        raise ValueError(f"PDF {context} contains a dangerous action: {subtype or '/A'}")

    next_action = action.get("/Next")
    if next_action is None:
        return
    if isinstance(next_action, pikepdf.Dictionary):
        _validate_interactive_action(next_action, context=context, depth=depth + 1)
        return
    if isinstance(next_action, pikepdf.Array):
        for chained in next_action:
            if not isinstance(chained, pikepdf.Dictionary):
                raise ValueError(f"PDF {context} contains a malformed /Next action")
            _validate_interactive_action(chained, context=context, depth=depth + 1)
        return
    raise ValueError(f"PDF {context} contains a malformed /Next action")


def _check_interactive_actions(node: pikepdf.Dictionary, *, context: str) -> None:
    """Reject actions attached to annotations or AcroForm fields."""
    subtype = node.get("/Subtype")
    if subtype is not None and str(subtype) in _PDF_ACTIVE_ANNOTATION_SUBTYPES:
        raise ValueError(f"PDF {context} contains active content: {subtype}")
    if pikepdf.Name("/AA") in node:
        raise ValueError(f"PDF {context} contains a dangerous action: /AA")
    if pikepdf.Name("/A") in node:
        action = node["/A"]
        if not isinstance(action, pikepdf.Dictionary):
            raise ValueError(f"PDF {context} contains a malformed action: /A")
        _validate_interactive_action(action, context=context)


def _walk_form_fields(fields: pikepdf.Array, depth: int = 0) -> None:
    if depth > MAX_PDF_TREE_DEPTH:
        raise ValueError("PDF form field tree exceeds the maximum safe depth")
    for raw_field in fields:
        if not isinstance(raw_field, pikepdf.Dictionary):
            raise ValueError("PDF contains a malformed form field")
        field = cast(pikepdf.Dictionary, raw_field)
        _check_interactive_actions(field, context="form field")
        kids = field.get("/Kids")
        if isinstance(kids, pikepdf.Array):
            _walk_form_fields(kids, depth + 1)


def _outline_link(node: pikepdf.Dictionary, key: str) -> pikepdf.Dictionary | None:
    target = node.get(key)
    if target is None:
        return None
    if not isinstance(target, pikepdf.Dictionary):
        raise ValueError(f"PDF contains a malformed outline link: {key}")
    return cast(pikepdf.Dictionary, target)


def _walk_outline_actions(
    node: pikepdf.Dictionary,
    *,
    strip: bool = False,
    depth: int = 0,
    seen: set[tuple[int, int]] | None = None,
) -> None:
    """Validate or strip actions from ``node``, its following siblings and their children.

    Siblings are followed in a loop: only nesting counts towards the maximum depth.
    """
    if depth > MAX_OUTLINE_DEPTH:
        raise ValueError("PDF outline tree exceeds the maximum safe depth")
    if seen is None:
        seen = set()

    current: pikepdf.Dictionary | None = node
    while current is not None:
        if getattr(current, "is_indirect", False):
            try:
                objgen = (int(current.objgen[0]), int(current.objgen[1]))
                if objgen != (0, 0):
                    if objgen in seen:
                        return
                    seen.add(objgen)
            except (ValueError, TypeError, AttributeError):
                pass

        if strip:
            if "/AA" in current:
                del current["/AA"]
            action = current.get("/A")
            if isinstance(action, pikepdf.Dictionary):
                try:
                    _validate_interactive_action(action, context="outline")
                except ValueError:
                    del current["/A"]
            elif action is not None:
                del current["/A"]
        else:
            _check_interactive_actions(current, context="outline")

        for key in ("/First", "/Last"):
            child = _outline_link(current, key)
            if child is not None:
                _walk_outline_actions(child, strip=strip, depth=depth + 1, seen=seen)
        current = _outline_link(current, "/Next")


def _strip_interactive_actions(node: pikepdf.Dictionary, depth: int = 0) -> None:
    if depth > 50:
        raise ValueError("PDF interactive object tree exceeds the maximum safe depth")
    if "/AA" in node:
        del node["/AA"]
    action = node.get("/A")
    if isinstance(action, pikepdf.Dictionary):
        try:
            _validate_interactive_action(action, context="annotation")
        except ValueError:
            del node["/A"]
    elif action is not None:
        del node["/A"]
    kids = node.get("/Kids")
    if isinstance(kids, pikepdf.Array):
        for raw_child in kids:
            if isinstance(raw_child, pikepdf.Dictionary):
                _strip_interactive_actions(cast(pikepdf.Dictionary, raw_child), depth + 1)


def check_pdf_safety(file_path: Path) -> None:
    """Raise ValueError for PDFs with auto-executing, JavaScript constructs, or excessive pages."""
    try:
        with pikepdf.open(str(file_path), suppress_warnings=True) as pdf:
            if len(pdf.pages) > MAX_PDF_PAGES:
                raise ValueError(
                    f"PDF page count exceeds maximum safe limit ({len(pdf.pages)} > {MAX_PDF_PAGES})"
                )
            root = pdf.Root
            for key in _PDF_DANGEROUS_ACTION_KEYS:
                if pikepdf.Name(key) in root:
                    raise ValueError(
                        f"PDF contains auto-executing action ({key}) and cannot be uploaded."
                    )
            if pikepdf.Name("/OpenAction") in root:
                action = root["/OpenAction"]
                if isinstance(action, pikepdf.Dictionary):
                    try:
                        _validate_goto_action(action, context="/OpenAction")
                    except ValueError as exc:
                        raise ValueError(
                            "PDF contains a dangerous /OpenAction and cannot be uploaded."
                        ) from exc

            if pikepdf.Name("/Names") in root:
                names_tree = root["/Names"]
                if pikepdf.Name("/JavaScript") in names_tree:
                    raise ValueError("PDF contains embedded JavaScript and cannot be uploaded.")
            if pikepdf.Name("/Pages") in root:
                _walk_page_tree_for_actions(cast(pikepdf.Dictionary, root["/Pages"]))
            for page in pdf.pages:
                annotations = page.get("/Annots")
                if isinstance(annotations, pikepdf.Array):
                    for raw_annotation in annotations:
                        if not isinstance(raw_annotation, pikepdf.Dictionary):
                            raise ValueError("PDF contains a malformed annotation")
                        _check_interactive_actions(
                            cast(pikepdf.Dictionary, raw_annotation), context="annotation"
                        )
            acro_form = root.get("/AcroForm")
            if isinstance(acro_form, pikepdf.Dictionary):
                if pikepdf.Name("/XFA") in acro_form:
                    raise ValueError("PDF contains an XFA form and cannot be uploaded.")
                fields = acro_form.get("/Fields")
                if isinstance(fields, pikepdf.Array):
                    _walk_form_fields(fields)
            outlines = root.get("/Outlines")
            if isinstance(outlines, pikepdf.Dictionary):
                _walk_outline_actions(cast(pikepdf.Dictionary, outlines))
    except ValueError:
        raise
    except Exception as exc:
        logger.warning("PDF structure malformed, failing closed: %s", exc)
        raise ValueError(
            "File appears malformed or corrupted and cannot be validated for safety."
        ) from exc


def _uses_dct_filter(stream_filter: object) -> bool:
    if stream_filter == pikepdf.Name("/DCTDecode"):
        return True
    return (
        isinstance(stream_filter, pikepdf.Array)
        and len(stream_filter) == 1
        and stream_filter[0] == pikepdf.Name("/DCTDecode")
    )


def _strip_pdf_object_metadata(pdf: pikepdf.Pdf) -> None:
    """Remove metadata references and scrub every indirect JPEG stream."""
    for raw_object in pdf.objects:
        if isinstance(raw_object, pikepdf.Dictionary | pikepdf.Stream):
            # Attached files. Their streams often have no /Type, so drop the references.
            for key in ("/AF", "/EF"):
                if key in raw_object:
                    del raw_object[key]
        if isinstance(raw_object, pikepdf.Stream):
            if "/Metadata" in raw_object:
                del raw_object["/Metadata"]

            object_type = str(raw_object.get("/Type"))
            if object_type in {"/Metadata", "/EmbeddedFile"}:
                raw_object.write(b"")
                continue

            if str(raw_object.get("/Subtype")) == "/Image" and _uses_dct_filter(
                raw_object.get("/Filter")
            ):
                raw_jpeg = raw_object.read_raw_bytes()
                cleaned_jpeg = strip_jpeg_metadata(raw_jpeg)
                if cleaned_jpeg != raw_jpeg:
                    raw_object.write(
                        cleaned_jpeg,
                        filter=pikepdf.Name("/DCTDecode"),
                    )
            continue

        if isinstance(raw_object, pikepdf.Dictionary) and "/Metadata" in raw_object:
            del raw_object["/Metadata"]


def _apply_pdf_security_strip(pdf: pikepdf.Pdf) -> None:
    """Strip metadata and active-content constructs from an open pikepdf document"""
    with pdf.open_metadata():
        pass
    if "/Info" in pdf.trailer:
        del pdf.trailer["/Info"]
    catalog = pdf.Root
    if "/Metadata" in catalog:
        del catalog["/Metadata"]
    if "/OpenAction" in catalog:
        del catalog["/OpenAction"]
    if "/AA" in catalog:
        del catalog["/AA"]
    if "/Names" in catalog:
        names = catalog["/Names"]
        if "/EmbeddedFiles" in names:
            del names["/EmbeddedFiles"]
        if "/JavaScript" in names:
            del names["/JavaScript"]
    _strip_pdf_object_metadata(pdf)
    for page in pdf.pages:
        if "/Metadata" in page:
            del page["/Metadata"]  # type: ignore[operator]  # pikepdf stubs
        if "/AA" in page:
            del page["/AA"]  # type: ignore[operator]  # pikepdf stubs
        annotations = page.get("/Annots")
        if isinstance(annotations, pikepdf.Array):
            for raw_annotation in annotations:
                if isinstance(raw_annotation, pikepdf.Dictionary):
                    _strip_interactive_actions(cast(pikepdf.Dictionary, raw_annotation))
    acro_form = catalog.get("/AcroForm")
    if isinstance(acro_form, pikepdf.Dictionary):
        if "/XFA" in acro_form:
            del acro_form["/XFA"]
        fields = acro_form.get("/Fields")
        if isinstance(fields, pikepdf.Array):
            for raw_field in fields:
                if isinstance(raw_field, pikepdf.Dictionary):
                    _strip_interactive_actions(cast(pikepdf.Dictionary, raw_field))
    outlines = catalog.get("/Outlines")
    if isinstance(outlines, pikepdf.Dictionary):
        _walk_outline_actions(cast(pikepdf.Dictionary, outlines), strip=True)


def _strip_pdf_from_path(file_path: Path) -> Path:
    """Remove Document Info, XMP metadata, and active content from PDFs on disk."""
    new_path = None
    try:
        with pikepdf.open(str(file_path)) as pdf:
            _apply_pdf_security_strip(pdf)
            new_path = _make_temp_path(suffix=".pdf")
            pdf.save(str(new_path))
            return new_path
    except Exception as exc:
        logger.warning("PDF metadata strip path failed: %s", exc)
        if new_path is not None:
            Path(new_path).unlink(missing_ok=True)
        raise UnreadableFileError("Failed to sanitize PDF metadata") from exc


class PdfSanitizer(FileSanitizer):
    fail_closed = True

    def handles(self, mime_type: str) -> bool:
        return mime_type == "application/pdf"

    async def strip(self, file_path: Path, mime_type: str) -> Path:
        async with image_guard():
            return await _shielded_to_thread(_strip_pdf_from_path, file_path)
