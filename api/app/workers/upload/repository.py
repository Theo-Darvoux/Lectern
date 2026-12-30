import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select, update

import app.core.database.redis as redis_core
from app.core.database.post_commit import dispatch_pending_outbox, outbox_kwargs
from app.models.dead_letter import DeadLetterJob
from app.models.outbox import OutboxJob
from app.models.upload import Upload
from app.services.auth import get_full_auth_config
from app.workers.upload.context import WorkerContext

logger = logging.getLogger(__name__)

# pipeline_stage of an upload published as CLEAN; reruns read it to skip their work.
PUBLISHED_STAGE = 5
# A published row only leaves its status through cancellation or approval.
_FINAL_STATUSES = ("cancelled", "clean", "applied")
_UNSETTLED_PROCESSING = ("pending", "running")

_POST_SCAN_OUTBOX_NAMESPACE = uuid.UUID("a8adf5d8-6559-5cc8-a13b-6aa8f97af50c")


def _post_scan_outbox_id(upload_id: str) -> uuid.UUID:
    return uuid.uuid5(_POST_SCAN_OUTBOX_NAMESPACE, upload_id)


async def _retry_db[T](
    operation: Callable[[], Awaitable[T]],
    max_attempts: int = 3,
    base_delay: float = 0.5,
    context: str = "DB operation",
) -> T:
    """Helper to retry a database operation with exponential backoff."""
    for attempt in range(max_attempts):
        try:
            return await operation()
        except Exception as exc:
            if attempt == max_attempts - 1:
                logger.error("%s failed after %d attempts: %s", context, max_attempts, exc)
                raise
            delay = base_delay * (2**attempt)
            logger.warning(
                "%s retry %d/%d in %.1fs: %s", context, attempt + 1, max_attempts, delay, exc
            )
            await asyncio.sleep(delay)
    raise RuntimeError("Unreachable")


