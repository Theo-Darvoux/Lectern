"""Background post-scan processing: thumbnail and publish derived metadata.

Called by process_upload after the scan gate passes.  The file is already in
CAS (without a thumbnail) and the upload row is status=clean,
processing_status=pending.

Failure behaviour:
  - Thumbnail failures are soft: the sanitized CAS object remains accessible.
  - A failed download of the sanitized object marks post-processing degraded.
  - Unexpected failures are retried, then dead-lettered and marked degraded.
  - A settled state (complete | degraded) sends the webhook and triggers pending
    auto-merge PRs. A failed auto-merge is retried on its own: the settled state stays
    and the thumbnail is not rendered again.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from app.core.common.upload_keys import UPLOAD_QUOTA_PREFIX, UPLOAD_STATUS_PREFIX
from app.core.events.processing import ProcessingFile
from app.core.observability.telemetry import get_tracer
from app.core.security.processing_paths import make_processing_temp_path
from app.core.storage.facade import delete_object, upload_file_multipart
from app.core.storage.liveness import storage_lifecycle_lock
from app.models.material import MaterialVersion
from app.models.upload import Upload
from app.routers.upload.cancellation import upload_cancel_key
from app.schemas.material import UploadStatus
from app.workers.retry import retry_unless_exhausted
from app.workers.upload.auto_merge import trigger_pending_auto_merges
from app.workers.upload.cache_repo import UploadCacheRepository
from app.workers.upload.constants import _STAGE_TOTAL
from app.workers.upload.context import WorkerContext
from app.workers.upload.lifecycle_lock import upload_lifecycle_guard
from app.workers.upload.post_scan_job import post_scan_job_kwargs
from app.workers.upload.repository import UploadWorkerRepository
from app.workers.upload.stages.download import run_download_and_validate
from app.workers.upload.stages.thumbnail import run_thumbnail_stage

logger = logging.getLogger(__name__)

# Seconds before the second and third attempts.
_RETRY_DELAYS = (10, 60)
# Max total attempts for thumbnail generation after a non-deterministic error
# (timeout, crashed renderer). Render errors (ValueError) are not retried.
_THUMB_MAX_ATTEMPTS = 2


async def _publish_postprocessed_upload(
    worker_ctx: WorkerContext,
    *,
    upload_id: str,
    update_values: dict[str, Any],
) -> bool:
    """Publish the post-scan result unless the upload lost its file meanwhile.

    An approved upload is ``applied`` and holds no CAS reference: its file now belongs to
    a MaterialVersion. It still gets its result, and keeps that status.
    """
    session_factory = worker_ctx.db_sessionmaker
    if session_factory is None:
        return False

    async with session_factory() as session:
        upload = await session.scalar(
            select(Upload).where(Upload.upload_id == upload_id).with_for_update()
        )
        if upload is None or not (
            upload.status == "applied"
            or (upload.status == "clean" and int(upload.cas_ref_count or 0) > 0)
        ):
            logger.warning(
                "Skipping post-scan publication for upload %s in status %s with CAS refs %s",
                upload_id,
                upload.status if upload is not None else "missing",
                upload.cas_ref_count if upload is not None else "missing",
            )
            return False
        if await worker_ctx.redis.exists(upload_cancel_key(upload_id)) == 1:
            logger.info("Skipping post-scan publication for cancelled upload %s", upload_id)
            return False

        for key, value in update_values.items():
            setattr(upload, key, value)

        # A reviewer may approve the contribution before post-processing settles;
        # apply_pr then copied an empty thumbnail into the MaterialVersion. Backfill
        # those versions now, otherwise they never get the generated thumbnail.
        backfilled_material_ids: list[uuid.UUID] = []
        thumbnail_status = update_values.get("thumbnail_status")
        if upload.final_key and upload.user_id is not None and thumbnail_status is not None:
            backfill_values: dict[str, Any] = {"thumbnail_status": thumbnail_status}
            if update_values.get("thumbnail_key"):
                backfill_values["thumbnail_key"] = update_values["thumbnail_key"]
            result = await session.execute(
                update(MaterialVersion)
                .where(
                    MaterialVersion.file_key == upload.final_key,
                    MaterialVersion.author_id == upload.user_id,
                    MaterialVersion.thumbnail_key.is_(None),
                    MaterialVersion.thumbnail_status.is_(None),
                )
                .values(**backfill_values)
                .returning(MaterialVersion.material_id)
            )
            backfilled_material_ids = list(result.scalars().all())
        await session.commit()

    if backfilled_material_ids:
        logger.info(
            "Backfilled thumbnail for %d material version(s) of upload %s",
            len(backfilled_material_ids),
            upload_id,
        )
        with contextlib.suppress(Exception):
            await worker_ctx.redis.delete(
                *{f"thumbnail:v1:{material_id}" for material_id in backfilled_material_ids}
            )
    return True


async def _settle_degraded_post_scan(
    worker_ctx: WorkerContext, repo: UploadWorkerRepository, upload_id: str
) -> bool:
    """Accept the upload without derived metadata. ``False`` when it was cancelled."""
    async with upload_lifecycle_guard(worker_ctx.redis, upload_id):
        if not await repo.update_processing_status(upload_id, "degraded"):
            return False
        if await worker_ctx.redis.exists(upload_cancel_key(upload_id)) == 1:
            return False
        await repo.maybe_dispatch_webhook(upload_id)
    return True


async def process_upload_post_scan(
    ctx: dict[str, Any],
    upload_id: str,
    user_id: str,
    quarantine_key: str,
    original_filename: str,
    mime_type: str,
    original_sha256: str,
    cas_key: str,
    cas_s3_key: str,
    initial_size: int,
) -> None:
    """Generate derived metadata for a previously scanned, immutable CAS object.

    The thumbnail is rendered from the sanitized CAS object created by the scan
    job, which is never overwritten.
    """
    worker_ctx = WorkerContext.from_arq_ctx(ctx)
    repo = UploadWorkerRepository(worker_ctx)
    payload = post_scan_job_kwargs(
        upload_id=upload_id,
        user_id=user_id,
        quarantine_key=quarantine_key,
        original_filename=original_filename,
        mime_type=mime_type,
        original_sha256=original_sha256,
        cas_key=cas_key,
        cas_s3_key=cas_s3_key,
        initial_size=initial_size,
    )

    try:
        status = await repo.get_processing_status(upload_id)
        # On a rerun, a settled state means that only the auto-merge is left to do. A
        # first attempt on a degraded upload is an operator retrying its dead letter.
        settled = status == "complete" or (status == "degraded" and worker_ctx.job_try > 1)
        if not settled:
            settled = await _run_post_processing(
                worker_ctx,
                repo,
                upload_id=upload_id,
                user_id=user_id,
                quarantine_key=quarantine_key,
                original_filename=original_filename,
                mime_type=mime_type,
                cas_s3_key=cas_s3_key,
            )
    except Exception as exc:
        logger.exception(
            "Post-scan processing failed for upload %s (attempt %d)", upload_id, worker_ctx.job_try
        )
        retry_unless_exhausted(worker_ctx.job_try, _RETRY_DELAYS, exc)
        settled = await _handle_permanent_failure(
            worker_ctx, repo, exc=exc, attempts=worker_ctx.job_try, payload=payload
        )

    if not settled:
        return
    try:
        await trigger_pending_auto_merges(worker_ctx, cas_s3_key)
    except Exception as exc:
        retry_unless_exhausted(worker_ctx.job_try, _RETRY_DELAYS, exc)
        await _dead_letter_auto_merge(repo, exc=exc, attempts=worker_ctx.job_try, payload=payload)


async def _run_post_processing(
    worker_ctx: WorkerContext,
    repo: UploadWorkerRepository,
    *,
    upload_id: str,
    user_id: str,
    quarantine_key: str,
    original_filename: str,
    mime_type: str,
    cas_s3_key: str,
) -> bool:
    """Render and publish the thumbnail. ``False`` when the upload was cancelled."""
    if not await repo.update_processing_status(upload_id, "running"):
        return False

    tmp_path = make_processing_temp_path(prefix="upload-post-scan-")

    pf = None
    thumbnail_path: str | None = None

    try:
        try:
            download_result = await run_download_and_validate(
                tmp_path,
                cas_s3_key,
                original_filename,
                mime_type,
                expected_sha256=None,
                upload_id=upload_id,
            )
        except Exception as exc:
            logger.error(
                "Post-scan download of sanitized object failed for upload %s: %s — "
                "file remains available without a thumbnail.",
                upload_id,
                exc,
            )
            return await _settle_degraded_post_scan(worker_ctx, repo, upload_id)

        pf = download_result.pf
        auth_config = await repo.get_auth_config()
        thumbnail_path, thumbnail_status = await _render_thumbnail(
            pf,
            download_result.actual_mime,
            original_filename,
            upload_id=upload_id,
            config=auth_config,
        )

        # CAS objects are immutable and already contain the sanitized bytes.
        # Background processing adds a thumbnail but never rewrites the CAS key.
        # Hold the deterministic thumbnail lifecycle lock from physical write through
        # authoritative Upload.thumbnail_key publication. A stale admin prune must
        # therefore either delete first (and this retry rewrites) or observe the newly
        # published thumbnail and skip deletion.
        thumbnail_key: str | None = None
        async with contextlib.AsyncExitStack() as storage_guard:
            if thumbnail_path:
                cas_id = cas_s3_key.split("/", 1)[-1]
                candidate_key = f"thumbnails/{cas_id}/{upload_id}.webp"
                await storage_guard.enter_async_context(
                    storage_lifecycle_lock(worker_ctx.db_sessionmaker, candidate_key)
                )
                if await _upload_thumbnail(thumbnail_path, candidate_key, upload_id):
                    thumbnail_key = candidate_key
                else:
                    thumbnail_status = "failed"
                thumbnail_path = None  # already cleaned up

            published = await _publish_complete(
                worker_ctx,
                repo,
                upload_id=upload_id,
                user_id=user_id,
                quarantine_key=quarantine_key,
                thumbnail_status=thumbnail_status,
                thumbnail_key=thumbnail_key,
            )

        if not published:
            if thumbnail_key:
                try:
                    await delete_object(thumbnail_key)
                except Exception as exc:
                    logger.warning(
                        "Failed to remove unpublished thumbnail %s: %s",
                        thumbnail_key,
                        exc,
                    )
            return False

        await _delete_quarantine(worker_ctx, user_id, quarantine_key)

        logger.info(
            "Post-scan processing complete for upload %s (thumbnail=%s).",
            upload_id,
            thumbnail_key is not None,
        )
        return True

    finally:
        if pf is not None:
            pf.cleanup()
        elif tmp_path is not None:
            with contextlib.suppress(Exception):
                tmp_path.unlink(missing_ok=True)
        if thumbnail_path:
            with contextlib.suppress(Exception):
                Path(thumbnail_path).unlink(missing_ok=True)


async def _render_thumbnail(
    pf: ProcessingFile,
    actual_mime: str,
    original_filename: str,
    *,
    upload_id: str,
    config: Any,
) -> tuple[str | None, str]:
    """Return the thumbnail path and status. A failure is soft: retried, then accepted."""
    tracer = get_tracer()
    for attempt in range(1, _THUMB_MAX_ATTEMPTS + 1):
        try:
            thumbnail_path = await run_thumbnail_stage(
                pf, actual_mime, original_filename, tracer, config=config
            )
            # None means no thumbnail for this file — not a failure, no retry needed.
            return thumbnail_path, "ok" if thumbnail_path else "skipped"
        except ValueError as exc:
            # Render and parser errors are deterministic: the same bytes fail again.
            logger.warning(
                "Thumbnail generation failed for upload %s: %s — proceeding without thumbnail.",
                upload_id,
                exc,
            )
            return None, "failed"
        except Exception as exc:
            if attempt < _THUMB_MAX_ATTEMPTS:
                logger.warning(
                    "Thumbnail attempt %d/%d failed for upload %s: %s — retrying in 2s.",
                    attempt,
                    _THUMB_MAX_ATTEMPTS,
                    upload_id,
                    exc,
                )
                await asyncio.sleep(2)
            else:
                logger.warning(
                    "Thumbnail generation failed for upload %s after %d attempts: %s"
                    " — proceeding without thumbnail.",
                    upload_id,
                    _THUMB_MAX_ATTEMPTS,
                    exc,
                )
    return None, "failed"


async def _upload_thumbnail(thumbnail_path: str, thumbnail_key: str, upload_id: str) -> bool:
    """Store the rendered file and remove the local copy. The caller holds the key's lock."""
    try:
        await asyncio.wait_for(
            upload_file_multipart(
                Path(thumbnail_path),
                thumbnail_key,
                content_type="image/webp",
            ),
            timeout=30.0,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Thumbnail upload failed for upload %s: %s — skipping thumbnail.",
            upload_id,
            exc,
        )
        return False
    finally:
        with contextlib.suppress(Exception):
            Path(thumbnail_path).unlink(missing_ok=True)


