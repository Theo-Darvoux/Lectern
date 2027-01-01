import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from weakref import WeakKeyDictionary

from app.config import settings
from app.core.database import redis as redis_core
from app.core.database.redis_locks import redis_semaphore

STORAGE_OBJECT_EXISTS_CONCURRENCY = 10
_local_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def _local_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _local_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(STORAGE_OBJECT_EXISTS_CONCURRENCY)
        _local_semaphores[loop] = semaphore
    return semaphore


@asynccontextmanager
async def storage_object_exists_guard() -> AsyncIterator[None]:
    """Bound object-existence reads locally and across production API workers."""
    async with _local_semaphore():
        if settings.environment != "production":
            yield
            return
        async with redis_semaphore(
            redis_core.redis_client,
            "storage:object-exists",
            limit=STORAGE_OBJECT_EXISTS_CONCURRENCY,
            timeout=30,
            expire=60,
        ):
            yield
