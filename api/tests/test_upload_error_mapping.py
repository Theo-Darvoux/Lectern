"""Import/mapping regressions for the upload pipeline's typed file-security errors."""

from app.core.common.upload_errors import UploadErrorCode
from app.core.security.file_security.errors import (
    SanitizationError,
    TooManyPagesError,
    UnreadableFileError,
)
from app.schemas.material import UploadStatus
from app.workers.upload.exceptions import refused_file_error


def test_too_many_pages_error_follows_the_sanitization_hierarchy() -> None:
    """TooManyPagesError must import and sit in the existing ValueError hierarchy."""
    assert issubclass(TooManyPagesError, SanitizationError)
    assert issubclass(TooManyPagesError, ValueError)


def test_refused_file_error_maps_too_many_pages_to_its_error_code() -> None:
    error = refused_file_error(TooManyPagesError("PDF page count exceeds maximum safe limit"))
    assert error.status is UploadStatus.FAILED
    assert error.error_code == UploadErrorCode.TOO_MANY_PAGES


def test_refused_file_error_keeps_the_other_mappings() -> None:
    unreadable = refused_file_error(UnreadableFileError("damaged"))
    assert unreadable.error_code == UploadErrorCode.FILE_UNREADABLE
    generic = refused_file_error(SanitizationError("refused"))
    assert generic.error_code == UploadErrorCode.CONTENT_NOT_ALLOWED
