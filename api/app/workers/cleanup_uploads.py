import logging
from collections.abc import Awaitable, Callable, Iterable, Set
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import and_, delete, exists, or_, select, update

from app.config import settings
from app.core.common.upload_keys import UPLOAD_QUOTA_PREFIX
from app.core.database.database import async_session_factory
from app.core.database.post_commit import (
    PostCommitKey,
    dispatch_post_commit_actions,
    persist_post_commit_jobs,
)
from app.core.storage.capacity import release_storage_reservation
from app.core.storage.facade import (
    abort_multipart_upload,
    delete_object,
    get_s3_client,
    list_multipart_uploads,
    object_exists,
)
from app.core.storage.liveness import (
    acquire_storage_lifecycle_xact_lock,
    live_storage_keys,
    storage_key_is_live,
)
from app.models.cas_staging_claim import CasStagingClaim
from app.models.dead_letter import DeadLetterJob
from app.models.material import MaterialVersion
from app.models.pull_request import PRFileClaim, PRStatus, PullRequest
from app.models.upload import Upload
from app.services.upload import TUS_ACTIVE_SESSIONS, TUS_STATE_PREFIX

logger = logging.getLogger(__name__)

# How long an operator can still rerun a dead-lettered upload.
DEAD_LETTER_RETENTION = timedelta(days=7)
_RERUN_START_MARGIN = timedelta(hours=6)
_ORPHAN_AGE = timedelta(hours=48)


async def _reap_expired_legacy_material_key(
    db,
    ctx: dict,  # type: ignore[type-arg]
    key: str,
    revert_cutoff: datetime,
    *,
    object_seen: bool,
) -> bool:
    """Delete an expired legacy object before removing its capacity-owning rows.

    Rows are locked across the object-store delete so a concurrent revert cannot
    resurrect a MaterialVersion after its bytes have been removed.
    """
    versions = list(
        (
            await db.scalars(
                select(MaterialVersion)
                .where(MaterialVersion.file_key == key)
                .execution_options(include_deleted=True)
                .with_for_update()
            )
        ).all()
    )
    if not versions:
        return False

    for version in versions:
        deleted_at = version.deleted_at
        if deleted_at is None:
            return True
        if deleted_at.tzinfo is None:
            deleted_at = deleted_at.replace(tzinfo=UTC)
        if deleted_at >= revert_cutoff:
            return True

    from app.workers.storage_ops import delete_storage_objects

    if object_seen or await object_exists(key):
        await delete_storage_objects(ctx, [key])

    for version in versions:
        await db.delete(version)
    await db.commit()
    return True


