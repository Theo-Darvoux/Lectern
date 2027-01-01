"""bcrypt 72-byte truncation fix: bcrypt_sha256 for new hashes, legacy verification
and real migration on successful login.

Legacy bcrypt hashes keep verifying so existing accounts can reconnect: passwords
fitting in 72 bytes migrate on login, longer ones are refused with
PASSWORD_RESET_REQUIRED (only their 72-byte prefix ever matched) until a reset
re-hashes them with bcrypt_sha256. New and reset passwords are hashed with
bcrypt_sha256 (HMAC-SHA256 pre-hash) so long passwords no longer have
interchangeable suffixes.
"""

import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import UnauthorizedError
from app.models.user import User, UserRole
from app.services.auth.passwords import (
    authenticate_user,
    get_password_hash,
    pwd_context,
    reset_password,
    verify_password,
)


def _legacy_hash(password: str) -> str:
    """A hash in the old format, as production created before the migration."""
    return pwd_context.hash(password, scheme="bcrypt")


def _make_user(db_session: AsyncSession, password_hash: str, email: str) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        display_name="Tester",
        role=UserRole.STUDENT,
        onboarded=True,
        gdpr_consent=True,
        password_hash=password_hash,
    )
    db_session.add(user)
    return user


def test_new_hash_uses_bcrypt_sha256() -> None:
    assert get_password_hash("any-password").startswith("$bcrypt-sha256$")


def test_new_hash_ascii_beyond_72_bytes_has_no_interchangeable_suffix() -> None:
    base = "a" * 72
    hashed = get_password_hash(base + "Y")
    assert verify_password(base + "Y", hashed)
    # Legacy bcrypt truncated at 72 bytes and would accept this variant.
    assert not verify_password(base + "X", hashed)

    long_password = "b" * 100
    hashed_long = get_password_hash(long_password)
    assert verify_password(long_password, hashed_long)
    assert not verify_password("b" * 99 + "c", hashed_long)


def test_new_hash_multibyte_no_truncation() -> None:
    # é*36 is exactly 72 bytes; é*37 overflows the legacy bcrypt boundary.
    exact = "é" * 36
    hashed = get_password_hash(exact)
    assert verify_password(exact, hashed)
    assert not verify_password("é" * 35 + "è", hashed)
    # Under legacy bcrypt, é*37 truncates to é*36 and would verify here.
    assert not verify_password("é" * 37, hashed)

    longer = "é" * 40
    hashed_longer = get_password_hash(longer)
    assert verify_password(longer, hashed_longer)
    assert not verify_password(exact, hashed_longer)


def test_legacy_bcrypt_hash_still_verifies() -> None:
    legacy = _legacy_hash("old-password")
    assert legacy.startswith("$2")
    assert verify_password("old-password", legacy)
    assert not verify_password("wrong-password", legacy)
    assert pwd_context.needs_update(legacy)
    assert not pwd_context.needs_update(get_password_hash("old-password"))


@pytest.mark.asyncio
async def test_successful_login_migrates_legacy_hash(db_session: AsyncSession) -> None:
    user = _make_user(db_session, _legacy_hash("legacy-pass"), "migrate@example.com")
    await db_session.flush()

    authenticated = await authenticate_user(db_session, user.email, "legacy-pass")

    assert authenticated is not None
    assert authenticated.password_hash is not None
    assert authenticated.password_hash.startswith("$bcrypt-sha256$")
    assert verify_password("legacy-pass", authenticated.password_hash)
    assert not verify_password("other-pass", authenticated.password_hash)
    assert not pwd_context.needs_update(authenticated.password_hash)


@pytest.mark.asyncio
async def test_login_with_new_hash_is_not_rehashed(db_session: AsyncSession) -> None:
    original = get_password_hash("current-pass")
    user = _make_user(db_session, original, "current@example.com")
    await db_session.flush()

    authenticated = await authenticate_user(db_session, user.email, "current-pass")

    assert authenticated is not None
    assert authenticated.password_hash == original


