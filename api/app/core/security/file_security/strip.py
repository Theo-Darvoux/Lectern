"""Path-based dispatcher for metadata removal, and its output and error policy.

Images, PDFs, and Office documents fail closed. Audio/video stripping remains
best effort because those processors are optional privacy enhancements rather
than the upload security boundary.
"""

import logging
from collections.abc import Awaitable
from pathlib import Path

from app.core.security.file_security.contracts.sanitizer import FileSanitizer
from app.core.security.file_security.errors import SanitizationError
from app.core.security.file_security.formats.audio_video import AudioSanitizer, VideoSanitizer
from app.core.security.file_security.formats.djvu import DjvuSanitizer
from app.core.security.file_security.formats.image import ImageSanitizer
from app.core.security.file_security.formats.office import PackageSanitizer
from app.core.security.file_security.formats.pdf import PdfSanitizer

logger = logging.getLogger(__name__)

# The first sanitizer that handles a MIME type wins.
_SANITIZERS: tuple[FileSanitizer, ...] = (
    DjvuSanitizer(),
    ImageSanitizer(),
    PdfSanitizer(),
    VideoSanitizer(),
    AudioSanitizer(),
    PackageSanitizer(),
)


async def _require_sanitized_output(
    source: Path,
    operation: Awaitable[Path],
    *,
    mime_type: str,
) -> Path:
    """Require a high-risk sanitizer to produce a distinct, existing file."""
    result = await operation
    if result == source:
        raise SanitizationError(f"{mime_type} sanitizer returned the original unsanitized file")
    if not result.is_file():
        raise SanitizationError(f"{mime_type} sanitizer did not produce an output file")
    return result


async def strip_metadata_file(file_path: Path, mime_type: str) -> Path:
    """Remove metadata and reject files that cannot be safely sanitized."""
    # SVG is validated by the dedicated SVG security stage.
    if mime_type == "image/svg+xml":
        return file_path
    sanitizer = next((s for s in _SANITIZERS if s.handles(mime_type)), None)
    if sanitizer is None:
        return file_path

    try:
        operation = sanitizer.strip(file_path, mime_type)
        if not sanitizer.fail_closed:
            return await operation
        return await _require_sanitized_output(file_path, operation, mime_type=mime_type)
    except SanitizationError:
        raise
    except ValueError as exc:
        # Legacy sanitizer helpers still use ValueError for deliberate rejection.
        raise SanitizationError(str(exc)) from exc
    except Exception as exc:
        logger.error(
            "Failed to strip metadata from path %s (%s): %s",
            file_path,
            mime_type,
            exc,
        )
        if sanitizer.fail_closed:
            raise SanitizationError(
                f"Failed to sanitize {mime_type} file for privacy and safety."
            ) from exc

    return file_path
