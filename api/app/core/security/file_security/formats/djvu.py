"""DjVu metadata removal."""

import logging
from pathlib import Path

from app.core.media.mimetypes import DJVU_MIME_TYPE
from app.core.security.file_security._concurrency import run_managed_subprocess
from app.core.security.file_security.contracts.sanitizer import FileSanitizer
from app.core.security.file_security.errors import UnreadableFileError
from app.core.security.processing_paths import make_processing_temp_path
from app.core.security.sandbox import rewrite_size_limit

logger = logging.getLogger(__name__)


class DjvuSanitizer(FileSanitizer):
    fail_closed = True

    def handles(self, mime_type: str) -> bool:
        return mime_type == DJVU_MIME_TYPE

    async def strip(self, file_path: Path, mime_type: str) -> Path:
        output_path = make_processing_temp_path(suffix=".djvu")
        try:
            # Annotations hold the author, the XMP packet and unchecked links. The page
            # text and the bookmarks are stored elsewhere and stay.
            result = await run_managed_subprocess(
                [
                    "djvused",
                    str(file_path),
                    "-e",
                    f"select; remove-ant; save-bundled {output_path}",
                ],
                ro_paths=[file_path],
                rw_paths=[output_path],
                timeout=30,
                file_size_limit_bytes=rewrite_size_limit(file_path),
                check=False,
            )
            if result.returncode != 0 or output_path.stat().st_size == 0:
                logger.warning("djvused failed (rc=%d): %s", result.returncode, result.stderr[:500])
                raise UnreadableFileError("Failed to sanitize DjVu metadata")
            return output_path
        except BaseException:
            output_path.unlink(missing_ok=True)
            raise
