"""The lock that serialises the worker with cancellation of an upload."""

from contextlib import AbstractAsyncContextManager

from app.core.database.redis import RedisClient
from app.core.database.redis_locks import redis_lock
from app.services.upload import upload_lifecycle_lock_name


def upload_lifecycle_guard(redis: RedisClient, upload_id: str) -> AbstractAsyncContextManager[None]:
    return redis_lock(
        redis,
        upload_lifecycle_lock_name(upload_id),
        timeout=120.0,
        expire=300.0,
    )
