"""JWT issuance, the token blacklist, session revocation and credential generations."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from app.core.database.redis import RedisClient
from app.core.security.security import create_access_token, create_refresh_token
from app.models.user import User


def issue_tokens(
    user: User,
    jwt_access_expire_days: int | None = None,
    jwt_refresh_expire_days: int | None = None,
    *,
    session_id: str | None = None,
) -> tuple[str, str, str]:
    session_id = session_id or str(uuid4())
    access_token, jti = create_access_token(
        user_id=str(user.id),
        role=user.role.value,
        email=user.email,
        expire_days=jwt_access_expire_days,
        session_id=session_id,
        auth_generation=user.auth_generation,
    )
    refresh_token = create_refresh_token(
        user_id=str(user.id),
        expire_days=jwt_refresh_expire_days,
        session_id=session_id,
        auth_generation=user.auth_generation,
    )
    return access_token, refresh_token, jti


async def blacklist_token(redis: RedisClient, jti: str, ttl_seconds: int) -> None:
    if ttl_seconds > 0:
        await redis.setex(f"auth:blacklist:{jti}", ttl_seconds, "1")


async def consume_token_once(redis: RedisClient, jti: str, ttl_seconds: int) -> bool:
    """Atomically consume a JTI.

    The consumed marker deliberately shares the blacklist namespace so every
    normal token-validation path immediately observes the token as revoked.
    """
    if ttl_seconds <= 0:
        return False
    result = await redis.set(
        f"auth:blacklist:{jti}",
        "1",
        ex=ttl_seconds,
        nx=True,
    )
    return bool(result)


async def is_token_blacklisted(redis: RedisClient, jti: str) -> bool:
    result = await redis.get(f"auth:blacklist:{jti}")
    return result is not None


async def revoke_session(redis: RedisClient, session_id: str, ttl_seconds: int) -> None:
    if ttl_seconds > 0:
        await redis.setex(f"auth:session_revoked:{session_id}", ttl_seconds, "1")


async def is_session_revoked(redis: RedisClient, session_id: str) -> bool:
    return await redis.get(f"auth:session_revoked:{session_id}") is not None


def token_matches_auth_generation(payload: dict[str, Any], user: User) -> bool:
    """Return whether a JWT belongs to the user's current credential generation.

    Tokens minted before this field existed carry no ``gen`` claim; generation zero
    deliberately accepts those legacy credentials until a security-sensitive recovery
    increments the user generation.
    """
    token_generation = payload.get("gen", 0)
    return (
        isinstance(token_generation, int)
        and not isinstance(token_generation, bool)
        and token_generation == user.auth_generation
    )