async def _publish_complete(
    worker_ctx: WorkerContext,
    repo: UploadWorkerRepository,
    *,
    upload_id: str,
    user_id: str,
    quarantine_key: str,
    thumbnail_status: str,
    thumbnail_key: str | None,
) -> bool:
    """Persist and announce the result. ``False`` when the upload lost its file meanwhile."""
    update_values: dict[str, Any] = {
        "processing_status": "complete",
        "thumbnail_status": thumbnail_status,
    }
    if thumbnail_key:
        update_values["thumbnail_key"] = thumbnail_key

    async with upload_lifecycle_guard(worker_ctx.redis, upload_id):
        published = await _publish_postprocessed_upload(
            worker_ctx,
            upload_id=upload_id,
            update_values=update_values,
        )
        if published:
            # Still under the lifecycle lock, so a cancellation cannot be
            # overwritten by this event.
            await _emit_complete(worker_ctx, user_id, quarantine_key)
            await repo.maybe_dispatch_webhook(upload_id)
    return published


async def _delete_quarantine(worker_ctx: WorkerContext, user_id: str, quarantine_key: str) -> None:
    try:
        await delete_object(quarantine_key)
        try:
            await worker_ctx.redis.zrem(f"{UPLOAD_QUOTA_PREFIX}{user_id}", quarantine_key)
        except Exception as exc:
            logger.warning(
                "Deleted quarantine %s but failed to release quota membership: %s",
                quarantine_key,
                exc,
            )
    except Exception as exc:
        logger.warning("Failed to delete quarantine %s: %s", quarantine_key, exc)


