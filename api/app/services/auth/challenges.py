"""One-time login codes, magic links and password-reset tokens, consumed atomically in Redis."""

from __future__ import annotations

import hashlib
import secrets

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database.redis import RedisClient
from app.models.user import User
from app.services.auth.rate_limits import (
    PASSWORD_RESET_TTL_SECONDS,
    normalized_account_rate_key,
)

CODE_TTL_SECONDS = 900

# Redis scripts are deliberately small and self-identifying. Challenge issuance
# and compare/delete decisions happen server-side so concurrent requests cannot
# pass a read-before-write race. Marker comments are mirrored by FakeRedis.
_STORE_LOGIN_CHALLENGE_LUA = r"""
-- auth_store_login_challenge_v3
local previous_magic = redis.call("GET", KEYS[2])
if previous_magic then
    redis.call("DEL", "auth:magic:" .. previous_magic)
end
redis.call("SET", KEYS[1], ARGV[1], "EX", ARGV[5])
redis.call("SET", KEYS[3], ARGV[2], "EX", ARGV[5])
redis.call("SET", KEYS[2], ARGV[3], "EX", ARGV[5])
redis.call("SET", KEYS[4], ARGV[4], "EX", ARGV[5])
return 1
"""

_VERIFY_CODE_LUA = r"""
-- auth_verify_code_v2
local stored = redis.call("GET", KEYS[1])
if not stored or stored ~= ARGV[1] then
    return {0}
end
local generation = redis.call("GET", KEYS[3]) or "0"
local magic_token = redis.call("GET", KEYS[2])
redis.call("DEL", KEYS[1])
redis.call("DEL", KEYS[3])
if magic_token then
    redis.call("DEL", "auth:magic:" .. magic_token)
    redis.call("DEL", KEYS[2])
end
return {1, generation}
"""

_VERIFY_MAGIC_LUA = r"""
-- auth_verify_magic_v3
local email = redis.call("GET", KEYS[1])
if not email or email ~= ARGV[1] then
    return {0}
end

local current_ref = redis.call("GET", KEYS[2])
if not current_ref or current_ref ~= ARGV[2] then
    redis.call("DEL", KEYS[1])
    return {0}
end

local generation = redis.call("GET", KEYS[4]) or "0"
redis.call("DEL", KEYS[1])
redis.call("DEL", KEYS[2])
redis.call("DEL", KEYS[3])
redis.call("DEL", KEYS[4])
return {1, generation}
"""

_STORE_PASSWORD_RESET_LUA = r"""
-- auth_store_password_reset_v1
local previous_digest = redis.call("GET", KEYS[3])
if previous_digest then
    redis.call("DEL", "auth:password_reset:" .. previous_digest)
    redis.call("DEL", "auth:password_reset_gen:" .. previous_digest)
end
redis.call("SET", KEYS[1], ARGV[1], "EX", ARGV[4])
redis.call("SET", KEYS[2], ARGV[2], "EX", ARGV[4])
redis.call("SET", KEYS[3], ARGV[3], "EX", ARGV[4])
return 1
"""

_CONSUME_PASSWORD_RESET_LUA = r"""
-- auth_consume_password_reset_v1
local email = redis.call("GET", KEYS[1])
local generation = redis.call("GET", KEYS[2])
local current_digest = redis.call("GET", KEYS[3])
if not email or not generation or not current_digest or current_digest ~= ARGV[1] then
    redis.call("DEL", KEYS[1])
    redis.call("DEL", KEYS[2])
    return {0}
end
redis.call("DEL", KEYS[1])
redis.call("DEL", KEYS[2])
redis.call("DEL", KEYS[3])
return {1, email, generation}
"""


def generate_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(8))


def generate_magic_token() -> str:
    return secrets.token_urlsafe(48)


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def store_password_reset_token(
    redis: RedisClient,
    email: str,
    token: str,
    *,
    auth_generation: int,
) -> None:
    digest = _token_digest(token)
    account_key = normalized_account_rate_key(email)
    script = redis.register_script(_STORE_PASSWORD_RESET_LUA)
    result = await script(
        keys=[
            f"auth:password_reset:{digest}",
            f"auth:password_reset_gen:{digest}",
            f"auth:password_reset_ref:{account_key}",
        ],
        args=[email, auth_generation, digest, PASSWORD_RESET_TTL_SECONDS],
        client=redis,
    )
    if int(result) != 1:
        raise RuntimeError("Redis failed to store password reset token atomically")


