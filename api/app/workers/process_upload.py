import logging
from typing import Any

from app.core.observability.telemetry import extract_trace_context
from app.workers.upload.context import WorkerContext
from app.workers.upload.pipeline import UploadPipeline

logger = logging.getLogger(__name__)


async def process_upload(
    ctx: dict[str, Any],
    user_id: str,
    upload_id: str,
    quarantine_key: str,
    original_filename: str,
    mime_type: str,
    expected_sha256: str | None = None,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Background task: download -> scan -> strip metadata -> immutable CAS finalize."""
    from opentelemetry import context as otel_context

    worker_ctx = WorkerContext.from_arq_ctx(ctx)
    trace_ctx = extract_trace_context(trace_context or {})
    otel_token = otel_context.attach(trace_ctx)
    try:
        pipeline = UploadPipeline(
            worker_ctx,
            user_id=user_id,
            upload_id=upload_id,
            quarantine_key=quarantine_key,
            original_filename=original_filename,
            mime_type=mime_type,
            expected_sha256=expected_sha256,
        )
        await pipeline.run()
    finally:
        otel_context.detach(otel_token)