async def _live_tus_sessions(redis) -> tuple[set[str], set[str]]:
    """Return the S3 upload ids and upload ids referenced by live TUS session state."""
    s3_upload_ids: set[str] = set()
    upload_ids: set[str] = set()
    members = await redis.smembers(TUS_ACTIVE_SESSIONS)
    for raw_tid in list(members):
        tid = raw_tid.decode() if isinstance(raw_tid, bytes) else raw_tid
        state = await redis.hgetall(f"{TUS_STATE_PREFIX}{tid}")
        if not state:
            await redis.srem(TUS_ACTIVE_SESSIONS, tid)
            continue
        decoded = {
            (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
            for k, v in state.items()
        }
        if decoded.get("s3_upload_id"):
            s3_upload_ids.add(decoded["s3_upload_id"])
        if decoded.get("upload_id"):
            upload_ids.add(decoded["upload_id"])
    return s3_upload_ids, upload_ids


async def _expire_pending_uploads(redis) -> None:
    # Resumable sessions may stay pending for 24 hours, so the cutoff must exceed that.
    cutoff = datetime.now(UTC) - timedelta(hours=25)
    # An upload with a live TUS session is still active: its state key is refreshed
    # by every PATCH and only expires after TUS_STATE_TTL of inactivity, so it must
    # not be failed on created_at alone.
    _, live_tus_upload_ids = await _live_tus_sessions(redis)
    async with async_session_factory() as db:
        statement = (
            update(Upload).where(Upload.status == "pending").where(Upload.created_at < cutoff)
        )
        if live_tus_upload_ids:
            statement = statement.where(Upload.upload_id.notin_(sorted(live_tus_upload_ids)))
        rows = list(
            (
                await db.execute(
                    statement.values(
                        status="failed", error_detail="Upload never completed (timed out)"
                    ).returning(Upload.upload_id, Upload.user_id, Upload.quarantine_key)
                )
            ).all()
        )
        await db.commit()
    if rows:
        logger.info("Expired %d stale pending uploads (older than 25h)", len(rows))
    for upload_id, user_id, quarantine_key in rows:
        await release_storage_reservation(upload_id, redis)
        if quarantine_key:
            await redis.zrem(f"{UPLOAD_QUOTA_PREFIX}{user_id}", quarantine_key)


async def _expire_cas_staging_claims() -> None:
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        # A consumed claim proves who owns the file until its contribution is closed, and
        # approval requires it, so its expiry no longer applies.
        in_open_contribution = exists().where(PRFileClaim.file_key == CasStagingClaim.file_key)
        await db.execute(
            delete(CasStagingClaim).where(
                or_(
                    and_(CasStagingClaim.consumed_at.is_(None), CasStagingClaim.expires_at < now),
                    and_(
                        CasStagingClaim.consumed_at < now - timedelta(days=7),
                        ~in_open_contribution,
                    ),
                )
            )
        )
        await db.commit()


async def _expire_stale_pull_requests(redis) -> None:
    from app.services.pr.resources import _cleanup_pr_resources

    cutoff = datetime.now(UTC) - timedelta(days=settings.pr_expiry_days)
    async with async_session_factory() as db:
        db.info[PostCommitKey.JOBS] = []
        stale_prs = list(
            (
                await db.scalars(
                    select(PullRequest)
                    .where(
                        PullRequest.status == PRStatus.OPEN,
                        PullRequest.updated_at < cutoff,
                    )
                    .with_for_update(skip_locked=True)
                )
            ).all()
        )
        for pr in stale_prs:
            pr.status = PRStatus.REJECTED
            await _cleanup_pr_resources(db, pr, delete_staging=True, redis=redis)
        await persist_post_commit_jobs(db)
        await db.commit()
        await dispatch_post_commit_actions(db)
    if stale_prs:
        logger.info(
            "Expired %d stale Pull Requests (older than %d days)",
            len(stale_prs),
            settings.pr_expiry_days,
        )


async def _abort_stale_multipart_uploads(redis) -> None:
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    active_s3_ids, _ = await _live_tus_sessions(redis)
    # The DB is authoritative for live ownership. Never abort blindly when that
    # protection set cannot be loaded (same fail-closed rule as reconcile_multipart).
    try:
        async with async_session_factory() as db:
            rows = await db.scalars(
                select(Upload.upload_id).where(Upload.status.in_(("pending", "processing")))
            )
            live_upload_ids = {str(row) for row in rows}
    except Exception as exc:
        logger.error("cleanup: cannot load live uploads; skipping multipart abort: %s", exc)
        return
    aborted = 0
    async for mp in list_multipart_uploads():
        initiated = mp["Initiated"]
        if not isinstance(initiated, datetime) or initiated >= cutoff:
            continue
        s3_upload_id = cast(str, mp["UploadId"])
        key = cast(str, mp["Key"])
        # A live TUS session still references this multipart upload: its state key
        # is refreshed by every PATCH, so Initiated alone must not abort it.
        if s3_upload_id in active_s3_ids:
            continue
        # quarantine/{user_id}/{upload_id}/{filename}
        parts = key.split("/")
        upload_id = parts[2] if len(parts) >= 4 and parts[0] == "quarantine" else None
        # Skip if the DB shows this upload is still pending or processing.
        if upload_id and upload_id in live_upload_ids:
            continue
        await abort_multipart_upload(key, s3_upload_id)
        aborted += 1
    if aborted:
        logger.info("Aborted %d stale S3 multipart uploads (older than 24h)", aborted)


async def _collect_protected_keys() -> set[str]:
    """Return the staging and quarantine keys that something may still read."""
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        open_payloads = await db.scalars(
            select(PullRequest.payload).where(PullRequest.status == PRStatus.OPEN)
        )
        protected: set[str] = set()
        for payload in open_payloads:
            for op in cast(list[dict], payload):  # type: ignore[type-arg]
                for item in (op, *op.get("attachments", [])):
                    if item.get("file_key"):
                        protected.add(item["file_key"])

        unfinished = await db.scalars(
            select(Upload.quarantine_key).where(
                Upload.status.in_(("pending", "processing")), Upload.quarantine_key.is_not(None)
            )
        )
        protected.update(key for key in unfinished if key)
        rerunnable = await db.scalars(
            select(DeadLetterJob.payload).where(
                DeadLetterJob.job_name == "process_upload",
                DeadLetterJob.created_at > now - DEAD_LETTER_RETENTION,
                or_(
                    DeadLetterJob.resolved_at.is_(None),
                    DeadLetterJob.resolved_at > now - _RERUN_START_MARGIN,
                ),
            )
        )
        protected.update(
            str(payload["quarantine_key"])
            for payload in rerunnable
            if payload.get("quarantine_key")
        )
        long_resolved = await db.scalars(
            select(DeadLetterJob.payload).where(
                DeadLetterJob.job_name == "process_upload",
                DeadLetterJob.created_at > now - DEAD_LETTER_RETENTION,
                DeadLetterJob.resolved_at.is_not(None),
                DeadLetterJob.resolved_at <= now - _RERUN_START_MARGIN,
            )
        )
        stale_keys = [
            str(payload["quarantine_key"])
            for payload in long_resolved
            if payload.get("quarantine_key")
        ]
        if stale_keys:
            still_failed = await db.scalars(
                select(Upload.quarantine_key).where(
                    Upload.status == "failed",
                    Upload.quarantine_key.in_(stale_keys),
                )
            )
            protected.update(key for key in still_failed if key)
    return protected


async def _release_unused_cas_references(protected_keys: set[str]) -> None:
    """End the CAS ownership of finished uploads that no contribution picked up.

    The CAS objects themselves are shared, so only the orphan step deletes them.
    """
    async with async_session_factory() as db:
        uploads = await db.scalars(
            select(Upload)
            .where(
                Upload.status.in_(("clean", "failed", "malicious", "applied")),
                Upload.final_key.like("cas/%"),
                Upload.cas_ref_count > 0,
                Upload.updated_at < datetime.now(UTC) - _ORPHAN_AGE,
            )
            .with_for_update(skip_locked=True)
        )
        for upload in uploads:
            if upload.final_key not in protected_keys:
                upload.cas_ref_count = 0
        await db.commit()


async def _list_objects(prefix: str) -> dict[str, datetime]:
    """Map every object key under ``prefix`` to its last modification time."""
    objects: dict[str, datetime] = {}
    async with get_s3_client() as client:
        paginator = client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                modified = obj["LastModified"]
                if modified.tzinfo is None:
                    modified = modified.replace(tzinfo=UTC)
                objects[obj["Key"]] = modified
    return objects


async def _for_each_key(keys: Iterable[str], action: Callable[[str], Awaitable[None]]) -> None:
    """Apply ``action`` to every key, then raise if some of them failed."""
    errors: list[Exception] = []
    for key in keys:
        try:
            await action(key)
        except Exception as exc:
            logger.error("Cleanup of %s failed: %s", key, exc)
            errors.append(exc)
    if errors:
        raise ExceptionGroup("One or more objects could not be cleaned up", errors)


async def _delete_quarantine_objects(ctx: dict, protected_keys: set[str]) -> None:  # type: ignore[type-arg]
    from app.workers.storage_ops import delete_storage_objects

    cutoff = datetime.now(UTC) - timedelta(hours=2)
    expired = [
        key
        for key, modified in (await _list_objects("quarantine/")).items()
        if modified < cutoff and key not in protected_keys
    ]
    if expired:
        await delete_storage_objects(ctx, expired)
        logger.info("Deleted %d quarantine objects", len(expired))


async def _reap_expired_cas_versions() -> None:
    """Delete soft-deleted CAS versions that can no longer be reverted.

    Their objects are shared, so only the orphan step deletes them.
    """
    revert_cutoff = datetime.now(UTC) - timedelta(days=settings.pr_revert_grace_days)
    async with async_session_factory() as db:
        versions = (
            await db.scalars(
                select(MaterialVersion)
                .where(
                    MaterialVersion.file_key.like("cas/%"),
                    MaterialVersion.deleted_at.is_not(None),
                    MaterialVersion.deleted_at < revert_cutoff,
                )
                .execution_options(include_deleted=True)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for version in versions:
            await db.delete(version)
        await db.commit()
    if versions:
        logger.info("Reaped %d expired CAS MaterialVersion(s)", len(versions))


async def _delete_orphans(prefix: str, objects: dict[str, datetime]) -> None:
    """Delete the ``objects`` listed under ``prefix`` that no database row owns."""
    async with async_session_factory() as db:
        live = await live_storage_keys(db, prefix)

    # The 48h safety margin prevents deleting objects that are mid-upload or mid-finalize.
    cutoff = datetime.now(UTC) - _ORPHAN_AGE
    orphans = [key for key, modified in objects.items() if modified < cutoff and key not in live]

    async def delete_if_still_orphaned(key: str) -> None:
        # Candidate discovery is intentionally not deletion authority: the CAS key
        # can be re-adopted after the earlier DB/S3 snapshots. Serialize deletion
        # against new ownership admission and re-read liveness under that lock.
        async with async_session_factory() as db:
            await acquire_storage_lifecycle_xact_lock(db, key)
            if await storage_key_is_live(db, key):
                logger.info("Skipping orphan deletion because key became live: %s", key)
            else:
                await delete_object(key)
            await db.commit()

    await _for_each_key(orphans, delete_if_still_orphaned)
    if orphans:
        logger.info("Checked %d orphaned objects under %s", len(orphans), prefix)


async def _delete_legacy_orphans(ctx: dict, protected_keys: set[str]) -> None:  # type: ignore[type-arg]
    """Clean ``materials/`` and ``uploads/`` objects that nothing references any more.

    Expired ``materials/`` keys with DB owners are handled under row locks so reverts
    serialize against physical deletion.
    """
    from app.workers.storage_ops import delete_storage_objects

    now = datetime.now(UTC)
    revert_cutoff = now - timedelta(days=settings.pr_revert_grace_days)
    async with async_session_factory() as db:
        valid_keys = set(
            await db.scalars(
                select(MaterialVersion.file_key)
                .where(
                    MaterialVersion.file_key.is_not(None),
                    MaterialVersion.file_key.not_like("cas/%"),
                    (MaterialVersion.deleted_at.is_(None))
                    | (MaterialVersion.deleted_at >= revert_cutoff),
                )
                .execution_options(include_deleted=True)
            )
        )
        expired_material_keys = {
            key
            for key in await db.scalars(
                select(MaterialVersion.file_key)
                .where(
                    MaterialVersion.file_key.like("materials/%"),
                    MaterialVersion.deleted_at.is_not(None),
                    MaterialVersion.deleted_at < revert_cutoff,
                )
                .execution_options(include_deleted=True)
            )
            if key
        }

    materials = await _list_objects("materials/")
    objects = {**materials, **await _list_objects("uploads/")}
    kept = valid_keys | protected_keys
    orphans = {
        key for key, modified in objects.items() if modified < now - _ORPHAN_AGE and key not in kept
    }

    async def clean(key: str) -> None:
        # Reap expired legacy MaterialVersions only after their physical bytes are
        # confirmed absent/deleted. Capacity continues counting the rows until then.
        if key in expired_material_keys:
            async with async_session_factory() as db:
                if await _reap_expired_legacy_material_key(
                    db, ctx, key, revert_cutoff, object_seen=key in materials
                ):
                    return
        # A text edit staged under uploads/{user}/{upload}/ reserves capacity for as long
        # as its object exists.
        parts = key.split("/")
        reservation_ids = [parts[2]] if parts[0] == "uploads" and len(parts) > 3 else None
        await delete_storage_objects(ctx, [key], reservation_ids)

    absent = expired_material_keys - materials.keys() - protected_keys
    await _for_each_key(sorted(orphans | absent), clean)
    if orphans:
        logger.info("Cleanup triggered for %d legacy objects", len(orphans))


async def _verify_cas_objects(listed_keys: Set[str]) -> None:
    """Warn about CAS objects that a MaterialVersion references but storage lacks.

    We do NOT delete the DB row automatically — this requires manual investigation.
    """
    async with async_session_factory() as db:
        file_keys = await db.scalars(
            select(MaterialVersion.file_key).where(MaterialVersion.file_key.like("cas/%"))
        )
        referenced = {key for key in file_keys if key}
    missing_count = 0
    # Objects written after the listing look missing too, so ask storage about each suspect.
    for key in referenced - listed_keys:
        if not await object_exists(key):
            logger.warning("CAS object missing from S3 but referenced by MaterialVersion: %s", key)
            missing_count += 1
    if missing_count > 0:
        logger.warning("Found %d MaterialVersion(s) referencing missing CAS objects", missing_count)
    else:
        logger.info("All CAS-backed MaterialVersions verified")


async def cleanup_uploads(ctx: dict) -> None:  # type: ignore[type-arg]
    """Run every cleanup step; a failing step is reported at the end, not fatal to others."""
    logger.info("Running upload cleanup cron job")
    redis = ctx["redis"]
    failed_steps: list[str] = []

    async def step[T](name: str, work: Awaitable[T]) -> T | None:
        try:
            return await work
        except Exception:
            logger.exception("Cleanup step failed: %s", name)
            failed_steps.append(name)
            return None

    await step("expire pending uploads", _expire_pending_uploads(redis))
    await step("expire CAS staging claims", _expire_cas_staging_claims())
    await step("expire pull requests", _expire_stale_pull_requests(redis))
    await step("abort multipart uploads", _abort_stale_multipart_uploads(redis))

    # Without this set, the deletions below could remove files that are still needed.
    protected_keys = await step("collect protected keys", _collect_protected_keys())
    if protected_keys is not None:
        await step("release CAS references", _release_unused_cas_references(protected_keys))
        await step("delete quarantine objects", _delete_quarantine_objects(ctx, protected_keys))
        await step("delete legacy orphans", _delete_legacy_orphans(ctx, protected_keys))

    await step("reap expired CAS versions", _reap_expired_cas_versions())
    cas_objects = await step("list CAS objects", _list_objects("cas/"))
    if cas_objects is not None:
        await step("delete CAS orphans", _delete_orphans("cas/", cas_objects))
        await step("verify CAS objects", _verify_cas_objects(cas_objects.keys()))
    thumbnails = await step("list thumbnails", _list_objects("thumbnails/"))
    if thumbnails is not None:
        await step("delete thumbnail orphans", _delete_orphans("thumbnails/", thumbnails))

    if failed_steps:
        raise RuntimeError(f"Upload cleanup steps failed: {', '.join(failed_steps)}")