async def _emit_complete(worker_ctx: WorkerContext, user_id: str, quarantine_key: str) -> None:
    """Refresh the cached CLEAN event. Best effort: the upload row is authoritative."""
    status_key = f"{UPLOAD_STATUS_PREFIX}{quarantine_key}"
    try:
        cached_json = await worker_ctx.redis.get(status_key)
        payload = json.loads(cached_json) if cached_json else {}
        if not payload.get("result"):
            return
        payload["result"]["processing_status"] = "complete"
        payload["status"] = UploadStatus.CLEAN
        payload["detail"] = "Processing complete"
        payload["stage_index"] = _STAGE_TOTAL - 1
        payload["stage_percent"] = 1.0
        payload["overall_percent"] = 100
        cache = UploadCacheRepository(worker_ctx.redis)
        await cache.emit_event(status_key, user_id, json.dumps(payload))
    except Exception as exc:
        logger.warning("Failed to emit post-scan completion for %s: %s", quarantine_key, exc)


async def _handle_permanent_failure(
    worker_ctx: WorkerContext,
    repo: UploadWorkerRepository,
    *,
    exc: Exception,
    attempts: int,
    payload: dict[str, Any],
) -> bool:
    """Mark the upload degraded unless it was cancelled or its result was published."""
    upload_id = str(payload["upload_id"])
    if not await _settle_degraded_post_scan(worker_ctx, repo, upload_id):
        # The failure may have come after the result was committed.
        return await repo.get_processing_status(upload_id) == "complete"
    await repo.insert_dead_letter(
        upload_id,
        job_name="process_upload_post_scan",
        payload=payload,
        error=str(exc),
        attempts=attempts,
    )
    logger.error(
        "Post-scan processing permanently failed for upload %s after %d attempts — "
        "serving the sanitized CAS object without derived metadata. Dead-letter inserted.",
        upload_id,
        attempts,
    )
    return True


