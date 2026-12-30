"""Upload admission: the per-user pending cap, its quota members and the upload row."""

import logging
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database.database as database_core
from app.core.common.exceptions import BadRequestError
from app.core.common.upload_errors import UploadErrorCode
from app.core.common.upload_keys import UPLOAD_QUOTA_PREFIX
from app.core.database.redis import RedisClient
from app.models.upload import Upload

logger = logging.getLogger(__name__)

MAX_PENDING_UPLOADS = 50


async def create_upload_row(
    upload_id: str,
    user_id: str,
    quarantine_key: str,
    filename: str,
    mime_type: str,
    size_bytes: int,
    db: AsyncSession,
    status: str = "pending",
) -> None:
    """Persist an upload lifecycle row. Mandatory: raises on failure."""
    row = Upload(
        upload_id=upload_id,
        user_id=UUID(user_id),
        quarantine_key=quarantine_key,
        filename=filename,
        mime_type=mime_type,
        size_bytes=size_bytes,
        status=status,
    )
    db.add(row)
    await db.flush()


async def check_pending_cap(
    user_id: str,
    redis: RedisClient,
    db: AsyncSession,
    *,
    privileged: bool = False,
    reserve_key: str | None = None,
) -> None:
    """Raise if the user has hit the pending-upload ceiling.

    Privileged users (moderators, bureau, vieux) are exempt from the count cap
    and only subject to the global storage limit. The quota key is still written
    so cleanup workers can track and expire their uploads normally.

    Optionally reserves ``reserve_key`` atomically to prevent TOCTOU races.
    Fail-closed: if Redis is unreachable, we reject the upload.
    """
    quota_key = f"{UPLOAD_QUOTA_PREFIX}{user_id}"
    try:
        cutoff = time.time() - (25 * 3600)
        await redis.zremrangebyscore(quota_key, "-inf", cutoff)

        if reserve_key:
            await redis.zadd(quota_key, {reserve_key: time.time()})

        if privileged:
            return

        cap = MAX_PENDING_UPLOADS
        if reserve_key:
            count = await redis.zcard(quota_key)
            if count > cap:
                await redis.zrem(quota_key, reserve_key)
                raise BadRequestError(
                    f"Too many pending uploads ({cap} max). "
                    "Submit a pull request or wait for existing uploads to expire.",
                    code=UploadErrorCode.QUOTA_EXCEEDED,
                )
        else:
            count = await redis.zcard(quota_key)
            if count >= cap:
                raise BadRequestError(
                    f"Too many pending uploads ({cap} max). "
                    "Submit a pull request or wait for existing uploads to expire.",
                    code=UploadErrorCode.QUOTA_EXCEEDED,
                )
    except BadRequestError:
        raise
    except Exception as exc:
        if privileged:
            return
        logger.warning(
            "Redis quota check failed for %s -- falling back to DB count: %s",
            user_id,
            exc,
        )
        # Fallback: count pending rows in DB (degraded mode — no atomic reservation).
        # Use a fresh session to avoid PendingRollbackError if the request session
        # is in an error state from a previous operation.
        try:
            db_cutoff = datetime.now(UTC) - timedelta(hours=25)
            async with database_core.async_session_factory() as fallback_db:
                db_count = (
                    await fallback_db.scalar(
                        select(func.count())
                        .select_from(Upload)
                        .where(
                            Upload.user_id == UUID(user_id),
                            Upload.status.in_(("pending", "clean")),
                            Upload.updated_at >= db_cutoff,
                        )
                    )
                    or 0
                )

            if db_count >= MAX_PENDING_UPLOADS:
                raise BadRequestError(
                    f"Too many pending uploads ({MAX_PENDING_UPLOADS} max). "
                    "Submit a pull request or wait for existing uploads to expire.",
                    code=UploadErrorCode.QUOTA_EXCEEDED,
                )
        except BadRequestError:
            raise
        except Exception as db_exc:
            logger.error(
                "DB quota fallback also failed for %s -- rejecting upload: %s",
                user_id,
                db_exc,
            )
            raise BadRequestError(
                "Service temporarily unavailable (quota check failed). Please try again later."
            )
