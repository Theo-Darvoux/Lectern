"""Arguments of the ``process_upload_post_scan`` job."""

from typing import Any

from app.core.common.upload_queues import processing_queue_name


def post_scan_job_kwargs(
    *,
    upload_id: str,
    user_id: str,
    quarantine_key: str,
    original_filename: str,
    mime_type: str,
    original_sha256: str,
    cas_key: str,
    cas_s3_key: str,
    initial_size: int,
) -> dict[str, Any]:
    """Build the job arguments, with the queue they belong to, as outbox and dead letters keep them."""
    return {
        "_queue_name": processing_queue_name(mime_type, initial_size),
        "upload_id": upload_id,
        "user_id": user_id,
        "quarantine_key": quarantine_key,
        "original_filename": original_filename,
        "mime_type": mime_type,
        "original_sha256": original_sha256,
        "cas_key": cas_key,
        "cas_s3_key": cas_s3_key,
        "initial_size": initial_size,
    }
