"""Global object-storage capacity limit.

Stored bytes are summed from PostgreSQL. Redis only holds the reservations of
uploads that no database row represents yet. Callers commit the owning row
before releasing its reservation, so an upload can briefly count twice.
"""

import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import BadRequestError
from app.core.common.upload_errors import UploadErrorCode
from app.core.database.redis import RedisClient
from app.core.storage.facade import list_objects
from app.core.storage.liveness import upload_holds_objects
from app.models.cas_staging_claim import CasStagingClaim
from app.models.material import MaterialVersion
from app.models.upload import Upload

logger = logging.getLogger(__name__)

_LUA_DIR = Path(__file__).parents[1] / "database" / "lua"
_STORAGE_RESERVE_SCRIPT = (_LUA_DIR / "storage_reserve.lua").read_text(encoding="utf-8")
_STORAGE_RENEW_SCRIPT = (_LUA_DIR / "storage_renew.lua").read_text(encoding="utf-8")
_STORAGE_RELEASE_SCRIPT = (_LUA_DIR / "storage_release.lua").read_text(encoding="utf-8")
_STORAGE_RESERVATION_EXPIRIES = "storage:upload_reservations:expiries"
_STORAGE_RESERVATION_SIZES = "storage:upload_reservations:sizes"
_STORAGE_RESERVATION_TOTAL = "storage:upload_reservations:total"
_STORAGE_RESERVATION_KEYS = [
    _STORAGE_RESERVATION_EXPIRIES,
    _STORAGE_RESERVATION_SIZES,
    _STORAGE_RESERVATION_TOTAL,
]
_STORAGE_RESERVATION_TTL = 3 * 3600
# The sum takes about 70 ms with 50,000 versions, and a batch ZIP checks every file.
_USAGE_CACHE_SECONDS = 5.0
_BUCKET_BYTES_KEY = "storage:bucket_bytes"
_BUCKET_BYTES_TTL = 600
_cached_usage: tuple[float, int] | None = None  # (monotonic deadline, bytes)


async def get_storage_usage(db: AsyncSession) -> int:
    """Return the bytes of every distinct object owned by a database row.

    Soft-deleted versions and expired claims count until cleanup removes them,
    because their bytes still exist. ``uploads/`` staging objects are left out:
    their reservation is held until the object itself is deleted.
    """
    owned = union_all(
        select(
            MaterialVersion.file_key.label("key"), MaterialVersion.file_size.label("size")
        ).where(MaterialVersion.file_key.is_not(None)),
        select(Upload.final_key, Upload.size_bytes).where(
            Upload.final_key.like("cas/%"),
            upload_holds_objects(datetime.now(UTC)),
        ),
        select(CasStagingClaim.file_key, CasStagingClaim.size_bytes),
    ).subquery()
    objects = select(func.max(owned.c.size).label("size")).group_by(owned.c.key).subquery()
    usage = await db.scalar(
        select(func.sum(objects.c.size)).execution_options(include_deleted=True)
    )
    return int(usage or 0)


async def get_bucket_bytes(redis: RedisClient) -> int:
    """Return the size of every object in the bucket, as the storage provider counts it.

    Unlike ``get_storage_usage`` this includes thumbnails, avatars, staging files and
    orphans. It lists the whole bucket, so the result is reused for ten minutes.
    """
    cached = await redis.get(_BUCKET_BYTES_KEY)
    if cached is not None:
        return int(cached)
    total = 0
    async for obj in list_objects():
        total += obj["Size"]
    await redis.set(_BUCKET_BYTES_KEY, total, ex=_BUCKET_BYTES_TTL)
    return total


async def forget_bucket_bytes(redis: RedisClient) -> None:
    """Make the next ``get_bucket_bytes`` list the bucket again."""
    await redis.delete(_BUCKET_BYTES_KEY)


async def _recent_storage_usage(db: AsyncSession) -> int:
    global _cached_usage
    if _cached_usage is None or time.monotonic() >= _cached_usage[0]:
        usage = await get_storage_usage(db)
        _cached_usage = (time.monotonic() + _USAGE_CACHE_SECONDS, usage)
    return _cached_usage[1]


async def _run_reservation_script(
    script: str,
    size_bytes: int,
    reservation_id: str,
    redis: RedisClient,
    db: AsyncSession,
    ttl_seconds: int,
) -> None:
    """Run a capacity script; raise STORAGE_FULL when it refuses the reservation."""
    if ttl_seconds <= 0:
        raise ValueError("reservation TTL must be positive")
    if not settings.max_storage_gb:
        return

    usage = await _recent_storage_usage(db)
    max_bytes = int(settings.max_storage_gb * 1024 * 1024 * 1024)
    now = int(time.time())
    try:
        run = redis.register_script(script)
        accepted = int(
            await run(
                keys=_STORAGE_RESERVATION_KEYS,
                args=[reservation_id, size_bytes, now + ttl_seconds, now, max_bytes, usage],
                client=redis,
            )
        )
    except Exception as exc:
        logger.error("Cannot enforce the global storage reservation: %s", exc)
        raise BadRequestError(
            "Storage capacity is temporarily unavailable. Please try again later."
        ) from exc

    if not accepted:
        logger.warning(
            "Storage limit reached: %d bytes stored, %d bytes requested, %d bytes limit",
            usage,
            size_bytes,
            max_bytes,
        )
        raise BadRequestError(
            f"Global storage limit reached ({settings.max_storage_gb} GB). "
            "Please contact an administrator.",
            code=UploadErrorCode.STORAGE_FULL,
        )


async def reserve_storage_limit(
    size_bytes: int,
    reservation_id: str,
    redis: RedisClient,
    db: AsyncSession,
    *,
    ttl_seconds: int = _STORAGE_RESERVATION_TTL,
) -> None:
    """Atomically reserve global capacity for an in-flight upload.

    Each process reuses its sum for a few seconds. Uploads that commit and release
    their reservation meanwhile are missed, so the limit can be slightly exceeded.
    The next sum counts them, so the overshoot never accumulates.
    """
    await _run_reservation_script(
        _STORAGE_RESERVE_SCRIPT, size_bytes, reservation_id, redis, db, ttl_seconds
    )


async def renew_storage_reservation(
    size_bytes: int,
    reservation_id: str,
    redis: RedisClient,
    db: AsyncSession,
    *,
    ttl_seconds: int = _STORAGE_RESERVATION_TTL,
) -> None:
    """Atomically renew an in-flight upload's capacity reservation."""
    await _run_reservation_script(
        _STORAGE_RENEW_SCRIPT, size_bytes, reservation_id, redis, db, ttl_seconds
    )


async def release_storage_reservation(reservation_id: str, redis: Any) -> None:
    """Release a capacity reservation; repeated calls are harmless."""
    if not settings.max_storage_gb:
        return
    release = redis.register_script(_STORAGE_RELEASE_SCRIPT)
    await release(keys=_STORAGE_RESERVATION_KEYS, args=[reservation_id], client=redis)
