"""Guards every change that can remove or exercise administrative authority."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError, ConflictError, ForbiddenError
from app.models.user import ADMIN_ROLES, GUEST_EMAIL, User, UserRole
from app.services.auth.bootstrap import acquire_setup_lock


async def lock_admin_authority_change(
    db: AsyncSession,
    actor_id: object,
    target_id: object,
    *,
    expected_auth_generation: int,
) -> tuple[User, User | None]:
    """Serialize an admin user-management mutation and revalidate its actor.

    FastAPI role dependencies authorize before route execution. A request can then
    wait for the authority advisory lock while another administrator revokes the
    actor. Therefore the dependency's ORM object is admission evidence only: after
    acquiring the shared lock we freshly row-lock the actor, require that they are
    still a live administrator, and require the credential generation observed at
    admission to remain current. Only then is the target loaded under the same lock.

    The transaction-level advisory lock is held through request commit, so another
    authority mutation cannot demote/delete the actor between this revalidation and
    the caller's mutation.
    """
    await acquire_setup_lock(db)

    actor = await db.scalar(
        select(User)
        .where(User.id == actor_id, User.deleted_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        actor is None
        or actor.role not in ADMIN_ROLES
        or actor.auth_generation != expected_auth_generation
    ):
        raise ForbiddenError(
            "Administrative authority was revoked; reauthenticate before retrying.",
            code="ADMIN_AUTHORITY_REVOKED",
        )

    if actor.id == target_id:
        return actor, actor

    target = await db.scalar(
        select(User)
        .where(User.id == target_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return actor, target


async def ensure_admin_removal_safe(db: AsyncSession, user_id: object) -> None:
    """Lock and authoritatively validate deletion/demotion of a user.

    The authority lock is acquired unconditionally and held through the caller's
    transaction. The target role/deletion state is fetched from PostgreSQL only
    *after* that lock, with a row lock and without trusting an ORM instance loaded
    earlier in the request. Promotions use the same authority lock, so a target
    cannot become an administrator between this check and the caller's mutation.
    Soft-deleted administrators are not live authority and therefore do not block
    retention/GDPR purges.
    """
    await acquire_setup_lock(db)
    current = (
        await db.execute(
            select(User.role, User.deleted_at)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(include_deleted=True)
        )
    ).one_or_none()
    if current is None:
        return

    current_role, deleted_at = current
    if current_role not in ADMIN_ROLES or deleted_at is not None:
        return

    remaining = await db.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.role.in_(ADMIN_ROLES),
            User.deleted_at.is_(None),
            User.id != user_id,
        )
    )
    if not remaining:
        raise ConflictError(
            "Cannot remove the final administrator. Use the offline admin recovery "
            "command if recovery is required.",
            code="LAST_ADMIN_REQUIRED",
        )


async def change_user_role(db: AsyncSession, target: User, new_role: UserRole) -> None:
    """Give ``target`` another role and end its sessions.

    The caller holds the authority lock. The guest role and the shared guest account
    go together: guest sessions sign anonymous visitors in to that account.
    """
    if new_role == UserRole.GUEST or target.email == GUEST_EMAIL:
        raise BadRequestError("The guest role is reserved for the shared guest account")
    if target.is_admin and new_role not in ADMIN_ROLES:
        await ensure_admin_removal_safe(db, target.id)
    if target.role != new_role:
        target.role = new_role
        target.auth_generation += 1
    await db.flush()
