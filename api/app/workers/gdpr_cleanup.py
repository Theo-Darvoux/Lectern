import logging
import typing
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.models.user import User
from app.services.account_data import hard_delete_user

logger = logging.getLogger(__name__)

GDPR_RETENTION_DAYS = 30


async def _purge_user(user_id: uuid.UUID) -> None:
    from app.core.database.database import async_session_factory
    from app.core.database.post_commit import (
        PostCommitKey,
        dispatch_post_commit_actions,
        persist_post_commit_jobs,
    )

    async with async_session_factory() as db:
        db.info[PostCommitKey.JOBS] = []
        user = await db.scalar(
            select(User)
            .where(User.id == user_id, User.deleted_at.is_not(None))
            .execution_options(include_deleted=True)
        )
        if user is None:
            return
        await hard_delete_user(db, user)
        await persist_post_commit_jobs(db)
        await db.commit()
        await dispatch_post_commit_actions(db)


async def gdpr_cleanup(ctx: dict[str, typing.Any]) -> None:
    """Purge each expired account on its own; a failure is reported once all were tried."""
    from app.core.database.database import async_session_factory

    logger.info("Running GDPR cleanup cron job")
    cutoff = datetime.now(UTC) - timedelta(days=GDPR_RETENTION_DAYS)
    async with async_session_factory() as db:
        user_ids = (
            await db.scalars(
                select(User.id)
                .where(User.deleted_at.is_not(None), User.deleted_at <= cutoff)
                .execution_options(include_deleted=True)
            )
        ).all()

    failed = 0
    for user_id in user_ids:
        try:
            await _purge_user(user_id)
        except Exception:
            logger.exception("GDPR cleanup failed for user %s", user_id)
            failed += 1

    logger.info("GDPR cleanup complete: %d users purged", len(user_ids) - failed)
    if failed:
        raise RuntimeError(f"GDPR cleanup failed for {failed} of {len(user_ids)} users")