@pytest.mark.asyncio
async def test_legacy_long_password_requires_reset(db_session: AsyncSession) -> None:
    """A legacy hash truncated the password at 72 bytes: neither the original
    long password nor a suffix variant may keep authenticating. Login is
    refused with PASSWORD_RESET_REQUIRED and the hash stays untouched until a
    reset re-hashes it with bcrypt_sha256."""
    base = "x" * 72
    password = base + "Y"
    legacy = _legacy_hash(password)
    user = _make_user(db_session, legacy, "longlegacy@example.com")
    await db_session.flush()

    # Original long password: refused, no migration.
    with pytest.raises(UnauthorizedError) as exc_info:
        await authenticate_user(db_session, user.email, password)
    assert exc_info.value.code == "PASSWORD_RESET_REQUIRED"
    assert user.password_hash == legacy

    # Alternative suffix with the same 72-byte prefix: same refusal.
    with pytest.raises(UnauthorizedError) as exc_info:
        await authenticate_user(db_session, user.email, base + "X")
    assert exc_info.value.code == "PASSWORD_RESET_REQUIRED"
    assert user.password_hash == legacy

    # Reset with a long new password: bcrypt_sha256, login works, suffix fails.
    new_password = "n" * 100
    updated = await reset_password(db_session, user.email, user.auth_generation, new_password)
    assert updated is not None
    assert updated.password_hash is not None
    assert updated.password_hash.startswith("$bcrypt-sha256$")

    authenticated = await authenticate_user(db_session, user.email, new_password)
    assert authenticated is not None
    assert await authenticate_user(db_session, user.email, "n" * 99 + "m") is None
    assert not verify_password("n" * 99 + "m", updated.password_hash)


@pytest.mark.asyncio
async def test_password_reset_produces_bcrypt_sha256(db_session: AsyncSession) -> None:
    user = _make_user(db_session, _legacy_hash("old-pass"), "reset@example.com")
    await db_session.flush()

    updated = await reset_password(db_session, user.email, user.auth_generation, "x" * 100)

    assert updated is not None
    assert updated.password_hash is not None
    assert updated.password_hash.startswith("$bcrypt-sha256$")
    assert verify_password("x" * 100, updated.password_hash)
    assert not verify_password("x" * 99 + "y", updated.password_hash)


@pytest.mark.asyncio
async def test_http_login_migrates_legacy_hash_end_to_end(
    client: AsyncClient, db_session: AsyncSession, fake_redis_setup: object
) -> None:
    user = _make_user(db_session, _legacy_hash("e2e-legacy-pass"), "e2e@example.com")
    await db_session.commit()

    with patch.object(settings, "classic_auth_enabled", True):
        response = await client.post(
            "/api/auth/login",
            json={"email": user.email, "password": "e2e-legacy-pass"},
        )

    assert response.status_code == 200, response.text

    result = await db_session.execute(
        select(User).where(User.email == user.email).execution_options(populate_existing=True)
    )
    refreshed = result.scalar_one()
    assert refreshed.password_hash is not None
    assert refreshed.password_hash.startswith("$bcrypt-sha256$")
    assert verify_password("e2e-legacy-pass", refreshed.password_hash)

    # The migrated account still logs in, and a wrong password is refused.
    with patch.object(settings, "classic_auth_enabled", True):
        again = await client.post(
            "/api/auth/login",
            json={"email": user.email, "password": "e2e-legacy-pass"},
        )
        wrong = await client.post(
            "/api/auth/login",
            json={"email": user.email, "password": "e2e-wrong-pass"},
        )
    assert again.status_code == 200
    assert wrong.status_code == 401


@pytest.mark.asyncio
async def test_http_login_legacy_long_password_returns_reset_required(
    client: AsyncClient, db_session: AsyncSession, fake_redis_setup: object
) -> None:
    base = "x" * 72
    legacy = _legacy_hash(base + "Y")
    user = _make_user(db_session, legacy, "e2e-long@example.com")
    await db_session.commit()

    with patch.object(settings, "classic_auth_enabled", True):
        original = await client.post(
            "/api/auth/login",
            json={"email": user.email, "password": base + "Y"},
        )
        suffix = await client.post(
            "/api/auth/login",
            json={"email": user.email, "password": base + "X"},
        )

    assert original.status_code == 401
    assert original.json().get("error_code") == "PASSWORD_RESET_REQUIRED"
    assert suffix.status_code == 401
    assert suffix.json().get("error_code") == "PASSWORD_RESET_REQUIRED"

    # The refused logins left the legacy hash untouched.
    result = await db_session.execute(
        select(User).where(User.email == user.email).execution_options(populate_existing=True)
    )
    assert result.scalar_one().password_hash == legacy
