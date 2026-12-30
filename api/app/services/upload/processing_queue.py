"""Enqueueing the `process_upload` job, directly or through the outbox."""

from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database.redis as redis_core
from app.core.common.exceptions import BadRequestError
from app.core.common.upload_queues import processing_queue_name
from app.core.database.post_commit import PostCommitKey, outbox_kwargs
from app.core.observability.telemetry import inject_trace_context


async def enqueue_processing(
    user_id: str,
    upload_id: str,
    quarantine_key: str,
    filename: str,
    mime_type: str,
    *,
    file_size: int = 0,
    trace_context: dict[str, str] | None = None,
    expected_sha256: str | None = None,
    job_id: str | None = None,
) -> None:
    """Enqueue the background processing ARQ job.

    ``processing_queue_name`` keeps small documents out of the queue that runs
    large video transcode jobs.
    """
    if redis_core.arq_pool is None:
        raise BadRequestError("Background processing is temporarily unavailable. Please try again.")

    queue_name = processing_queue_name(mime_type, file_size)

    tc = trace_context if trace_context is not None else inject_trace_context()
    job_options: dict[str, object] = {"_queue_name": queue_name}
    if job_id is not None:
        job_options["_job_id"] = job_id
    enqueue_job = cast(Any, redis_core.arq_pool.enqueue_job)
    await enqueue_job(
        "process_upload",
        **job_options,
        user_id=user_id,
        upload_id=upload_id,
        quarantine_key=quarantine_key,
        original_filename=filename,
        mime_type=mime_type,
        expected_sha256=expected_sha256,
        trace_context=tc,
    )


def queue_processing_after_commit(
    db: AsyncSession,
    user_id: str,
    upload_id: str,
    quarantine_key: str,
    filename: str,
    mime_type: str,
    *,
    file_size: int = 0,
    trace_context: dict[str, str] | None = None,
    expected_sha256: str | None = None,
) -> None:
    """Persist an upload-processing job in the request transaction's outbox."""
    tc = trace_context if trace_context is not None else inject_trace_context()
    queue_name = processing_queue_name(mime_type, file_size)
    db.info.setdefault(PostCommitKey.JOBS, []).append(
        (
            "process_upload",
            outbox_kwargs(
                _queue_name=queue_name,
                user_id=user_id,
                upload_id=upload_id,
                quarantine_key=quarantine_key,
                original_filename=filename,
                mime_type=mime_type,
                expected_sha256=expected_sha256,
                trace_context=tc,
            ),
        )
    )
