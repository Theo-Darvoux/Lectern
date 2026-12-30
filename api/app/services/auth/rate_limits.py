"""Fixed-window attempt budgets in Redis, shared by every API replica."""

from __future__ import annotations

import hashlib

from app.config import settings
from app.core.database.redis import RedisClient

RATE_LIMIT_TTL_SECONDS = 900
RATE_LIMIT_MAX = 3
VERIFY_RATE_LIMIT_MAX = 5
VERIFY_RATE_LIMIT_TTL_SECONDS = 600
GUEST_SESSION_MINT_MAX = 5
GUEST_SESSION_MINT_TTL_SECONDS = 15 * 60
CLASSIC_LOGIN_SOURCE_MAX = 20
CLASSIC_LOGIN_ACCOUNT_MAX = 8
CLASSIC_LOGIN_TTL_SECONDS = 15 * 60
PASSWORD_RESET_SOURCE_MAX = 10
PASSWORD_RESET_ACCOUNT_MAX = 3
PASSWORD_RESET_TTL_SECONDS = 15 * 60


async def _consume_rate_limit(
    redis: RedisClient,
    key: str,
    *,
    maximum: int,
    ttl_seconds: int,
) -> bool:
    """Atomically consume one fixed-window attempt across all API replicas."""
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, ttl_seconds, nx=True)
        results = await pipe.execute()
    return int(results[0]) <= maximum


def normalized_account_rate_key(email: str) -> str:
    normalized = email.strip().lower().encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()


async def consume_guest_session_mint_budget(
    redis: RedisClient,
    source: str,
) -> bool:
    """Consume one distributed guest-session mint attempt for a trusted source."""
    if settings.is_dev:
        return True
    return await _consume_rate_limit(
        redis,
        f"auth:guest_mint:source:{source}",
        maximum=GUEST_SESSION_MINT_MAX,
        ttl_seconds=GUEST_SESSION_MINT_TTL_SECONDS,
    )


async def consume_classic_login_budget(
    redis: RedisClient,
    source: str,
    email: str,
) -> bool:
    """Atomically consume source and account budgets across every API replica."""
    if settings.is_dev:
        return True

    source_key = f"auth:classic:source:{source}"
    account_key = f"auth:classic:account:{normalized_account_rate_key(email)}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(source_key)
        pipe.expire(source_key, CLASSIC_LOGIN_TTL_SECONDS, nx=True)
        pipe.incr(account_key)
        pipe.expire(account_key, CLASSIC_LOGIN_TTL_SECONDS, nx=True)
        results = await pipe.execute()

    return (
        int(results[0]) <= CLASSIC_LOGIN_SOURCE_MAX and int(results[2]) <= CLASSIC_LOGIN_ACCOUNT_MAX
    )


async def consume_password_reset_budget(
    redis: RedisClient,
    source: str,
    email: str,
) -> bool:
    if settings.is_dev:
        return True
    source_key = f"auth:password_reset:source:{source}"
    account_key = f"auth:password_reset:account:{normalized_account_rate_key(email)}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(source_key)
        pipe.expire(source_key, PASSWORD_RESET_TTL_SECONDS, nx=True)
        pipe.incr(account_key)
        pipe.expire(account_key, PASSWORD_RESET_TTL_SECONDS, nx=True)
        results = await pipe.execute()
    return (
        int(results[0]) <= PASSWORD_RESET_SOURCE_MAX
        and int(results[2]) <= PASSWORD_RESET_ACCOUNT_MAX
    )


async def check_rate_limit(redis: RedisClient, email: str) -> bool:
    if settings.is_dev:
        return True
    return await _consume_rate_limit(
        redis,
        f"auth:rate:{email}",
        maximum=RATE_LIMIT_MAX,
        ttl_seconds=RATE_LIMIT_TTL_SECONDS,
    )


async def check_verify_rate_limit(redis: RedisClient, email: str) -> bool:
    if settings.is_dev:
        return True

    return await _consume_rate_limit(
        redis,
        f"auth:verify_rate:{email}",
        maximum=VERIFY_RATE_LIMIT_MAX,
        ttl_seconds=VERIFY_RATE_LIMIT_TTL_SECONDS,
    )


async def increment_verify_rate_limit(redis: RedisClient, email: str) -> None:
    """Compatibility no-op: the attempt is consumed before verification."""
    return None


async def reset_verify_rate_limit(redis: RedisClient, email: str) -> None:
    await redis.delete(f"auth:verify_rate:{email}")
