"""Counts and recent items behind the staff operational overview."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.content_status import ContentStatus
from app.models.dead_letter import DeadLetterJob
from app.models.flag import Flag, FlagStatus
from app.models.material import Material
from app.models.pull_request import PRStatus, PullRequest
from app.models.user import User, UserRole


async def build_admin_overview(db: AsyncSession, *, is_admin: bool) -> dict[str, object]:
    """Account and job figures stay empty unless `is_admin`."""
    pending_users = 0
    failed_jobs = 0
    recent_pending: list[User] = []

    if is_admin:
        pending_users = (
            await db.scalar(
                select(func.count()).select_from(User).where(User.role == UserRole.PENDING)
            )
            or 0
        )
        failed_jobs = (
            await db.scalar(
                select(func.count())
                .select_from(DeadLetterJob)
                .where(DeadLetterJob.resolved_at.is_(None))
            )
            or 0
        )
        recent_pending = list(
            (
                await db.scalars(
                    select(User)
                    .where(User.role == UserRole.PENDING)
                    .order_by(User.created_at.desc())
                    .limit(5)
                )
            ).all()
        )

    open_prs = (
        await db.scalar(
            select(func.count()).select_from(PullRequest).where(PullRequest.status == PRStatus.OPEN)
        )
        or 0
    )
    unresolved_flags = (
        await db.scalar(
            select(func.count())
            .select_from(Flag)
            .where(Flag.status.in_([FlagStatus.OPEN, FlagStatus.REVIEWING]))
        )
        or 0
    )

    status_rows = await db.execute(
        select(Material.status, func.count())
        .where(Material.deleted_at.is_(None))
        .group_by(Material.status)
    )
    content_counts = {status.value: 0 for status in ContentStatus}
    for status, count in status_rows.all():
        if status in content_counts:
            content_counts[status] = int(count)

    recent_prs = list(
        (
            await db.scalars(
                select(PullRequest)
                .where(PullRequest.status == PRStatus.OPEN)
                .order_by(PullRequest.updated_at.desc())
                .limit(5)
            )
        ).all()
    )
    recent_flags = list(
        (
            await db.scalars(
                select(Flag)
                .where(Flag.status.in_([FlagStatus.OPEN, FlagStatus.REVIEWING]))
                .order_by(Flag.created_at.desc())
                .limit(5)
            )
        ).all()
    )

    return {
        "attention": {
            "pending_users": pending_users,
            "open_pull_requests": open_prs,
            "moderation_flags": unresolved_flags,
            "failed_jobs": failed_jobs,
        },
        "content": {
            "total": sum(content_counts.values()),
            **content_counts,
        },
        "recent": {
            "pending_users": [
                {
                    "id": str(user.id),
                    "email": user.email,
                    "display_name": user.display_name,
                    "created_at": user.created_at.isoformat(),
                }
                for user in recent_pending
            ],
            "open_pull_requests": [
                {
                    "id": str(pr.id),
                    "title": pr.title,
                    "created_at": pr.created_at.isoformat(),
                    "updated_at": pr.updated_at.isoformat(),
                }
                for pr in recent_prs
            ],
            "moderation_flags": [
                {
                    "id": str(flag.id),
                    "reason": flag.reason,
                    "target_type": flag.target_type,
                    "created_at": flag.created_at.isoformat(),
                }
                for flag in recent_flags
            ],
        },
    }
