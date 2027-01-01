"""Password hashing under a concurrency bound, classic login and password reset."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import ConflictError, UnauthorizedError
from app.core.database.redis import RedisClient
from app.models.user import User, UserRole
from app.services.auth.challenges import generate_magic_token, store_password_reset_token


@dataclass(frozen=True)
class PasswordResetDelivery:
    email: str
    reset_link: str


_BCRYPT_TRUNCATE_BYTES = 72


class _PasswordContext(CryptContext):
    """CryptContext keeping the wrapped scheme's cost in sync with bcrypt's.

    Operators and the test suite tune ``bcrypt__rounds``; without this cascade
    ``bcrypt_sha256`` would silently keep its own default cost.
    """

    def update(self, **kwds: Any) -> None:
        if "bcrypt__rounds" in kwds and "bcrypt_sha256__rounds" not in kwds:
            kwds["bcrypt_sha256__rounds"] = kwds["bcrypt__rounds"]
        super().update(**kwds)


pwd_context = _PasswordContext(
    schemes=["bcrypt_sha256", "bcrypt"],
    deprecated=["bcrypt"],
)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)  # type: ignore[no-any-return]


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)  # type: ignore[no-any-return]


# A real bcrypt hash keeps unknown-account and passwordless-account work on the
# same cost path as a normal failed password. It deliberately never corresponds
# to a credential accepted by the application.
_DUMMY_PASSWORD_HASH = "$2b$12$rER4UeHeDk7MCgpHhPapJOyVNzWjdgsPvwRpsDD7kC0DPJgHxOTni"
_PASSWORD_VERIFY_SEMAPHORE = asyncio.Semaphore(settings.classic_auth_max_concurrent_hashes)


async def _verify_password_bounded(plain_password: str, hashed_password: str) -> bool:
    async with _PASSWORD_VERIFY_SEMAPHORE:
        return await asyncio.to_thread(verify_password, plain_password, hashed_password)


async def _hash_password_bounded(password: str) -> str:
    async with _PASSWORD_VERIFY_SEMAPHORE:
        return await asyncio.to_thread(get_password_hash, password)


async def authenticate_user(db: AsyncSession, email: str, password: str) -> User | None:
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    password_hash = (
        user.password_hash if user is not None and user.password_hash else _DUMMY_PASSWORD_HASH
    )
    is_valid = await _verify_password_bounded(password, password_hash)
    if user is None or not user.password_hash or not is_valid:
        return None
    if password_hash.startswith("$2") and len(password.encode("utf-8")) > _BCRYPT_TRUNCATE_BYTES:
        raise UnauthorizedError(
            "This account's password uses a legacy hash that truncated passwords "
            "longer than 72 bytes. Please reset your password to sign in.",
            code="PASSWORD_RESET_REQUIRED",
        )
    if pwd_context.needs_update(password_hash):
        user.password_hash = await _hash_password_bounded(password)
        await db.flush()
    return user


async def create_password(db: AsyncSession, user_id: object, password: str) -> User:
    password_hash = await _hash_password_bounded(password)
    user = await db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise UnauthorizedError("User not found")
    if user.password_hash is not None:
        raise ConflictError("This account already has a password")
    user.password_hash = password_hash
    await db.flush()
    return user


async def get_password_reset_account(db: AsyncSession, email: str) -> User | None:
    return await db.scalar(select(User).where(User.email == email))


async def prepare_password_reset(
    db: AsyncSession,
    redis: RedisClient,
    email: str,
) -> PasswordResetDelivery | None:
    """Issue a reset capability for an eligible account without disclosing eligibility."""
    user = await get_password_reset_account(db, email)
    if user is None or user.role == UserRole.GUEST:
        return None

    token = generate_magic_token()
    await store_password_reset_token(
        redis,
        user.email,
        token,
        auth_generation=user.auth_generation,
    )
    reset_link = f"{settings.frontend_url.rstrip('/')}/login/reset-password#token={token}"
    return PasswordResetDelivery(email=user.email, reset_link=reset_link)


async def reset_password(
    db: AsyncSession,
    email: str,
    issuance_generation: int,
    password: str,
) -> User | None:
    password_hash = await _hash_password_bounded(password)
    user = await db.scalar(select(User).where(User.email == email).with_for_update())
    if user is None or user.auth_generation != issuance_generation:
        return None
    user.password_hash = password_hash
    user.auth_generation += 1
    await db.flush()
    return user
