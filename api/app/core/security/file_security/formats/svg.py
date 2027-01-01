"""SVG security: allowlist-based sanitizer.

Parses SVG as XML (via defusedxml) and walks every element/attribute looking
for dangerous active content: script elements, event handlers, javascript: URIs,
external URLs, and CSS injection vectors.
"""

import io
import logging
import re
from typing import IO

from defusedxml import ElementTree

logger = logging.getLogger(__name__)

_SVG_NAMESPACE = "http://www.w3.org/2000/svg"

# Static SVG elements, in lower case. Left out on purpose: script, handler,
# foreignObject and the embedding elements, and SMIL animation, which can turn a safe
# local href into an external URL after validation.
_SVG_ALLOWED_ELEMENTS = frozenset(
    [
        "a",
        "altglyph",
        "altglyphdef",
        "altglyphitem",
        "circle",
        "clippath",
        "color-profile",
        "cursor",
        "defs",
        "desc",
        "ellipse",
        "feblend",
        "fecolormatrix",
        "fecomponenttransfer",
        "fecomposite",
        "feconvolvematrix",
        "fediffuselighting",
        "fedisplacementmap",
        "fedistantlight",
        "fedropshadow",
        "feflood",
        "fefunca",
        "fefuncb",
        "fefuncg",
        "fefuncr",
        "fegaussianblur",
        "feimage",
        "femerge",
        "femergenode",
        "femorphology",
        "feoffset",
        "fepointlight",
        "fespecularlighting",
        "fespotlight",
        "fetile",
        "feturbulence",
        "filter",
        "flowdiv",
        "flowline",
        "flowpara",
        "flowregion",
        "flowregionexclude",
        "flowroot",
        "flowspan",
        "font",
        "font-face",
        "font-face-format",
        "font-face-name",
        "font-face-src",
        "font-face-uri",
        "g",
        "glyph",
        "glyphref",
        "hatch",
        "hatchpath",
        "hkern",
        "image",
        "line",
        "lineargradient",
        "marker",
        "mask",
        "mesh",
        "meshgradient",
        "meshpatch",
        "meshrow",
        "metadata",
        "missing-glyph",
        "path",
        "pattern",
        "polygon",
        "polyline",
        "radialgradient",
        "rect",
        "solidcolor",
        "stop",
        "style",
        "svg",
        "switch",
        "symbol",
        "text",
        "textpath",
        "title",
        "tref",
        "tspan",
        "use",
        "view",
        "vkern",
    ]
)

# Metadata that drawing tools write. Browsers give these elements no behaviour, unlike
# XHTML, MathML or XSLT ones.
_INERT_NAMESPACE_PREFIXES = (
    "adobe:ns:meta/",
    "http://creativecommons.org/ns#",
    "http://ns.adobe.com/",
    "http://purl.org/dc/",
    "http://schemas.microsoft.com/visio/",
    "http://sodipodi.sourceforge.net/",
    "http://web.resource.org/cc/",
    "http://www.bohemiancoding.com/sketch/",
    "http://www.corel.com/coreldraw/",
    "http://www.figma.com/figma/",
    "http://www.inkscape.org/namespaces/",
    "http://www.serif.com/",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "http://www.w3.org/2000/01/rdf-schema#",
    "https://boxy-svg.com",
)

# Adobe tools wrap XMP metadata in this instruction. Any other one is refused: browsers
# run the stylesheet that xml-stylesheet names, and XSLT can produce scripts.
_INERT_PROCESSING_INSTRUCTION = "xpacket"

# Attribute value patterns that indicate active/dangerous content.
_SVG_DANGEROUS_VALUE_RE = re.compile(
    r"(javascript:|vbscript:|data:text/html|data:application/)",
    re.IGNORECASE,
)

# href / xlink:href values that resolve to data URIs containing SVG/XML
# (can embed scripts inside nested SVGs loaded via <use>).
_SVG_DATA_SVG_RE = re.compile(r"data:\s*image/svg\+xml", re.IGNORECASE)

