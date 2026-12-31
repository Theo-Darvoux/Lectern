"""Authoritative, CAS-aware upload cancellation shared by every upload protocol."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import ConflictError, ServiceUnavailableError
from app.core.common.upload_keys import (
    UPLOAD_QUOTA_PREFIX,
    UPLOAD_STATUS_PREFIX,
)
from app.models.pull_request import PRFileClaim, PRStatus, PullRequest
from app.models.upload import Upload
from app.services.upload.keys import (
    UPLOAD_CANCEL_TTL,
    upload_cancel_key,
)

logger = logging.getLogger(__name__)

type DeleteObject = Callable[[str], Awaitable[None]]
type ReleaseReservation = Callable[[str, Any], Awaitable[None]]
type CleanupOperation = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class UploadCancellationResult:
    """Stable fields captured while the authoritative upload row was locked."""

    found: bool
    upload_id: str
    user_id: str
    quarantine_key: str | None = None
    final_key: str | None = None


def _thumbnail_owned_by_upload(thumbnail_key: str | None, upload_id: str) -> bool:
    return bool(thumbnail_key and thumbnail_key.endswith(f"/{upload_id}.webp"))


def _owned_non_shared_keys(
    *,
    user_id: str,
    row_quarantine_key: str | None,
    row_final_key: str | None,
    extra_object_keys: Iterable[str],
) -> set[str]:
    quarantine_prefix = f"quarantine/{user_id}/"
    uploads_prefix = f"uploads/{user_id}/"
    row_keys = {
        key
        for key in (row_quarantine_key, row_final_key)
        if key and (key.startswith(quarantine_prefix) or key.startswith(uploads_prefix))
    }
    # Protocol state was already ownership-checked by the caller. Accept its
    # explicit non-CAS keys even when a test/backend uses a nonstandard prefix.
    protocol_keys = {key for key in extra_object_keys if key and not key.startswith("cas/")}
    return row_keys | protocol_keys


async def _has_live_duplicate(db: AsyncSession, row: Upload, claimed_key: str) -> bool:
    """Whether another upload of the same user still holds the claimed content.

    An open contribution claims the content, not one upload, so it keeps its file when a
    duplicate goes. The duplicate is locked, so two cancellations cannot each count on the
    other. ``skip_locked``: approval locks these rows in its own order, and waiting for it
    here could deadlock; the cancellation is refused instead.
    """
    if not claimed_key.startswith("cas/"):
        return False
    duplicate = await db.scalar(
        select(Upload.upload_id)
        .where(
            Upload.final_key == claimed_key,
            Upload.user_id == row.user_id,
            Upload.upload_id != row.upload_id,
            Upload.status == "clean",
            Upload.cas_ref_count > 0,
        )
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    return duplicate is not None


async def _clear_cached_upload_state(
    redis: Redis[Any],
    *,
    quarantine_key: str | None,
) -> None:
    if quarantine_key:
        await redis.delete(f"{UPLOAD_STATUS_PREFIX}{quarantine_key}")


async def _release_quota_members(
    redis: Redis[Any],
    *,
    upload_id: str,
    user_id: str,
    object_keys: set[str],
) -> None:
    quota_key = f"{UPLOAD_QUOTA_PREFIX}{user_id}"
    staging_key = f"staging:{user_id}:{upload_id}"
    raw_members = await redis.zrange(quota_key, 0, -1)
    members = {value.decode() if isinstance(value, bytes) else str(value) for value in raw_members}
    cleanup_members = {staging_key, *object_keys}
    cleanup_members.update(
        value
        for value in members
        if value == staging_key
        or value.startswith(f"quarantine/{user_id}/{upload_id}/")
        or value.startswith(f"uploads/{user_id}/{upload_id}/")
    )
    if cleanup_members:
        await redis.zrem(quota_key, *cleanup_members)


async def cancel_upload_lifecycle(
    *,
    upload_id: str,
    user_id: str,
    redis: Redis[Any],
    db: AsyncSession,
    reason: str,
    delete_object_fn: DeleteObject,
    release_reservation_fn: ReleaseReservation,
    cleanup_operations: Iterable[CleanupOperation] = (),
    extra_object_keys: Iterable[str] = (),
    known_owned: bool = False,
) -> UploadCancellationResult:
    """Cancel one upload and release all lifecycle ownership exactly once.

    Callers must hold :func:`upload_lifecycle_lock_name` for ``upload_id``.
    Protocol callers may additionally hold their protocol-state lock and only
    delete that retry state after this function succeeds.
    """

    owner_id = uuid.UUID(user_id)
    row = await db.scalar(select(Upload).where(Upload.upload_id == upload_id).with_for_update())
    if row is not None and row.user_id != owner_id:
        if known_owned:
            raise ServiceUnavailableError(
                "Upload cancellation ownership is inconsistent. Retry after reconciliation."
            )
        return UploadCancellationResult(found=False, upload_id=upload_id, user_id=user_id)
    if row is None and not known_owned:
        return UploadCancellationResult(found=False, upload_id=upload_id, user_id=user_id)

    if row is not None and row.status == "applied":
        raise ConflictError("This upload has already been applied and can no longer be cancelled")

    if row is not None:
        claimed_keys = [key for key in (row.quarantine_key, row.final_key) if key]
        if claimed_keys:
            active_claim = await db.scalar(
                select(PRFileClaim.file_key)
                .join(PullRequest, PullRequest.id == PRFileClaim.pr_id)
                .where(
                    PRFileClaim.file_key.in_(claimed_keys),
                    PullRequest.status == PRStatus.OPEN,
                    PullRequest.author_id == owner_id,
                )
                .limit(1)
            )
            if active_claim is not None and not await _has_live_duplicate(db, row, active_claim):
                raise ConflictError(
                    "This upload is attached to an open contribution. "
                    "Cancel or reject the contribution before deleting the upload."
                )

    row_quarantine_key = row.quarantine_key if row is not None else None
    row_final_key = row.final_key if row is not None else None
    raw_thumbnail_key = getattr(row, "thumbnail_key", None) if row is not None else None
    row_thumbnail_key = (
        raw_thumbnail_key if isinstance(raw_thumbnail_key, str) and raw_thumbnail_key else None
    )
    if row is not None:
        row.cas_ref_count = 0
        row.status = "cancelled"
        row.error_detail = reason
        await db.commit()

    # The DB row is authoritative. The Redis marker gives active workers a fast
    # cancellation check and is intentionally written before any fallible cleanup.
    try:
        await redis.set(upload_cancel_key(upload_id), "1", ex=UPLOAD_CANCEL_TTL)
        await _clear_cached_upload_state(
            redis,
            quarantine_key=row_quarantine_key,
        )
    except Exception as exc:
        raise ServiceUnavailableError(
            "Upload was cancelled, but cancellation coordination is incomplete. Retry cancellation."
        ) from exc

    object_keys = _owned_non_shared_keys(
        user_id=user_id,
        row_quarantine_key=row_quarantine_key,
        row_final_key=row_final_key,
        extra_object_keys=extra_object_keys,
    )
    if row_thumbnail_key and _thumbnail_owned_by_upload(row_thumbnail_key, upload_id):
        object_keys.add(row_thumbnail_key)

    cleanup_errors: list[BaseException] = []
    for operation in cleanup_operations:
        try:
            await operation()
        except Exception as exc:
            cleanup_errors.append(exc)
    for object_key in object_keys:
        try:
            await delete_object_fn(object_key)
        except Exception as exc:
            cleanup_errors.append(exc)

    if cleanup_errors:
        logger.warning(
            "Cancellation for upload %s retained retry state after cleanup failure: %s",
            upload_id,
            cleanup_errors[0],
        )
        raise ServiceUnavailableError(
            "Upload was cancelled, but storage cleanup is incomplete. Retry cancellation."
        ) from cleanup_errors[0]

    if row is not None and row_thumbnail_key:
        thumbnail_row = await db.scalar(
            select(Upload)
            .where(Upload.upload_id == upload_id, Upload.user_id == owner_id)
            .with_for_update()
        )
        if thumbnail_row is not None:
            thumbnail_row.thumbnail_key = None
            thumbnail_row.thumbnail_status = "failed"
            await db.commit()

    try:
        await _release_quota_members(
            redis,
            upload_id=upload_id,
            user_id=user_id,
            object_keys=object_keys,
        )
        await release_reservation_fn(upload_id, redis)
    except Exception as exc:
        raise ServiceUnavailableError(
            "Upload was cancelled, but quota cleanup is incomplete. Retry cancellation."
        ) from exc

    return UploadCancellationResult(
        found=row is not None or known_owned,
        upload_id=upload_id,
        user_id=user_id,
        quarantine_key=row_quarantine_key,
        final_key=row_final_key,
    )