class UploadWorkerRepository:
    """Database-facing operations used by the upload worker pipeline."""

    def __init__(self, ctx: WorkerContext) -> None:
        self._ctx = ctx

    def _session_factory(self) -> Any:
        return self._ctx.db_sessionmaker

    async def update_upload_status(
        self,
        upload_id: str,
        status: str,
        *,
        sha256: str | None = None,
        content_sha256: str | None = None,
        final_key: str | None = None,
        thumbnail_key: str | None = None,
        thumbnail_status: str | None = None,
        error_detail: str | None = None,
        cas_key: str | None = None,
        cas_ref_count: int | None = None,
        processing_status: str | None = None,
        mime_type: str | None = None,
        size_bytes: int | None = None,
    ) -> bool:
        """Persist a lifecycle transition unless the upload was cancelled or published.

        Returns ``False`` when the row was left untouched.
        """
        session_factory = self._session_factory()
        if session_factory is None:
            return True

        async def _do_update() -> bool:
            async with session_factory() as session:
                values: dict[str, Any] = {
                    "status": status,
                    "updated_at": datetime.now(UTC),
                }
                if sha256 is not None:
                    values["sha256"] = sha256
                if content_sha256 is not None:
                    values["content_sha256"] = content_sha256
                if final_key is not None:
                    values["final_key"] = final_key
                if thumbnail_key is not None:
                    values["thumbnail_key"] = thumbnail_key
                if thumbnail_status is not None:
                    values["thumbnail_status"] = thumbnail_status
                if error_detail is not None:
                    values["error_detail"] = error_detail
                if cas_key is not None:
                    values["cas_key"] = cas_key
                if cas_ref_count is not None:
                    values["cas_ref_count"] = cas_ref_count
                if processing_status is not None:
                    values["processing_status"] = processing_status
                if mime_type is not None:
                    values["mime_type"] = mime_type
                if size_bytes is not None:
                    values["size_bytes"] = size_bytes

                statement = update(Upload).where(Upload.upload_id == upload_id)
                if status != "cancelled":
                    statement = statement.where(Upload.status.not_in(_FINAL_STATUSES))
                result = await session.execute(statement.values(**values))
                await session.commit()
                return bool(getattr(result, "rowcount", 0))

        return await _retry_db(_do_update, context=f"update_upload_status for {upload_id}")

    async def publish_clean_upload(
        self,
        upload_id: str,
        *,
        sha256: str,
        content_sha256: str,
        final_key: str,
        cas_key: str,
        cas_ref_count: int | None,
        mime_type: str | None = None,
        size_bytes: int | None = None,
        filename: str | None = None,
        post_scan_kwargs: dict[str, object] | None = None,
    ) -> bool:
        """Publish CLEAN unless an authoritative cancellation already won.

        The published stage is part of the same UPDATE, so a rerun never sees a
        published upload that still looks unprocessed. A row that is already clean is
        accepted because ``_retry_db`` repeats the update after a lost COMMIT reply.
        """
        session_factory = self._session_factory()
        if session_factory is None:
            return True

        values: dict[str, object] = {
            "status": "clean",
            "updated_at": datetime.now(UTC),
            "sha256": sha256,
            "content_sha256": content_sha256,
            "final_key": final_key,
            "cas_key": cas_key,
            "cas_ref_count": cas_ref_count,
            "processing_status": "pending",
            "pipeline_stage": PUBLISHED_STAGE,
        }
        if mime_type is not None:
            values["mime_type"] = mime_type
        if size_bytes is not None:
            values["size_bytes"] = size_bytes
        if filename is not None:
            values["filename"] = filename

        async def _do_update() -> bool:
            async with session_factory() as session:
                result = await session.execute(
                    update(Upload)
                    .where(
                        Upload.upload_id == upload_id,
                        Upload.status.not_in(("cancelled", "applied")),
                    )
                    .values(**values)
                )
                published = bool(result.rowcount)
                if published and post_scan_kwargs is not None:
                    outbox_id = _post_scan_outbox_id(upload_id)
                    if await session.get(OutboxJob, outbox_id) is None:
                        session.add(
                            OutboxJob(
                                id=outbox_id,
                                job_name="process_upload_post_scan",
                                args=[outbox_kwargs(**post_scan_kwargs)],
                            )
                        )
                await session.commit()
                return published

        return await _retry_db(_do_update, context=f"publish_clean_upload for {upload_id}")

    async def dispatch_durable_jobs(self) -> None:
        """Best-effort dispatch of DB-persisted intent until ARQ accepts enqueue."""
        session_factory = self._session_factory()
        if session_factory is None:
            return

        async with session_factory() as session:
            await dispatch_pending_outbox(session)

    async def update_processing_status(self, upload_id: str, processing_status: str) -> bool:
        """Move the post-scan state, unless the upload was cancelled or already completed."""
        session_factory = self._session_factory()
        if session_factory is None:
            return True

        async def _do_update() -> bool:
            async with session_factory() as session:
                result = await session.execute(
                    update(Upload)
                    .where(
                        Upload.upload_id == upload_id,
                        Upload.status != "cancelled",
                        Upload.processing_status != "complete",
                    )
                    .values(processing_status=processing_status, updated_at=datetime.now(UTC))
                )
                await session.commit()
                return bool(getattr(result, "rowcount", 0))

        return await _retry_db(_do_update, context=f"update_processing_status for {upload_id}")

    async def is_upload_cancelled(self, upload_id: str) -> bool:
        """Read the authoritative cancellation state from the upload row."""
        session_factory = self._session_factory()
        if session_factory is None:
            return False

        async def _do_get() -> bool:
            async with session_factory() as session:
                status = await session.scalar(
                    select(Upload.status).where(Upload.upload_id == upload_id)
                )
                return status == "cancelled"

        return await _retry_db(_do_get, context=f"is_upload_cancelled for {upload_id}")

    async def is_published(self, upload_id: str) -> bool:
        """Tell whether an earlier attempt published this upload and nobody cancelled it."""
        session_factory = self._session_factory()
        if session_factory is None:
            return False

        async def _do_get() -> bool:
            async with session_factory() as session:
                stage = await session.scalar(
                    select(Upload.pipeline_stage).where(
                        Upload.upload_id == upload_id, Upload.status != "cancelled"
                    )
                )
                return (stage or 0) >= PUBLISHED_STAGE

        return await _retry_db(_do_get, context=f"is_published for {upload_id}")

    async def get_processing_status(self, upload_id: str) -> str | None:
        """Read the post-scan state from the upload row."""
        session_factory = self._session_factory()
        if session_factory is None:
            return None

        async def _do_get() -> str | None:
            async with session_factory() as session:
                status: str | None = await session.scalar(
                    select(Upload.processing_status).where(Upload.upload_id == upload_id)
                )
                return status

        return await _retry_db(_do_get, context=f"get_processing_status for {upload_id}")

    async def list_stuck_processing(self, cutoff: datetime, limit: int) -> list[Upload]:
        """Return uploads that entered ``processing`` and made no progress since ``cutoff``."""
        async with self._session_factory()() as session:
            return list(
                await session.scalars(
                    select(Upload)
                    .where(Upload.status == "processing", Upload.updated_at < cutoff)
                    .order_by(Upload.updated_at)
                    .limit(limit)
                )
            )

    async def fail_stuck_upload(self, upload_id: str, cutoff: datetime, detail: str) -> bool:
        """Fail one stuck upload unless a worker touched it since it was listed."""
        async with self._session_factory()() as session:
            result = await session.execute(
                update(Upload)
                .where(
                    Upload.upload_id == upload_id,
                    Upload.status == "processing",
                    Upload.updated_at < cutoff,
                )
                .values(status="failed", error_detail=detail, updated_at=datetime.now(UTC))
            )
            await session.commit()
            return bool(result.rowcount)

    async def list_unsettled_post_scans(self, cutoff: datetime, limit: int) -> list[Upload]:
        """Return published uploads whose thumbnail job left no result since ``cutoff``.

        Text edits staged by the API are also ``clean``/``pending`` but never get such a
        job; they own no CAS reference. Approval also drops the reference, but the job of an
        ``applied`` upload still owes its webhook. Jobs the outbox still has to enqueue are
        skipped.
        """
        async with self._session_factory()() as session:
            uploads = list(
                await session.scalars(
                    select(Upload)
                    .where(
                        Upload.status.in_(("clean", "applied")),
                        Upload.processing_status.in_(_UNSETTLED_PROCESSING),
                        Upload.final_key.like("cas/%"),
                        or_(Upload.status == "applied", Upload.cas_ref_count > 0),
                        Upload.updated_at < cutoff,
                    )
                    .order_by(Upload.updated_at)
                    .limit(limit)
                )
            )
            undelivered = set(
                await session.scalars(
                    select(OutboxJob.id).where(
                        OutboxJob.id.in_([_post_scan_outbox_id(u.upload_id) for u in uploads]),
                        OutboxJob.delivered_at.is_(None),
                        OutboxJob.abandoned_at.is_(None),
                    )
                )
            )
        return [u for u in uploads if _post_scan_outbox_id(u.upload_id) not in undelivered]

    async def degrade_stuck_post_scan(self, upload_id: str, cutoff: datetime) -> bool:
        """Settle one stuck thumbnail job unless a worker touched the upload since."""
        async with self._session_factory()() as session:
            result = await session.execute(
                update(Upload)
                .where(
                    Upload.upload_id == upload_id,
                    Upload.status.in_(("clean", "applied")),
                    Upload.processing_status.in_(_UNSETTLED_PROCESSING),
                    Upload.updated_at < cutoff,
                )
                .values(processing_status="degraded", updated_at=datetime.now(UTC))
            )
            await session.commit()
            return bool(result.rowcount)

    async def get_auth_config(self) -> dict[str, Any]:
        """Fetch full auth config from DB with fallback defaults."""
        session_factory = self._session_factory()
        if session_factory is None:
            return {}

        async def _do_get() -> dict[str, Any]:
            async with session_factory() as session:
                return await get_full_auth_config(session)

        try:
            return await _retry_db(_do_get, context="get_auth_config in worker")
        except Exception:
            return {}

    async def insert_dead_letter(
        self,
        upload_id: str,
        job_name: str,
        payload: dict[str, Any],
        error: str,
        attempts: int,
    ) -> None:
        """Insert a failed worker job into dead_letter_jobs."""
        session_factory = self._session_factory()
        if session_factory is None:
            logger.error(
                "No DB session factory - cannot insert dead letter for upload %s",
                upload_id,
            )
            return

        async def _do_insert() -> None:
            async with session_factory() as session:
                dlj = DeadLetterJob(
                    job_name=job_name,
                    upload_id=upload_id,
                    payload=payload,
                    error_detail=error[:4000] if error else None,
                    attempts=attempts,
                )
                session.add(dlj)
                await session.commit()

        try:
            await _retry_db(_do_insert, context=f"insert_dead_letter for {upload_id}")
            logger.info(
                "Dead-lettered job %s for upload %s after %d attempts",
                job_name,
                upload_id,
                attempts,
            )
        except Exception:
            pass

    async def maybe_dispatch_webhook(self, upload_id: str) -> None:
        """Enqueue webhook dispatch if the upload row has a webhook_url."""
        session_factory = self._session_factory()
        if session_factory is None:
            return

        async def _check_webhook() -> str | None:
            async with session_factory() as session:
                row = await session.scalar(select(Upload).where(Upload.upload_id == upload_id))
                if (
                    row is None
                    or row.status not in ("clean", "applied")
                    or not row.final_key
                    or (
                        row.status == "clean"
                        and row.final_key.startswith("cas/")
                        and int(row.cas_ref_count or 0) <= 0
                    )
                ):
                    return None
                return row.webhook_url

        try:
            webhook_url = await _retry_db(
                _check_webhook, context=f"maybe_dispatch_webhook for {upload_id}"
            )
            if not webhook_url:
                return

            if redis_core.arq_pool is None:
                logger.warning("arq_pool unavailable - webhook for upload %s skipped", upload_id)
                return

            await redis_core.arq_pool.enqueue_job("dispatch_webhook", upload_id=upload_id)
        except Exception as exc:
            logger.warning("Failed to enqueue webhook for upload %s: %s", upload_id, exc)
