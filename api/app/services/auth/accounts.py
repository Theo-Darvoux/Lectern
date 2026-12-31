"""Lookup and creation of user accounts at sign-in."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import GUEST_EMAIL, User, UserRole


async def get_or_create_user(
    db: AsyncSession, email: str, auto_approve: bool = False
) -> tuple[User, bool]:
    """Return (user, is_new).

    ``auto_approve`` must be the result of a prior ``validate_email_for_auth``
    call.  Callers are responsible for domain validation — this function only
    maps the pre-validated flag to a role (STUDENT vs. PENDING) for new users.
    Existing users are returned unchanged.
    """
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()

    if user is not None:
        user.last_login_at = datetime.now(UTC)
        return user, False

    role = UserRole.STUDENT if auto_approve else UserRole.PENDING
    user = User(email=email, role=role)
    db.add(user)
    await db.flush()
    return user, True


async def get_guest_user(db: AsyncSession) -> User | None:
    """Return the shared guest account, never a person's account that has the guest role."""
    return await db.scalar(
        select(User).where(User.email == GUEST_EMAIL, User.role == UserRole.GUEST)
    )
