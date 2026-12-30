"""The shared Redis client, the ARQ enqueue pool and their retry policy."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any, cast

from arq.connections import ArqRedis, RedisSettings
from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import BusyLoadingError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.config import settings

type RedisClient = Redis[str]


_CONNECT_TIMEOUT_SECONDS = 2
# Pub/sub reads must pass their own timeout, or an idle channel trips this one.
_SOCKET_TIMEOUT_SECONDS = 5
# How long a command keeps retrying. The client budget covers a short Redis restart
# without holding API requests; arq workers have nobody waiting and can be patient.
_CLIENT_RETRY_BUDGET_SECONDS = 4.0
_WORKER_RETRY_BUDGET_SECONDS = 30.0

_REDIS_RETRY_ERRORS: list[type[Exception]] = [
    RedisConnectionError,
    RedisTimeoutError,
    BusyLoadingError,
]


class _DeadlineRetry(Retry):
    """Retry until a time budget is spent, not a number of attempts.

    redis-py retries the connect inside the retry of the command. Attempt counts
    multiply across those two levels; a deadline does not.
    """

    def __init__(self, budget: float) -> None:
        # OSError: a refused connection reaches the connect-level retry unwrapped.
        super().__init__(
            ExponentialBackoff(cap=1.0, base=0.1),
            retries=-1,
            supported_errors=cast(Any, (RedisConnectionError, RedisTimeoutError, OSError)),
        )
        self._budget = budget

    async def call_with_retry[ResultT](
        self, do: Callable[[], Awaitable[ResultT]], fail: Callable[[Any], Any]
    ) -> ResultT:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._budget

        async def _fail(error: Exception) -> None:
            await fail(error)
            if loop.time() >= deadline:
                raise error

        return await super().call_with_retry(do, _fail)


def build_redis_settings() -> RedisSettings:
    """Return arq RedisSettings for the worker processes' own queue connection."""
    base = RedisSettings.from_dsn(settings.redis_url)
    return dataclasses.replace(
        base,
        conn_timeout=_CONNECT_TIMEOUT_SECONDS,
        conn_retries=10,
        conn_retry_delay=2,
        retry_on_timeout=True,
        retry_on_error=list(_REDIS_RETRY_ERRORS),
        retry=_DeadlineRetry(_WORKER_RETRY_BUDGET_SECONDS),
    )


def _connection_pool(**kwargs: Any) -> BlockingConnectionPool:
    # BlockingConnectionPool, left unbounded, for one reason: the plain pool connects
    # while holding its lock, so callers would queue behind each other's retries.
    return BlockingConnectionPool.from_url(
        settings.redis_url,
        max_connections=2**31,
        socket_connect_timeout=_CONNECT_TIMEOUT_SECONDS,
        socket_timeout=_SOCKET_TIMEOUT_SECONDS,
        retry_on_timeout=True,
        retry_on_error=list(_REDIS_RETRY_ERRORS),
        retry=_DeadlineRetry(_CLIENT_RETRY_BUDGET_SECONDS),
        **kwargs,
    )


redis_client: RedisClient = cast(Any, Redis).from_pool(_connection_pool(decode_responses=True))
arq_pool: ArqRedis | None = None


async def get_redis() -> AsyncGenerator[RedisClient, None]:
    yield redis_client


async def close_redis_client() -> None:
    """Close global redis connection pool gracefully."""
    await cast(Any, redis_client).aclose()


async def init_arq_pool() -> None:
    """Create the enqueue pool.

    It connects on first use, so Redis being down at startup needs no restart later.
    """
    global arq_pool
    arq_pool = ArqRedis(pool_or_conn=_connection_pool())


async def close_arq_pool() -> None:
    global arq_pool
    if arq_pool:
        await cast(Any, arq_pool).aclose(close_connection_pool=True)
        arq_pool = None
