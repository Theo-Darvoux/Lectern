from typing import Any

from app.core.common.upload_errors import UploadErrorCode
from app.core.security.file_security.errors import TooManyPagesError, UnreadableFileError
from app.schemas.material import UploadStatus


class UploadError(Exception):
    """Exception raised when an upload fails processing."""

    def __init__(
        self,
        status: UploadStatus,
        detail: str,
        result: dict[str, Any] | None = None,
        *,
        error_code: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.result = result
        self.error_code = error_code


class UploadCancelledError(UploadError):
    """Stops the pipeline after a cancellation that has already been recorded."""

    def __init__(self) -> None:
        super().__init__(UploadStatus.FAILED, "Upload cancelled by user")


class MalwareError(UploadError):
    """Raised only when YARA or MalwareBazaar recognizes the file."""

    def __init__(self, detail: str) -> None:
        super().__init__(UploadStatus.MALICIOUS, detail)


def refused_file_error(exc: ValueError) -> UploadError:
    """Translate a refusal by a parser or sanitizer. It is not a malware verdict."""
    if isinstance(exc, UnreadableFileError):
        return UploadError(
            UploadStatus.FAILED,
            "This file is damaged and could not be read.",
            error_code=UploadErrorCode.FILE_UNREADABLE,
        )
    code = (
        UploadErrorCode.TOO_MANY_PAGES
        if isinstance(exc, TooManyPagesError)
        else UploadErrorCode.CONTENT_NOT_ALLOWED
    )
    return UploadError(UploadStatus.FAILED, str(exc), error_code=code)
