"""Unit tests for core/common submodules and re-export shims."""

from app.core.common.exceptions import (
    AppError,
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.core.common.upload_errors import UploadErrorCode


def test_exceptions_hierarchy():
    err = AppError(status_code=400, detail="Custom detail", code="ERR_CUSTOM")
    assert err.status_code == 400
    assert err.detail == "Custom detail"
    assert err.code == "ERR_CUSTOM"
    assert str(err) == "Custom detail"

    not_found = NotFoundError()
    assert not_found.status_code == 404
    assert not_found.detail == "Resource not found"

    bad_req = BadRequestError("Invalid payload", code="ERR_BAD")
    assert bad_req.status_code == 400
    assert bad_req.code == "ERR_BAD"

    assert UnauthorizedError().status_code == 401
    assert ForbiddenError().status_code == 403
    assert ConflictError().status_code == 409
    assert RateLimitError().status_code == 429
    assert ServiceUnavailableError().status_code == 503


def test_upload_error_codes_are_stable_api_constants():
    assert UploadErrorCode.FILE_TOO_LARGE == "ERR_FILE_TOO_LARGE"
    assert UploadErrorCode.TUS_CONCURRENCY_LIMIT == "ERR_TUS_CONCURRENCY_LIMIT"
    assert str(UploadErrorCode.MIME_MISMATCH) == "ERR_MIME_MISMATCH"
