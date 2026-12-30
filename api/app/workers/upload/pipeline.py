import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path
from typing import Any, cast

import httpx

from app.config import settings
from app.core.common.exceptions import ServiceUnavailableError
from app.core.common.upload_errors import UploadErrorCode
from app.core.common.upload_keys import (
    UPLOAD_CANCEL_PREFIX,
    UPLOAD_QUOTA_PREFIX,
    UPLOAD_STATUS_PREFIX,
)
from app.core.common.upload_queues import UPLOAD_SLOW_QUEUE, processing_queue_name
from app.core.database.redis import redis_lock
from app.core.events.processing import ProcessingFile
from app.core.observability.metrics import mime_category as _mime_cat
from app.core.observability.metrics import (
    upload_file_size,
    upload_pipeline_duration,
    upload_pipeline_total,
)
from app.core.observability.telemetry import get_tracer
from app.core.security.cas import hmac_cas_key
from app.core.security.processing_paths import make_processing_temp_path
from app.core.security.scanner import MalwareScanner
from app.core.storage.capacity import release_storage_reservation
from app.core.storage.facade import delete_object
from app.core.storage.liveness import storage_lifecycle_lock
from app.routers.upload.cancellation import upload_lifecycle_lock_name
from app.schemas.material import UploadStatus
from app.workers.retry import retry_unless_exhausted
from app.workers.upload.cache_repo import UploadCacheRepository
from app.workers.upload.constants import _STAGE_TOTAL, _STAGES, UPLOAD_RETRY_DELAYS, _overall
from app.workers.upload.context import WorkerContext
from app.workers.upload.exceptions import UploadError
from app.workers.upload.repository import UploadWorkerRepository
from app.workers.upload.stages.download import run_download_and_validate
from app.workers.upload.stages.finalize import FinalizeInput, run_finalize_storage
from app.workers.upload.stages.scan_strip import (
    run_post_strip_pdf_check,
    run_scan_and_strip,
)

logger = logging.getLogger(__name__)

_BAZAAR_ATTEMPTS = 3
_BAZAAR_RETRY_DELAYS_SECONDS = (0.5, 1.5)
_BAZAAR_CLEAN_TTL_SECONDS = 7 * 24 * 3600


def _get_fallback_scanner() -> MalwareScanner:
    """Create a one-shot scanner for contexts without a pooled instance (e.g. tests)."""
    scanner = MalwareScanner()
    scanner.initialize()
    return scanner


def _get_stage_index(stage_name_or_label: str) -> int:
    for idx, (_, label, name) in enumerate(_STAGES):
        if stage_name_or_label in (label, name) or _STAGES[idx][0] == stage_name_or_label:
            return idx
    return 0


