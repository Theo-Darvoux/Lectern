"""Merge a contribution that waits for its files to be processed."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.common.exceptions import ConflictError
from app.core.database.post_commit import (
    PostCommitKey,
    dispatch_post_commit_actions,
    finalize_transaction_callbacks,
    persist_post_commit_jobs,
    rollback_transaction_callbacks,
)
from app.core.events.sse import broadcast_to_topic
from app.core.security.async_utils import settle_awaitable
from app.models.pull_request import PRFileClaim, PRStatus, PullRequest
from app.models.upload import Upload
from app.services.notification import notify_user
from app.services.pr import apply_pr, get_pr_all_file_keys
from app.services.pr.create import _AUTO_MERGE_SETTLED_STATUSES
from app.services.pr.operations import _pr_directory_topics
from app.services.pr.resources import _cleanup_pr_resources, _lock_and_validate_pr_cas_files
from app.workers.upload.context import WorkerContext
from app.workers.upload.lifecycle_lock import upload_lifecycle_guard

logger = logging.getLogger(__name__)


async def trigger_pending_auto_merges(ctx: WorkerContext, cas_s3_key: str) -> None:
    """Auto-merge only when every claimed CAS key is authoritatively eligible.

    Upload lifecycle locks are acquired in stable upload-id order before database
    row locks. This serializes approval with cancellation of every upload referenced by
    the contribution.
    """
    session_factory = ctx.db_sessionmaker
    if session_factory is None:
        return

    try:
        candidate = await _find_candidate(session_factory, cas_s3_key)
        if candidate is None:
            return
        candidate_pr_id, upload_ids = candidate

        async with contextlib.AsyncExitStack() as lifecycle_locks:
            for upload_id in upload_ids:
                await lifecycle_locks.enter_async_context(
                    upload_lifecycle_guard(ctx.redis, upload_id)
                )

            async with session_factory() as db:
                db.info[PostCommitKey.MANAGED_TRANSACTION] = True
                pr = await _lock_mergeable_pr(db, candidate_pr_id, cas_s3_key)
                if pr is None:
                    return
                sse_broadcasts = await _merge_pr(ctx, db, pr)

                for topic, event in sse_broadcasts:
                    broadcast_to_topic(topic, event)

                await dispatch_post_commit_actions(db)

                if pr.author_id:
                    await _notify_author(session_factory, pr)

                logger.info("Auto-merged PR %s after all uploads settled.", pr.id)

    except Exception:
        logger.exception("Failed to trigger auto-merge for cas_s3_key=%s", cas_s3_key)
        raise


async def _find_candidate(
    session_factory: async_sessionmaker[AsyncSession], cas_s3_key: str
) -> tuple[uuid.UUID, list[str]] | None:
    """Return the waiting PR that claims the key, and the uploads to lock, in lock order.

    Nothing is locked yet: the PR is read again once the locks are held.
    """
    async with session_factory() as discovery_db:
        candidate_pr = await discovery_db.scalar(
            select(PullRequest)
            .join(PRFileClaim, PRFileClaim.pr_id == PullRequest.id)
            .where(
                PRFileClaim.file_key == cas_s3_key,
                PullRequest.auto_merge_pending.is_(True),
                PullRequest.status == PRStatus.OPEN,
            )
        )
        if candidate_pr is None:
            return None
        candidate_pr_id = candidate_pr.id
        candidate_author_id = candidate_pr.author_id
        candidate_keys = {
            key for key in get_pr_all_file_keys(candidate_pr) if key.startswith("cas/")
        }
        upload_ids = sorted(
            set(
                await discovery_db.scalars(
                    select(Upload.upload_id).where(
                        Upload.final_key.in_(candidate_keys),
                        Upload.user_id == candidate_author_id,
                    )
                )
            )
        )
    return candidate_pr_id, upload_ids


async def _lock_mergeable_pr(
    db: AsyncSession, pr_id: uuid.UUID, cas_s3_key: str
) -> PullRequest | None:
    """Lock the PR and its files. ``None`` when it cannot be merged (any more)."""
    pr = await db.scalar(
        select(PullRequest)
        .where(
            PullRequest.id == pr_id,
            PullRequest.auto_merge_pending.is_(True),
            PullRequest.status == PRStatus.OPEN,
        )
        .with_for_update()
    )
    if pr is None:
        return None

    expected_keys = {key for key in get_pr_all_file_keys(pr) if key.startswith("cas/")}
    if not expected_keys or cas_s3_key not in expected_keys:
        return None
    try:
        await _lock_and_validate_pr_cas_files(db, pr, settled_statuses=_AUTO_MERGE_SETTLED_STATUSES)
    except ConflictError:
        return None
    return pr


async def _merge_pr(
    ctx: WorkerContext, db: AsyncSession, pr: PullRequest
) -> list[tuple[str, dict[str, Any]]]:
    """Approve, apply and commit the locked PR. Return the events to broadcast."""
    pr.status = PRStatus.APPROVED
    pr.reviewed_by = pr.author_id
    pr.auto_merge_pending = False

    jobs: list[Any] = []
    db.info[PostCommitKey.JOBS] = jobs
    db.info.setdefault(PostCommitKey.JOB_KEYS, set())

    commit_attempted = False
    try:
        await apply_pr(db, pr)
        await _cleanup_pr_resources(db, pr, redis=ctx.redis)

        sse_broadcasts = db.info.pop(PostCommitKey.SSE, [])
        event = {"type": "pr_closed", "id": str(pr.id)}
        for topic in _pr_directory_topics(list(pr.payload)):
            sse_broadcasts.append((topic, event))
        if pr.author_id:
            sse_broadcasts.append((f"pr_updates:{pr.author_id}", event))

        await persist_post_commit_jobs(db)
        commit_attempted = True
        await db.commit()
    except BaseException:
        await _undo_failed_merge(db, commit_attempted)
        raise
    else:
        await finalize_transaction_callbacks(db)
    finally:
        db.info.pop(PostCommitKey.MANAGED_TRANSACTION, None)
    return sse_broadcasts


async def _undo_failed_merge(db: AsyncSession, commit_attempted: bool) -> None:
    """Roll back and compensate. Raise the error that replaces the merge error, if any."""
    _result, rollback_error, rollback_cancellation = await settle_awaitable(db.rollback())
    compensation_error: BaseException | None = None
    if commit_attempted:
        # COMMIT acknowledgement is ambiguous after a connection
        # failure or cancellation. The transaction may be durable,
        # so destructive compensation could remove referenced data.
        db.info.pop(PostCommitKey.TRANSACTION_ROLLBACK_CALLBACKS, None)
        db.info.pop(PostCommitKey.TRANSACTION_COMMIT_CALLBACKS, None)
        logger.error("Auto-merge COMMIT failed with unknown outcome; preserving external mutations")
    else:
        try:
            await rollback_transaction_callbacks(db)
        except BaseException as exc:
            compensation_error = exc
    if compensation_error is not None and not isinstance(
        compensation_error, asyncio.CancelledError
    ):
        raise RuntimeError(
            "Auto-merge transaction failed and external-resource compensation was incomplete"
        ) from compensation_error
    if rollback_error is not None:
        raise RuntimeError("Auto-merge database rollback failed") from rollback_error
    if rollback_cancellation is not None:
        raise rollback_cancellation
    if compensation_error is not None:
        raise compensation_error


async def _notify_author(
    session_factory: async_sessionmaker[AsyncSession], pr: PullRequest
) -> None:
    assert pr.author_id is not None
    async with session_factory() as notify_db:
        await notify_user(
            notify_db,
            pr.author_id,
            "pr_approved",
            f'Your contribution "{pr.title}" was published',
            link=f"/pull-requests/{pr.id}",
        )
        await persist_post_commit_jobs(notify_db)
        await notify_db.commit()
        await dispatch_post_commit_actions(notify_db)
