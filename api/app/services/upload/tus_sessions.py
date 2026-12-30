"""tus session state in Redis: one hash per session, the active set and the lock name."""

from app.core.common.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.common.upload_errors import UploadErrorCode
from app.core.database.redis import RedisClient

TUS_STATE_PREFIX = "tus:state:"
TUS_STATE_TTL = 24 * 3600
TUS_ACTIVE_SESSIONS = "tus:active_sessions"


def tus_state_key(tus_id: str) -> str:
    return f"{TUS_STATE_PREFIX}{tus_id}"


def tus_lock_name(tus_id: str) -> str:
    return f"tus:{tus_id}"


async def create_tus_session(tus_id: str, state: dict[str, str], redis: RedisClient) -> None:
    state_key = tus_state_key(tus_id)
    await redis.hset(state_key, mapping=state)  # type: ignore[arg-type, misc]
    await redis.expire(state_key, TUS_STATE_TTL)
    await redis.sadd(TUS_ACTIVE_SESSIONS, tus_id)  # type: ignore[misc]


async def delete_tus_session(tus_id: str, redis: RedisClient) -> None:
    await redis.delete(tus_state_key(tus_id))
    await redis.srem(TUS_ACTIVE_SESSIONS, tus_id)  # type: ignore[misc]


async def load_tus_session(
    tus_id: str,
    user_id: str,
    redis: RedisClient,
    *,
    allow_cancelled: bool = False,
) -> dict[str, str]:
    """Load TUS state, enforcing ownership and terminal cancellation."""
    state_key = tus_state_key(tus_id)
    state = await redis.hgetall(state_key)  # type: ignore[misc]
    if not state:
        raise NotFoundError(
            "Upload not found or expired.", code=UploadErrorCode.TUS_UPLOAD_NOT_FOUND
        )

    decoded: dict[str, str] = {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in state.items()
    }

    if decoded.get("user_id") != user_id:
        raise ForbiddenError("Upload does not belong to you")
    if decoded.get("cancelled") == "1" and not allow_cancelled:
        raise ConflictError("Upload was cancelled")

    return decoded
