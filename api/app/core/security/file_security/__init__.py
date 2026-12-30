"""Public, lazily loaded file-security API.

Keeping imports lazy prevents optional/native processors and Redis/database
initialization from running merely because a format-specific helper is imported.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "strip_metadata_file",
    "check_pdf_safety",
    "check_svg_safety",
    "check_svg_safety_stream",
    "SvgSecurityError",
    "get_uncompressed_size",
    "run_managed_subprocess",
    "MAX_GIF_FRAMES",
    "MAX_GIF_TOTAL_PIXELS",
]

_EXPORTS: dict[str, str] = {
    "strip_metadata_file": "strip",
    "check_pdf_safety": "formats.pdf",
    "check_svg_safety": "formats.svg",
    "check_svg_safety_stream": "formats.svg",
    "SvgSecurityError": "formats.svg",
    "get_uncompressed_size": "formats.zip",
    "run_managed_subprocess": "_concurrency",
    "MAX_GIF_FRAMES": "formats.image",
    "MAX_GIF_TOTAL_PIXELS": "formats.image",
}


def __getattr__(name: str) -> Any:
    try:
        module_name = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(f"{__name__}.{module_name}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