# CSS values are decoded before validation so escaped schemes and function names
# cannot bypass the policy. Local paint-server references remain supported.
_CSS_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})(?:\s)?|\\(.)", re.DOTALL)
_SVG_CSS_INJECTION_RE = re.compile(r"@import|expression\s*\(", re.IGNORECASE)
_SVG_URL_VALUE_RE = re.compile(r"url\s*\((.*?)\)", re.IGNORECASE | re.DOTALL)
_SVG_URL_FUNCTION_RE = re.compile(r"url\s*\(", re.IGNORECASE)
_SVG_LOCAL_URL_RE = re.compile(r"^url\s*\(\s*([\"']?)#[A-Za-z_][\w:.%-]*\1\s*\)$", re.IGNORECASE)
_SVG_LOCAL_HREF_RE = re.compile(r"^#[A-Za-z_][\w:.%-]*$")
# Pixels that a drawing tool embeds in <image>. They cannot run code or load anything.
_SVG_RASTER_DATA_RE = re.compile(r"data:image/(?:png|jpe?g);base64,[A-Za-z0-9+/=\s]+")


def _decode_css_escapes(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group(1):
            try:
                return chr(int(match.group(1), 16))
            except (ValueError, OverflowError):
                return ""
        return match.group(2) or ""

    return _CSS_ESCAPE_RE.sub(replace, value)


def _validate_svg_style(value: str) -> str:
    """Return normalized CSS after rejecting active or external resources."""
    without_comments = re.sub(r"/\*.*?\*/", "", value, flags=re.DOTALL)
    normalized = _decode_css_escapes(without_comments).strip()
    if _SVG_CSS_INJECTION_RE.search(normalized):
        raise SvgSecurityError("SVG files containing suspicious CSS are not allowed.")
    if _SVG_DANGEROUS_VALUE_RE.search(normalized) or _SVG_DATA_SVG_RE.search(normalized):
        raise SvgSecurityError("SVG files containing dangerous CSS URIs are not allowed.")
    for match in _SVG_URL_VALUE_RE.finditer(normalized):
        target = match.group(1).strip().strip("\"'")
        if not _SVG_LOCAL_HREF_RE.fullmatch(target):
            raise SvgSecurityError("SVG files containing external CSS resources are not allowed.")
    return normalized


class SvgSecurityError(ValueError):
    """Raised when an SVG contains potentially malicious content."""


def check_svg_safety(file_bytes: bytes, filename: str = "") -> None:
    """Validate an SVG using an allowlist approach.

    Parses the SVG as XML with defusedxml (protects against entity/bomb attacks),
    then walks every element and attribute looking for dangerous content.
    """
    with io.BytesIO(file_bytes) as source:
        check_svg_safety_stream(source, filename)


def check_svg_safety_stream(file_obj: IO[bytes], filename: str = "") -> None:
    try:
        context = ElementTree.iterparse(file_obj, events=("start", "end", "pi"))

        for event, element in context:
            if event == "pi":
                target = (element.text or "").split(maxsplit=1)[0]
                if target != _INERT_PROCESSING_INSTRUCTION:
                    logger.warning("SVG processing instruction %s in %s", target, filename)
                    raise SvgSecurityError(
                        "SVG files containing processing instructions are not allowed."
                    )
            elif event == "start":
                namespace, _, local = element.tag.rpartition("}")
                namespace = namespace.removeprefix("{")
                allowed = (
                    local.lower() in _SVG_ALLOWED_ELEMENTS
                    if namespace in ("", _SVG_NAMESPACE)
                    else namespace.startswith(_INERT_NAMESPACE_PREFIXES)
                )
                if not allowed:
                    logger.warning("SVG blocked element <%s> in %s", element.tag, filename)
                    raise SvgSecurityError(
                        f"SVG files containing <{local}> elements are not allowed."
                    )

                for attr_name, attr_value in element.attrib.items():
                    bare_attr = attr_name
                    if "{" in bare_attr:
                        bare_attr = bare_attr.split("}", 1)[1]
                    bare_attr_lower = bare_attr.lower()
                    normalized_value = attr_value.strip()
                    security_value = _decode_css_escapes(normalized_value)

                    if bare_attr_lower == "base":
                        raise SvgSecurityError(
                            "SVG files containing XML base URI overrides are not allowed."
                        )

                    if bare_attr_lower.startswith("on"):
                        logger.warning("SVG event handler %s in %s", bare_attr, filename)
                        raise SvgSecurityError(
                            "SVG files containing event handler attributes are not allowed."
                        )

                    if bare_attr_lower == "style":
                        try:
                            security_value = _validate_svg_style(normalized_value)
                        except SvgSecurityError:
                            logger.warning(
                                "SVG CSS injection in style attribute of <%s> in %s",
                                local,
                                filename,
                            )
                            raise

                    if _SVG_DANGEROUS_VALUE_RE.search(security_value):
                        logger.warning("SVG dangerous URI in attr %s of %s", bare_attr, filename)
                        raise SvgSecurityError(
                            "SVG files containing active content or dangerous URI handlers are not allowed."
                        )

                    if _SVG_DATA_SVG_RE.search(security_value):
                        logger.warning(
                            "SVG data:image/svg+xml in attr %s of %s", bare_attr, filename
                        )
                        raise SvgSecurityError(
                            "SVG files referencing nested SVG content via data URIs are not allowed."
                        )

                    if (
                        bare_attr_lower != "style"
                        and _SVG_URL_FUNCTION_RE.search(security_value)
                        and not _SVG_LOCAL_URL_RE.fullmatch(security_value)
                    ):
                        logger.warning("SVG external url() in attr %s of %s", bare_attr, filename)
                        raise SvgSecurityError(
                            "SVG files containing external CSS resource URLs are not allowed."
                        )

                    if bare_attr_lower in ("href", "xlink:href", "src", "action"):
                        # References may only target an element in this document, or
                        # hold the pixels of an <image>.
                        # Relative and absolute paths are external resources too;
                        # checking URL schemes alone would allow `../asset` and
                        # `/asset` to escape this policy.
                        is_embedded_raster = (
                            local.lower() == "image"
                            and _SVG_RASTER_DATA_RE.fullmatch(normalized_value) is not None
                        )
                        if (
                            security_value
                            and not is_embedded_raster
                            and not _SVG_LOCAL_HREF_RE.fullmatch(security_value)
                        ):
                            logger.warning("SVG external URL in attr %s of %s", bare_attr, filename)
                            raise SvgSecurityError(
                                "SVG files containing external URLs are not allowed."
                            )
            elif event == "end":
                local = element.tag
                if "{" in local:
                    local = local.split("}", 1)[1]
                local_lower = local.lower()

                # <style> is common in SVGs exported by design tools. Validate
                # its contents with the same CSS policy used for style=""
                # attributes: local url(#id) references are allowed; active or
                # external resources remain rejected.
                if local_lower == "style" and element.text:
                    try:
                        _validate_svg_style(element.text)
                    except SvgSecurityError:
                        logger.warning("SVG unsafe <style> content in %s", filename)
                        raise

                if element.text and "<script" in element.text.lower():
                    raise SvgSecurityError(
                        "SVG files containing encoded <script> tags are not allowed."
                    )
                if element.tail and "<script" in element.tail.lower():
                    raise SvgSecurityError(
                        "SVG files containing encoded <script> tags are not allowed."
                    )

                element.clear()

    except ElementTree.ParseError as exc:
        raise SvgSecurityError(f"SVG failed XML parsing: {exc}") from exc
    except SvgSecurityError:
        raise
    except Exception as exc:
        raise SvgSecurityError(f"SVG security validation failed: {exc}") from exc
