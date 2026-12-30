"""The setup lock, the one-time first-administrator bootstrap and offline recovery."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import ServiceUnavailableError, UnauthorizedError
from app.models.installation import InstallationState
from app.models.user import User, UserRole
from app.services.auth.passwords import get_password_hash

# Arbitrary fixed key for the transaction-level advisory lock that serializes
# every mutation that can create or remove the administrative authority boundary
# (spells "WIKI" — value is irrelevant, just stable).
_SETUP_LOCK_KEY = 0x57494B49


async def acquire_setup_lock(db: AsyncSession) -> None:
    """Serialize bootstrap and final-admin mutations in PostgreSQL.

    The same transaction-level advisory lock protects both the one-time bootstrap
    transition and every operation that could remove an administrator. This makes
    two concurrent demotions/deletions observe each other's committed result.
    No-op on non-Postgres backends used by hermetic tests.
    """
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _SETUP_LOCK_KEY})


def bootstrap_token_required() -> bool:
    return settings.environment == "production" or settings.bootstrap_token is not None


def verify_bootstrap_token(provided: str | None) -> None:
    """Require an out-of-band operator capability for HTTP bootstrap."""
    configured = settings.bootstrap_token
    if configured is None:
        if settings.environment == "production":
            raise ServiceUnavailableError(
                "Production bootstrap is disabled until BOOTSTRAP_TOKEN is configured.",
                code="BOOTSTRAP_TOKEN_NOT_CONFIGURED",
            )
        return

    expected = configured.get_secret_value()
    if provided is None or not secrets.compare_digest(provided, expected):
        raise UnauthorizedError(
            "Invalid bootstrap token",
            code="INVALID_BOOTSTRAP_TOKEN",
        )


async def installation_bootstrapped(db: AsyncSession) -> bool:
    """True once the one-way installation marker has been committed."""
    marker = await db.scalar(select(InstallationState.id).where(InstallationState.id == 1))
    return marker is not None


async def mark_installation_bootstrapped(db: AsyncSession) -> None:
    """Consume HTTP bootstrap permanently inside the caller's transaction."""
    if await installation_bootstrapped(db):
        return
    db.add(InstallationState(id=1))
    await db.flush()


async def create_first_admin(
    db: AsyncSession, email: str, password: str, display_name: str | None
) -> User:
    """Create the bootstrap admin account. Caller must hold the setup lock."""
    user = User(
        email=email,
        display_name=display_name,
        role=UserRole.BUREAU,
        password_hash=get_password_hash(password),
        onboarded=True,
        gdpr_consent=True,
        gdpr_consent_at=datetime.now(UTC),
        auto_approve=True,
        last_login_at=datetime.now(UTC),
    )
    db.add(user)
    await db.flush()
    return user


async def recover_admin_account(db: AsyncSession, email: str, password: str) -> tuple[User, bool]:
    """Restore administrative authority while invalidating all older credentials.

    This service is intended for the offline CLI. Existing users keep their identity
    and data, but their credential generation is incremented before authority is
    restored so stolen pre-recovery access/refresh/browser tokens fail immediately
    once services restart. HTTP bootstrap remains permanently consumed.
    """
    await acquire_setup_lock(db)
    user = await db.scalar(
        select(User)
        .where(User.email == email)
        .with_for_update()
        .execution_options(include_deleted=True, populate_existing=True)
    )
    now = datetime.now(UTC)
    created = user is None
    if user is None:
        user = User(
            email=email,
            role=UserRole.BUREAU,
            password_hash=get_password_hash(password),
            onboarded=True,
            gdpr_consent=True,
            gdpr_consent_at=now,
            auto_approve=True,
        )
        db.add(user)
    else:
        user.auth_generation += 1
        user.deleted_at = None
        user.role = UserRole.BUREAU
        user.password_hash = get_password_hash(password)
        user.onboarded = True
        user.gdpr_consent = True
        user.gdpr_consent_at = user.gdpr_consent_at or now
        user.auto_approve = True

    await mark_installation_bootstrapped(db)
    await db.flush()
    return user, created
