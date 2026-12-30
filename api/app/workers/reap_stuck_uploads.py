"""Settle uploads whose worker job disappeared without reporting an outcome.

ARQ drops a job for good when it exceeds ``job_timeout`` or its tries, and the job gets no
chance to update the upload row. This cron finds those rows. It never touches an upload
whose job still exists: ARQ keeps a job in its queue until it has finished, so a queued,
running or deferred job is visible there however long the queue is.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from arq.constants import default_queue_name, job_key_prefix
from arq.jobs import deserialize_job

from app.core.common.upload_errors import UploadErrorCode
from app.core.common.upload_queues import UPLOAD_FAST_QUEUE, UPLOAD_SLOW_QUEUE
from app.models.upload import Upload
from app.workers.process_upload_post_scan import settle_stuck_post_scan
from app.workers.upload.constants import UPLOAD_JOB_TIMEOUT_SECONDS, UPLOAD_RETRY_DELAYS
from app.workers.upload.context import WorkerContext
from app.workers.upload.pipeline import UploadPipeline
from app.workers.upload.repository import UploadWorkerRepository

logger = logging.getLogger(__name__)

# Every attempt touches the row when it starts, so a live upload is never this old unless
# it waits in a queue, which is checked separately.
STUCK_AFTER = timedelta(
    seconds=UPLOAD_JOB_TIMEOUT_SECONDS * (len(UPLOAD_RETRY_DELAYS) + 1) + sum(UPLOAD_RETRY_DELAYS)
)
_BATCH_SIZE = 200
_FAILURE_DETAIL = "Processing was interrupted. Please upload the file again."


async def _upload_ids_with_a_job(redis: Any) -> set[str]:
    upload_ids: set[str] = set()
    for queue in (default_queue_name, UPLOAD_FAST_QUEUE, UPLOAD_SLOW_QUEUE):
        job_ids = [job_id.decode() for job_id in await redis.zrange(queue, 0, -1)]
        if not job_ids:
            continue
        for raw in await redis.mget([f"{job_key_prefix}{job_id}" for job_id in job_ids]):
            if raw is None:  # finished since the queue was read
                continue
            upload_id = deserialize_job(raw).kwargs.get("upload_id")
            if upload_id:
                upload_ids.add(upload_id)
    return upload_ids


async def _fail_upload(worker_ctx: WorkerContext, upload: Upload, cutoff: datetime) -> bool:
    repo = UploadWorkerRepository(worker_ctx)
    if not await repo.fail_stuck_upload(upload.upload_id, cutoff, _FAILURE_DETAIL):
        return False
    pipeline = UploadPipeline(
        worker_ctx,
        user_id=str(upload.user_id),
        upload_id=upload.upload_id,
        quarantine_key=upload.quarantine_key or "",
        original_filename=upload.filename,
        mime_type=upload.mime_type or "",
        expected_sha256=None,
    )
    await pipeline.announce_failure(_FAILURE_DETAIL, error_code=UploadErrorCode.PROCESSING_FAILED)
    return True


async def reap_stuck_uploads(ctx: dict[str, Any]) -> None:
    worker_ctx = WorkerContext.from_arq_ctx(ctx)
    repo = UploadWorkerRepository(worker_ctx)
    cutoff = datetime.now(UTC) - STUCK_AFTER

    processing = await repo.list_stuck_processing(cutoff, _BATCH_SIZE)
    post_scan = await repo.list_unsettled_post_scans(cutoff, _BATCH_SIZE)
    if not processing and not post_scan:
        return

    # Read the queues after the rows: a job that finishes in between has already updated
    # its row, and the conditional updates below then leave that row alone.
    with_a_job = await _upload_ids_with_a_job(ctx["redis"])
    failures: list[Exception] = []
    for uploads, settle, outcome in (
        (processing, _fail_upload, "failed"),
        (post_scan, settle_stuck_post_scan, "degraded"),
    ):
        for upload in uploads:
            if upload.upload_id in with_a_job:
                continue
            try:
                if await settle(worker_ctx, upload, cutoff):
                    logger.warning("Upload %s lost its job; marked %s", upload.upload_id, outcome)
            except Exception as exc:
                logger.exception("Could not settle stuck upload %s", upload.upload_id)
                failures.append(exc)
    if failures:
        raise ExceptionGroup("One or more stuck uploads could not be settled", failures)
