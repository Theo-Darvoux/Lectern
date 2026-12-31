import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Any

from app.core.common.exceptions import BadRequestError
from app.core.common.upload_errors import UploadErrorCode
from app.core.database.redis_locks import RedisSemaphoreUnavailableError
from app.core.events.processing import ProcessingFile
from app.core.observability.metrics import upload_scan_duration
from app.core.security.async_utils import shielded_await, shielded_to_thread
from app.core.security.contracts.malware_scanner import MalwareScannerContract
from app.core.security.file_security import strip_metadata_file
from app.core.security.file_security._concurrency import DEFAULT_GUARD_ACQUIRE_SECONDS
from app.core.security.file_security.errors import UnreadableFileError
from app.core.security.isolated_parser import (
    check_pdf_safety_isolated,
    requires_isolated_sanitization,
    sanitize_upload,
)
from app.schemas.material import UploadStatus
from app.workers.upload.context import WorkerContext
from app.workers.upload.exceptions import MalwareError, UploadError
from app.workers.upload.scanner import get_fallback_scanner

logger = logging.getLogger(__name__)

_SCAN_TIMEOUT_SECONDS = 120 + int(DEFAULT_GUARD_ACQUIRE_SECONDS)
_SANITIZE_WORK_TIMEOUT_SECONDS = 60
# Sanitizers share a cluster-wide slot, so a batch queues. Waiting for a turn must
# not consume the time allowed for the work itself.
_SANITIZE_QUEUE_TIMEOUT_SECONDS = 300


async def run_scan_and_strip(
    ctx: WorkerContext,
    pf: ProcessingFile,
    tmp_path: Path,
    original_filename: str,
    original_sha256: str,
    mime_type: str,
    mime_category: str,
    upload_id: str,
    tracer: Any,
) -> None:
    scanner: MalwareScannerContract = ctx.scanner or get_fallback_scanner()
    scan_start = time.monotonic()
    scan_copy = tmp_path.with_suffix(".scan")
    strip_task: asyncio.Task[Path] | None = None
    try:
        await shielded_to_thread(shutil.copyfile, tmp_path, scan_copy)
        strip_task = asyncio.create_task(_strip(tmp_path, mime_type, tracer))
        scan_res, strip_res = await asyncio.gather(
            _scan(scanner, scan_copy, original_filename, mime_category, upload_id, tracer),
            strip_task,
            return_exceptions=True,
        )
    except BaseException:
        # The job was cancelled during the scan, with the sanitized file already written.
        if (
            strip_task is not None
            and strip_task.done()
            and not strip_task.cancelled()
            and strip_task.exception() is None
            and strip_task.result() != tmp_path
        ):
            strip_task.result().unlink(missing_ok=True)
        raise
    finally:
        scan_copy.unlink(missing_ok=True)
        if ctx.scanner is None:
            await shielded_await(scanner.close(), description="scanner close")

    upload_scan_duration.labels(mime_category=mime_category).observe(time.monotonic() - scan_start)

    stripped = strip_res if isinstance(strip_res, Path) and strip_res != tmp_path else None
    try:
        # A malware verdict wins over a sanitization failure.
        if isinstance(scan_res, BaseException):
            raise _scan_failure(scan_res)
        if isinstance(strip_res, BaseException):
            raise _strip_failure(strip_res)
        if stripped is not None:
            await pf.replace_with(stripped)
    except BaseException:
        if stripped is not None and pf.path != stripped:
            try:
                stripped.unlink(missing_ok=True)
            except Exception as e:
                logger.warning("Failed to clean up leaked strip_res path %s: %s", stripped, e)
        raise


async def _scan(
    scanner: MalwareScannerContract,
    scan_copy: Path,
    original_filename: str,
    mime_category: str,
    upload_id: str,
    tracer: Any,
) -> None:
    try:
        with tracer.start_as_current_span("upload.scan") as span:
            span.set_attribute("upload.id", upload_id)
            span.set_attribute("upload.mime_category", mime_category)
            await asyncio.wait_for(
                scanner.scan_file_path(scan_copy, original_filename),
                timeout=_SCAN_TIMEOUT_SECONDS,
            )
    finally:
        # Sanitization may still wait minutes for its turn: free the disk now.
        scan_copy.unlink(missing_ok=True)


async def _strip(tmp_path: Path, mime_type: str, tracer: Any) -> Path:
    with tracer.start_as_current_span("upload.strip_metadata"):
        if requires_isolated_sanitization(mime_type):
            return await asyncio.wait_for(
                sanitize_upload(
                    tmp_path,
                    mime_type=mime_type,
                    timeout=_SANITIZE_WORK_TIMEOUT_SECONDS,
                    queue_timeout=_SANITIZE_QUEUE_TIMEOUT_SECONDS,
                ),
                timeout=_SANITIZE_WORK_TIMEOUT_SECONDS + _SANITIZE_QUEUE_TIMEOUT_SECONDS,
            )
        return await asyncio.wait_for(
            strip_metadata_file(tmp_path, mime_type),
            timeout=_SANITIZE_WORK_TIMEOUT_SECONDS + DEFAULT_GUARD_ACQUIRE_SECONDS,
        )


def _scan_failure(exc: BaseException) -> BaseException:
    # A TimeoutError by inheritance, but Redis is down: the job must be retried.
    if isinstance(exc, RedisSemaphoreUnavailableError):
        return exc
    if isinstance(exc, TimeoutError):
        return UploadError(UploadStatus.FAILED, "Malware scan timed out")
    if isinstance(exc, BadRequestError):
        return MalwareError(str(exc.detail) if hasattr(exc, "detail") else str(exc))
    return exc


def _strip_failure(exc: BaseException) -> BaseException:
    # A TimeoutError by inheritance, but Redis is down: the job must be retried.
    if isinstance(exc, RedisSemaphoreUnavailableError):
        return exc
    if isinstance(exc, TimeoutError):
        return UploadError(UploadStatus.FAILED, "Metadata stripping timed out")
    if isinstance(exc, UnreadableFileError):
        return UploadError(
            UploadStatus.FAILED,
            "This file is damaged and could not be read.",
            error_code=UploadErrorCode.FILE_UNREADABLE,
        )
    if isinstance(exc, ValueError):
        return MalwareError(str(exc))
    return exc


async def run_post_strip_pdf_check(
    pf: ProcessingFile,
    mime_type: str,
) -> None:
    if mime_type != "application/pdf":
        return

    try:
        await check_pdf_safety_isolated(pf.path)
    except ValueError as exc:
        raise MalwareError(str(exc))