class UploadPipeline:
    """Stateful manager for the upload processing pipeline."""

    def __init__(
        self,
        ctx: WorkerContext,
        *,
        user_id: str,
        upload_id: str,
        quarantine_key: str,
        original_filename: str,
        mime_type: str,
        expected_sha256: str | None,
    ) -> None:
        self.ctx = ctx
        self.repo = UploadWorkerRepository(ctx)
        self.cache = UploadCacheRepository(ctx.redis)
        self.redis = ctx.redis

        self.user_id = user_id
        self.upload_id = upload_id
        self.quarantine_key = quarantine_key
        self.original_filename = original_filename
        self.mime_type = mime_type
        self.expected_sha256 = expected_sha256

        self.pipeline_start = time.monotonic()
        self.mime_category = _mime_cat(mime_type)

        self.status_key = f"{UPLOAD_STATUS_PREFIX}{quarantine_key}"

        self.tmp_path: Path | None = None
        self.pf: ProcessingFile | None = None

        self.initial_size = 0
        self.original_sha256 = ""
        self.cas_key = ""

        self.tracer = get_tracer()

    def _elapsed(self) -> float:
        return time.monotonic() - self.pipeline_start

    def _record_pipeline_metrics(self, status: str) -> None:
        elapsed = self._elapsed()
        upload_pipeline_total.labels(status=status, mime_category=self.mime_category).inc()
        upload_pipeline_duration.labels(status=status, mime_category=self.mime_category).observe(
            elapsed
        )

    async def emit_status(
        self,
        status: UploadStatus,
        detail: str | None = None,
        result: dict[str, Any] | None = None,
        stage_name_or_label: str | None = None,
        stage_percent: float = 0.0,
        error_code: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "upload_id": self.upload_id,
            "file_key": self.quarantine_key,
            "status": status,
            "detail": detail,
            "result": result,
        }
        if error_code is not None:
            payload["error_code"] = error_code
        if stage_name_or_label is not None:
            stage_index = _get_stage_index(stage_name_or_label)
            payload["stage"] = _STAGES[stage_index][0]
            payload["stage_index"] = stage_index
            payload["stage_total"] = _STAGE_TOTAL
            payload["stage_percent"] = round(stage_percent, 4)
            payload["overall_percent"] = _overall(stage_index, stage_percent)

        payload_json = json.dumps(payload)
        await self.cache.emit_event(self.status_key, self.user_id, payload_json)

    async def _fail_upload(
        self,
        detail: str,
        status: UploadStatus = UploadStatus.FAILED,
        error_code: str | None = None,
    ) -> bool:
        """Record and announce a FAILED/MALICIOUS outcome.

        Returns ``False`` when an earlier step already published the upload: its COMMIT
        reply may have been lost, and the client must not see a clean file as failed.
        """
        status_str = "malicious" if status == UploadStatus.MALICIOUS else "failed"
        recorded = await self.repo.update_upload_status(
            self.upload_id, status_str, error_detail=detail
        )
        if not recorded and await self.repo.is_published(self.upload_id):
            logger.warning("Upload %s is already published; not failing it", self.upload_id)
            return False
        await self.announce_failure(detail, status, error_code)
        return True

    async def announce_failure(
        self,
        detail: str,
        status: UploadStatus = UploadStatus.FAILED,
        error_code: str | None = None,
    ) -> None:
        """Tell the client about a recorded failure and free what the upload reserved.

        Best effort: the status route reads the upload row when no event reached the client.
        """
        try:
            await self.emit_status(status, detail=detail, error_code=error_code)
        except Exception as exc:
            logger.warning("Failed to emit failure of upload %s: %s", self.upload_id, exc)
        await self._release_admission()

    async def _release_admission(self) -> None:
        """Release the storage reservation and the pending-upload slot.

        Best effort: both expire on their own.
        """
        try:
            await release_storage_reservation(self.upload_id, self.redis)
        except Exception as exc:
            logger.warning(
                "Failed to release storage reservation for upload %s: %s",
                self.upload_id,
                exc,
            )
        await self._release_quarantine_quota()

    async def _release_quarantine_quota(self) -> None:
        """Stop counting the quarantine object against the pending-upload cap."""
        try:
            await self.redis.zrem(f"{UPLOAD_QUOTA_PREFIX}{self.user_id}", self.quarantine_key)
        except Exception as exc:
            logger.warning(
                "Failed to release quota membership for %s: %s",
                self.quarantine_key,
                exc,
            )

    def _remaining_pipeline_seconds(self, stage_name: str) -> float:
        elapsed = self._elapsed()
        remaining = float(settings.upload_pipeline_max_seconds) - elapsed
        if remaining <= 0:
            msg = f"Pipeline deadline exceeded at stage '{stage_name}' ({elapsed:.0f}s)"
            raise UploadError(UploadStatus.FAILED, msg)
        return remaining

    def _check_deadline(self, stage_name: str) -> None:
        self._remaining_pipeline_seconds(stage_name)

    async def _cancel_current_upload(self, where: str) -> None:
        logger.info("Upload %s cancelled %s", self.upload_id, where)
        await self._fail_upload("Upload cancelled by user")
        try:
            await self._delete_quarantine_object()
        except Exception as exc:
            logger.warning("Failed to delete quarantined object on cancel: %s", exc)

    async def _delete_quarantine_object(self) -> None:
        """Delete quarantine bytes and release their upload-quota membership."""
        await delete_object(self.quarantine_key)
        await self._release_quarantine_quota()

    async def _run_stages(self) -> None:
        """Scan and sanitize the downloaded file, then publish it to CAS.

        Both steps always run together: their result lives only in this run's
        temporary file, so a rerun that skipped sanitization would publish the
        original quarantine bytes. After CLEAN is emitted the user is unblocked and
        process_upload_post_scan generates the thumbnail in the background.
        """
        self._check_deadline("scan_strip")
        if self.pf is None or self.tmp_path is None:
            raise UploadError(UploadStatus.FAILED, "Pipeline state missing at scan_strip stage")
        await self.emit_status(
            UploadStatus.PROCESSING,
            detail="Scanning for malware",
            stage_name_or_label="scanning",
            stage_percent=0.0,
        )
        scan_heartbeat_task = asyncio.create_task(
            self._scan_heartbeat(interval=4.0, max_duration=120.0)
        )
        try:
            await run_scan_and_strip(
                self.ctx,
                self.pf,
                self.tmp_path,
                self.original_filename,
                self.original_sha256,
                self.mime_type,
                self.mime_category,
                self.upload_id,
                self.tracer,
            )
        finally:
            scan_heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scan_heartbeat_task

        await run_post_strip_pdf_check(self.pf, self.mime_type)
        await self._check_cancellation("after scan+strip stage")

        await self._fast_finalize_and_enqueue_post_scan()

    async def _scan_heartbeat(self, interval: float = 4.0, max_duration: float = 120.0) -> None:
        """Emit incremental scan progress events while the scanner is running.

        Advances stage_percent from 0.05 to 0.90 over max_duration seconds so the
        progress bar visibly moves while the scanner works in the background.
        Keeps emitting past max_duration: a queued file can wait longer, and the
        client treats a silent event stream as a dropped connection.
        """
        elapsed = 0.0
        while True:
            await asyncio.sleep(interval)
            elapsed += interval
            # Ease toward 0.90 so the final jump to 1.0 happens when scan completes
            stage_percent = min(0.90, elapsed / max_duration)
            await self.emit_status(
                UploadStatus.PROCESSING,
                detail="Scanning for malware",
                stage_name_or_label="scanning",
                stage_percent=stage_percent,
            )

    async def _check_cancellation(self, where: str) -> None:
        cancel_key = f"{UPLOAD_CANCEL_PREFIX}{self.upload_id}"
        redis_cancelled = await self.cache.is_cancelled(cancel_key)
        if redis_cancelled or await self.repo.is_upload_cancelled(self.upload_id):
            await self._cancel_current_upload(where)
            # We raise a special error to stop execution but it's handled gracefully
            raise UploadError(UploadStatus.FAILED, "Upload cancelled by user")

    async def _fast_finalize_and_enqueue_post_scan(self) -> None:
        """Publish CLEAN and schedule follow-up work without losing cancellation."""
        self._check_deadline("finalizing")

        if self.pf is None:
            raise UploadError(UploadStatus.FAILED, "Pipeline state missing at finalizing stage")

        await self._check_bazaar_before_finalize()
        await self.emit_status(
            UploadStatus.PROCESSING,
            detail="Finalising upload",
            stage_name_or_label="finalizing",
            stage_percent=0.0,
        )
        has_authoritative_db = self.ctx.db_sessionmaker is not None
        if has_authoritative_db:
            await self._check_cancellation("immediately before final publication")

        content_sha256 = await self.pf.sha256()
        final_input = FinalizeInput(
            pf=self.pf,
            user_id=self.user_id,
            upload_id=self.upload_id,
            original_filename=self.original_filename,
            original_sha256=self.original_sha256,
            cas_key=self.cas_key,
            initial_size=self.initial_size,
            final_mime=self.mime_type,
            content_encoding=None,
            content_sha256=content_sha256,
        )
        # Garbage collection and CAS admission share a PostgreSQL advisory lock.
        # Hold it across the object-store write and authoritative Upload publication
        # so an orphan collector cannot delete the just-admitted CAS object in-between.
        expected_final_key = f"cas/{hmac_cas_key(content_sha256).split(':')[-1]}"
        async with storage_lifecycle_lock(self.ctx.db_sessionmaker, expected_final_key):
            finalize_deadline = asyncio.timeout(self._remaining_pipeline_seconds("finalizing"))
            try:
                async with finalize_deadline:
                    final_res = await run_finalize_storage(final_input, self.redis, self.tracer)
            except TimeoutError as exc:
                # Only translate cancellation caused by our end-to-end deadline. A
                # backend TimeoutError remains a backend error rather than being
                # mislabeled as pipeline exhaustion.
                if not finalize_deadline.expired():
                    raise
                raise UploadError(
                    UploadStatus.FAILED,
                    f"Pipeline deadline exceeded at stage 'finalizing' ({self._elapsed():.0f}s)",
                ) from exc

            res_data = {
                "file_key": final_res.final_key,
                "file_name": final_res.safe_name,
                "size": final_res.final_size,
                "original_size": self.initial_size,
                "mime_type": self.mime_type,
                "content_encoding": None,
                "processing_status": "pending",
            }
            post_scan_kwargs: dict[str, object] = {
                "_queue_name": processing_queue_name(self.mime_type, self.initial_size),
                "upload_id": self.upload_id,
                "user_id": self.user_id,
                "quarantine_key": self.quarantine_key,
                "original_filename": self.original_filename,
                "mime_type": self.mime_type,
                "original_sha256": self.original_sha256,
                "cas_key": self.cas_key,
                "cas_s3_key": final_res.final_key,
                "initial_size": self.initial_size,
            }
            published = await self.repo.publish_clean_upload(
                self.upload_id,
                sha256=self.original_sha256,
                content_sha256=final_res.content_sha256,
                final_key=final_res.final_key,
                cas_key=final_res.db_cas_key,
                cas_ref_count=1,
                mime_type=self.mime_type,
                size_bytes=final_res.final_size,
                filename=final_res.safe_name,
                post_scan_kwargs=post_scan_kwargs if has_authoritative_db else None,
            )
            # Either the committed row now counts towards storage usage, or the upload was
            # cancelled. finalize also added a synthetic staging quota entry: keeping the
            # quarantine one too would count every file twice.
            await self._release_admission()
            if not published:
                # Cancellation committed first. Cleanup deletes the CAS object if nothing
                # else owns it.
                await self.redis.zrem(
                    f"{UPLOAD_QUOTA_PREFIX}{self.user_id}",
                    f"staging:{self.user_id}:{self.upload_id}",
                )
                raise UploadError(UploadStatus.FAILED, "Upload cancelled by user")

        # Publication and cancellation race through the conditional DB update.
        # After publication, compete for the shared lifecycle lock once more:
        # a cancellation that is already pending can acquire it first, release
        # CAS ownership, and set the marker before CLEAN is emitted or follow-up
        # work is scheduled. If this worker acquires it first, publication wins
        # and a later cancellation will clear the cached CLEAN state and CAS ownership.
        lifecycle_guard = (
            redis_lock(
                cast(Any, self.redis),
                upload_lifecycle_lock_name(self.upload_id),
                timeout=120.0,
                expire=300.0,
            )
            if has_authoritative_db
            else contextlib.nullcontext()
        )
        async with lifecycle_guard:
            if has_authoritative_db:
                await self._check_cancellation("after clean publication")
            await self.emit_status(
                UploadStatus.CLEAN,
                detail="File ready — optimising in background",
                result=res_data,
                stage_name_or_label="finalizing",
                stage_percent=1.0,
            )
            if has_authoritative_db:
                await self._check_cancellation("after CLEAN emission")

            import app.core.database.redis as redis_core

            if has_authoritative_db:
                # The post-scan dispatch intent was committed atomically with CLEAN
                # publication. Dispatch now for latency; if enqueue is not acknowledged
                # (process death or ARQ outage), the PostgreSQL outbox retries dispatch.
                # Once ARQ accepts the job, its existing non-completion-tracked delivery
                # semantics apply; this does not claim durable execution acknowledgement.
                try:
                    await self.repo.dispatch_durable_jobs()
                except Exception as exc:
                    logger.warning(
                        "Immediate durable post-scan dispatch failed for upload %s: %s",
                        self.upload_id,
                        exc,
                    )
            elif redis_core.arq_pool is not None:
                try:
                    await redis_core.arq_pool.enqueue_job(
                        "process_upload_post_scan", **cast(dict[str, Any], post_scan_kwargs)
                    )
                except Exception as exc:
                    logger.error(
                        "Failed to enqueue process_upload_post_scan for upload %s: %s — "
                        "file will remain available without a thumbnail.",
                        self.upload_id,
                        exc,
                    )
                    try:
                        await self.repo.update_processing_status(self.upload_id, "degraded")
                    except Exception as status_exc:
                        logger.warning(
                            "Failed to mark post-scan processing degraded for upload %s: %s",
                            self.upload_id,
                            status_exc,
                        )
            else:
                logger.warning(
                    "arq_pool unavailable — post-scan processing skipped for upload %s. "
                    "File will remain available without a thumbnail.",
                    self.upload_id,
                )
                try:
                    await self.repo.update_processing_status(self.upload_id, "degraded")
                except Exception as status_exc:
                    logger.warning(
                        "Failed to mark post-scan processing degraded for upload %s: %s",
                        self.upload_id,
                        status_exc,
                    )

            self._record_pipeline_metrics("clean")
            upload_file_size.labels(mime_category=self.mime_category).observe(self.initial_size)

    async def _check_bazaar_before_finalize(self) -> None:
        """Complete the external malware check before publishing a clean upload."""
        # Return before the lookup: a skipped check must not cache a clean verdict.
        if not settings.malware_scan_enabled:
            return
        # MalwareBazaar rejects anonymous requests, so without a key the lookup is
        # unconfigured rather than unavailable. Worker startup logs this once.
        if not settings.malwarebazaar_api_key:
            return
        if await self.redis.get(f"bazaar:clean:{self.original_sha256}"):
            return

        await self.emit_status(
            UploadStatus.PROCESSING,
            detail="Checking against known malware signatures",
            stage_name_or_label="scanning",
            stage_percent=0.9,
        )

        scanner = self.ctx.scanner
        owns_scanner = scanner is None
        if scanner is None:
            scanner = _get_fallback_scanner()
        try:
            threat: str | None = None
            for attempt in range(_BAZAAR_ATTEMPTS):
                try:
                    threat = await scanner.check_malwarebazaar(
                        self.original_sha256,
                        self.original_filename,
                        fail_closed=True,
                    )
                    break
                except (httpx.HTTPError, ServiceUnavailableError) as exc:
                    if attempt == _BAZAAR_ATTEMPTS - 1:
                        if not settings.malwarebazaar_fail_closed:
                            logger.warning(
                                "External malware scan unavailable for upload %s; "
                                "continuing under fail-open policy without caching a clean verdict: %s",
                                self.upload_id,
                                exc,
                            )
                            return
                        raise UploadError(
                            UploadStatus.FAILED,
                            "External malware scan is temporarily unavailable; "
                            "please retry this upload.",
                            error_code=UploadErrorCode.SCAN_UNAVAILABLE,
                        ) from exc

                    delay = _BAZAAR_RETRY_DELAYS_SECONDS[attempt]
                    if self._remaining_pipeline_seconds("malwarebazaar retry") <= delay:
                        raise UploadError(
                            UploadStatus.FAILED,
                            "External malware scan is temporarily unavailable; "
                            "please retry this upload.",
                            error_code=UploadErrorCode.SCAN_UNAVAILABLE,
                        ) from exc
                    await self.emit_status(
                        UploadStatus.PROCESSING,
                        detail=(
                            "External malware scan temporarily unavailable; "
                            f"retrying ({attempt + 2}/{_BAZAAR_ATTEMPTS})"
                        ),
                        stage_name_or_label="scanning",
                        stage_percent=0.9,
                    )
                    await asyncio.sleep(delay)
        finally:
            if owns_scanner:
                await scanner.close()

        if threat is None:
            try:
                await self.redis.set(
                    f"bazaar:clean:{self.original_sha256}",
                    "1",
                    ex=_BAZAAR_CLEAN_TTL_SECONDS,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to cache clean MalwareBazaar verdict for upload %s: %s",
                    self.upload_id,
                    exc,
                )
            return

        safe_threat = str(threat).strip()[:200] or "unnamed threat"
        raise UploadError(
            UploadStatus.MALICIOUS,
            f'ERR_MALWARE_DETECTED: File hash matched known malware signature "{safe_threat}".',
        )

    async def run(self) -> None:
        try:
            # A rerun after publication must not reprocess: post-scan may already have
            # deleted the quarantine object. The outbox delivers the follow-up job.
            if await self.repo.is_published(self.upload_id):
                logger.info("Upload %s was already published; skipping rerun", self.upload_id)
                await self._release_admission()
                return

            await self._check_cancellation("before start")
            if not await self.repo.update_upload_status(self.upload_id, "processing"):
                logger.info("Upload %s was cancelled before processing began", self.upload_id)
                return

            stage_name, stage_label, _ = _STAGES[0]
            await self.emit_status(
                UploadStatus.PROCESSING, detail=stage_label, stage_name_or_label=stage_name
            )

            self.tmp_path = make_processing_temp_path(prefix="upload-pipeline-")
            download_result = await run_download_and_validate(
                self.tmp_path,
                self.quarantine_key,
                self.original_filename,
                self.mime_type,
                self.expected_sha256,
                self.upload_id,
            )
            self.pf = download_result.pf
            self.original_sha256 = download_result.original_sha256
            self.initial_size = download_result.initial_size
            self.mime_type = download_result.actual_mime
            self.mime_category = download_result.mime_category
            self.cas_key = download_result.cas_key

            await self.repo.update_upload_status(
                self.upload_id, "processing", sha256=self.original_sha256
            )
            await self._run_stages()

        except UploadError as exc:
            if "cancelled" in exc.detail:
                return  # Already handled
            self._record_pipeline_metrics(
                "malicious" if exc.status == UploadStatus.MALICIOUS else "failed"
            )
            await self._fail_upload(exc.detail, exc.status, error_code=exc.error_code)
        except Exception as exc:
            logger.exception("Error processing upload %s", self.quarantine_key)
            # The client keeps waiting between attempts, so report failure only once
            # none remains.
            retry_unless_exhausted(self.ctx.job_try, UPLOAD_RETRY_DELAYS, exc)

            msg = "Internal processing error occurred. Please try again or contact support."
            if not await self._fail_upload(msg, error_code=UploadErrorCode.PROCESSING_FAILED):
                return
            self._record_pipeline_metrics("failed")
            # Cleanup keeps the quarantine object while this dead letter is unresolved, so
            # an operator can rerun the job.
            await self.repo.insert_dead_letter(
                self.upload_id,
                job_name="process_upload",
                payload={
                    # The size is unknown when the download never succeeded. The slow
                    # queue accepts any file.
                    "_queue_name": processing_queue_name(self.mime_type, self.initial_size)
                    if self.initial_size
                    else UPLOAD_SLOW_QUEUE,
                    "user_id": self.user_id,
                    "upload_id": self.upload_id,
                    "quarantine_key": self.quarantine_key,
                    "original_filename": self.original_filename,
                    "mime_type": self.mime_type,
                    "expected_sha256": self.expected_sha256,
                },
                error=str(exc),
                attempts=self.ctx.job_try,
            )
        finally:
            if self.pf is not None:
                self.pf.cleanup()
            elif self.tmp_path is not None:
                try:
                    self.tmp_path.unlink(missing_ok=True)
                except Exception as exc:
                    logger.warning("Failed to delete tmp path %s: %s", self.tmp_path, exc)