async def _dead_letter_auto_merge(
    repo: UploadWorkerRepository,
    *,
    exc: Exception,
    attempts: int,
    payload: dict[str, Any],
) -> None:
    """Give up on an auto-merge. Retrying the dead letter runs the merge again."""
    await repo.insert_dead_letter(
        str(payload["upload_id"]),
        job_name="process_upload_post_scan",
        payload=payload,
        error=f"Auto-merge failed: {exc}",
        attempts=attempts,
    )


async def settle_stuck_post_scan(
    worker_ctx: WorkerContext, upload: Upload, cutoff: datetime
) -> bool:
    """Settle an upload whose post-scan job is gone, so nothing waits for it any longer."""
    repo = UploadWorkerRepository(worker_ctx)
    async with upload_lifecycle_guard(worker_ctx.redis, upload.upload_id):
        if not await repo.degrade_stuck_post_scan(upload.upload_id, cutoff):
            return False
        await repo.maybe_dispatch_webhook(upload.upload_id)
    final_key = upload.final_key or ""
    try:
        await trigger_pending_auto_merges(worker_ctx, final_key)
    except Exception as exc:
        await _dead_letter_auto_merge(
            repo,
            exc=exc,
            attempts=1,
            payload=post_scan_job_kwargs(
                upload_id=upload.upload_id,
                user_id=str(upload.user_id),
                quarantine_key=upload.quarantine_key or "",
                original_filename=upload.filename,
                mime_type=upload.mime_type or "",
                original_sha256=upload.sha256 or "",
                cas_key=upload.cas_key or "",
                cas_s3_key=final_key,
                initial_size=upload.size_bytes or 0,
            ),
        )
    return True