async def consume_password_reset_token(
    redis: RedisClient,
    token: str,
) -> tuple[str, int] | None:
    digest = _token_digest(token)
    token_key = f"auth:password_reset:{digest}"
    email = await redis.get(token_key)
    if not email:
        return None
    if isinstance(email, bytes):
        email = email.decode()

    script = redis.register_script(_CONSUME_PASSWORD_RESET_LUA)
    result = await script(
        keys=[
            token_key,
            f"auth:password_reset_gen:{digest}",
            f"auth:password_reset_ref:{normalized_account_rate_key(email)}",
        ],
        args=[digest],
        client=redis,
    )
    if not isinstance(result, (list, tuple)) or len(result) < 3 or int(result[0]) != 1:
        return None
    raw_email, raw_generation = result[1], result[2]
    if isinstance(raw_email, bytes):
        raw_email = raw_email.decode()
    if isinstance(raw_generation, bytes):
        raw_generation = raw_generation.decode()
    try:
        generation = int(raw_generation)
    except (TypeError, ValueError):
        return None
    return (str(raw_email), generation) if generation >= 0 else None


async def login_challenge_auth_generation(db: AsyncSession, email: str) -> int:
    """Return the credential generation a newly issued login challenge must bind to.

    A missing user is generation 0. Legacy challenges created before generation
    binding also decode as generation 0, preserving upgrade compatibility while
    making them fail closed after any recovery increments the account generation.
    """
    generation = await db.scalar(select(User.auth_generation).where(User.email == email))
    return int(generation or 0)


async def store_login_challenge(
    redis: RedisClient,
    email: str,
    code: str,
    magic_token: str,
    *,
    auth_generation: int,
) -> None:
    """Atomically supersede and generation-bind the login challenge for *email*."""
    script = redis.register_script(_STORE_LOGIN_CHALLENGE_LUA)
    result = await script(
        keys=[
            f"auth:code:{email}",
            f"auth:magic_ref:{email}",
            f"auth:magic:{magic_token}",
            f"auth:challenge_gen:{email}",
        ],
        args=[code, email, magic_token, auth_generation, CODE_TTL_SECONDS],
        client=redis,
    )
    if int(result) != 1:
        raise RuntimeError("Redis failed to store login challenge atomically")


def _challenge_generation_from_script(result: object) -> int | None:
    if not isinstance(result, (list, tuple)) or not result:
        return None
    if int(result[0]) != 1 or len(result) < 2:
        return None
    raw_generation = result[1]
    if isinstance(raw_generation, bytes):
        raw_generation = raw_generation.decode()
    try:
        generation = int(raw_generation)
    except (TypeError, ValueError):
        return None
    return generation if generation >= 0 else None


async def consume_verification_code(
    redis: RedisClient,
    email: str,
    code: str,
    *,
    dev_auth_generation: int = 0,
) -> int | None:
    """Consume a code once and return the generation captured at issuance."""
    if settings.is_dev and settings.dev_login_code_enabled and code in {"00000000", "AAAAAAAA"}:
        return dev_auth_generation

    code_key = f"auth:code:{email}"
    script = redis.register_script(_VERIFY_CODE_LUA)
    result = await script(
        keys=[
            code_key,
            f"auth:magic_ref:{email}",
            f"auth:challenge_gen:{email}",
        ],
        args=[code],
        client=redis,
    )
    return _challenge_generation_from_script(result)


async def consume_magic_token(redis: RedisClient, token: str) -> tuple[str, int] | None:
    """Consume a magic token once and return ``(email, issuance_generation)``."""
    token_key = f"auth:magic:{token}"
    email = await redis.get(token_key)
    if not email:
        return None

    if isinstance(email, bytes):
        email = email.decode()

    script = redis.register_script(_VERIFY_MAGIC_LUA)
    result = await script(
        keys=[
            token_key,
            f"auth:magic_ref:{email}",
            f"auth:code:{email}",
            f"auth:challenge_gen:{email}",
        ],
        args=[email, token],
        client=redis,
    )
    generation = _challenge_generation_from_script(result)
    return (email, generation) if generation is not None else None
