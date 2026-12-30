from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from arq.connections import ArqRedis, RedisSettings
from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import BusyLoadingError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.config import settings

logger = logging.getLogger(__name__)

type RedisClient = Redis[str]


# Custom Concurrency Exceptions (inherit from TimeoutError for backward compatibility)
class RedisConcurrencyError(TimeoutError):
    """Base exception for Redis concurrency operations."""


class RedisLockTimeoutError(RedisConcurrencyError):
    """Raised when acquiring a distributed lock times out."""


class RedisSemaphoreTimeoutError(RedisConcurrencyError):
    """Raised when acquiring a distributed semaphore times out."""


class RedisSemaphoreUnavailableError(RedisConcurrencyError):
    """Raised when Redis cannot answer a semaphore operation promptly."""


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


_LUA_DIR = Path(__file__).parent / "lua"
_SEMAPHORE_LUA_SCRIPT = (_LUA_DIR / "semaphore.lua").read_text(encoding="utf-8")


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

# Pre-registered Lua scripts (EVALSHA execution)
_semaphore_script = redis_client.register_script(_SEMAPHORE_LUA_SCRIPT)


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


def _is_internal_lease_cancellation(exc: asyncio.CancelledError, token: object) -> bool:
    """Return whether *exc* was generated by our lease-renewal task."""
    return bool(exc.args) and exc.args[0] is token


def _consume_current_cancellation() -> None:
    """Consume one delivered cancellation while cleanup is deferred."""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        task.uncancel()


def _consume_pending_external_cancellations(
    *, token_was_consumed: bool, external: asyncio.CancelledError | None
) -> asyncio.CancelledError | None:
    """Drain queued cancellation requests and remember external cancellation.

    Renewal issues exactly one tagged cancellation. Any remaining cancellation
    count after consuming that request came from the caller and must be restored
    after ownership cleanup finishes.
    """
    task = asyncio.current_task()
    if task is None:
        return external
    if token_was_consumed:
        while task.cancelling():
            task.uncancel()
            external = external or asyncio.CancelledError()
    return external


async def _await_lease_cleanup[ResultT](
    awaitable: Awaitable[ResultT],
    *,
    internal_cancel_token: object,
) -> tuple[ResultT | None, BaseException | None, asyncio.CancelledError | None]:
    """Finish lease cleanup despite cancellation and report all outcomes."""
    task = asyncio.ensure_future(awaitable)
    external_cancellation: asyncio.CancelledError | None = None

    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            current = asyncio.current_task()
            if task.done() and task.cancelled() and (current is None or current.cancelling() == 0):
                # The cleanup child was intentionally cancelled; the owner was not.
                break
            if not _is_internal_lease_cancellation(exc, internal_cancel_token):
                external_cancellation = external_cancellation or exc
            _consume_current_cancellation()
        except BaseException:
            # The child task's result is inspected below so cleanup failures can
            # never escape before body/cancellation precedence is decided.
            break

    try:
        result = task.result()
    except BaseException as exc:
        return None, exc, external_cancellation
    return result, None, external_cancellation


@asynccontextmanager
async def _held_lease(
    label: str,
    expire: float,
    *,
    renew: Callable[[], Awaitable[bool]],
    release: Callable[[], Awaitable[None]],
    release_failure: Callable[[BaseException], BaseException],
) -> AsyncGenerator[None, None]:
    """Renew an acquired lease around the body, then release it despite cancellation.

    ``renew`` returns False (or raises a non-transient error) when ownership is lost,
    which cancels the owner at once. Connection errors and timeouts are retried until
    shortly before the lease expires. ``release_failure`` turns a release error into
    the exception to raise.
    """
    loop = asyncio.get_running_loop()
    acquired_at = loop.time()
    renewal_error: BaseException | None = None
    owner_task = asyncio.current_task()
    internal_cancel_token = object()

    async def _renew() -> None:
        nonlocal renewal_error
        interval = max(expire / 3, 0.01)
        retry_delay = max(min(expire / 10, 0.5), 0.001)
        expires_at = acquired_at + expire
        delay = interval
        try:
            while True:
                await asyncio.sleep(delay)
                started = loop.time()
                try:
                    async with asyncio.timeout(min(1.0, max(expires_at - started, 0.1))):
                        owned = await renew()
                except (RedisConnectionError, RedisTimeoutError, TimeoutError) as exc:
                    if loop.time() + retry_delay >= expires_at - expire / 10:
                        raise
                    logger.warning("Renewal of %s failed, retrying: %s", label, exc)
                    delay = retry_delay
                    continue
                if not owned:
                    raise RedisConcurrencyError(f"Lost {label}")
                expires_at = started + expire
                delay = interval
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            renewal_error = exc
            if owner_task is not None:
                owner_task.cancel(internal_cancel_token)

    renewal_task = asyncio.create_task(_renew())
    body_error: BaseException | None = None
    external_cancellation: asyncio.CancelledError | None = None
    internal_cancel_consumed = False
    release_error: BaseException | None = None

    try:
        try:
            yield
        except asyncio.CancelledError as exc:
            if _is_internal_lease_cancellation(exc, internal_cancel_token):
                internal_cancel_consumed = True
            else:
                external_cancellation = exc
            _consume_current_cancellation()
        except BaseException as exc:
            body_error = exc
    finally:
        external_cancellation = _consume_pending_external_cancellations(
            token_was_consumed=internal_cancel_consumed,
            external=external_cancellation,
        )

        renewal_task.cancel()
        _, renewal_cleanup_error, cleanup_cancel = await _await_lease_cleanup(
            renewal_task, internal_cancel_token=internal_cancel_token
        )
        if renewal_cleanup_error is not None and not isinstance(
            renewal_cleanup_error, asyncio.CancelledError
        ):
            logger.warning("Renewal task cleanup failed for %s: %s", label, renewal_cleanup_error)
        external_cancellation = external_cancellation or cleanup_cancel

        _, error, release_cancel = await _await_lease_cleanup(
            release(), internal_cancel_token=internal_cancel_token
        )
        external_cancellation = external_cancellation or release_cancel
        if error is not None:
            release_error = release_failure(error)

    if body_error is not None:
        raise body_error
    if external_cancellation is not None:
        raise external_cancellation
    if renewal_error is not None:
        raise RedisConcurrencyError(f"Lost {label}") from renewal_error
    if release_error is not None:
        raise release_error


@asynccontextmanager
async def redis_lock(
    redis: RedisClient,
    lock_name: str,
    timeout: float = 10.0,
    retry_interval: float = 0.1,
    expire: float = 30,
) -> AsyncGenerator[None, None]:
    """Distributed lock with renewal and cancellation-safe ownership cleanup."""
    if timeout <= 0 or retry_interval <= 0 or expire <= 0:
        raise ValueError("Lock timeout, retry interval, and expiry must be positive")

    lock = redis.lock(f"lock:{lock_name}", timeout=expire, sleep=retry_interval)
    acquired = await lock.acquire(blocking_timeout=timeout)
    if not acquired:
        raise RedisLockTimeoutError(f"Could not acquire lock {lock_name} within {timeout}s")

    async def _renew() -> bool:
        return bool(await lock.extend(expire, replace_ttl=True))

    async def _release() -> None:
        async with asyncio.timeout(1.0):
            await lock.release()

    def _release_failure(error: BaseException) -> BaseException:
        logger.warning(
            "Lock '%s' release encountered error or was already expired before cleanup: %s",
            lock_name,
            error,
        )
        failure = RedisConcurrencyError(f"Lost lock ownership for {lock_name}")
        failure.__cause__ = error
        return failure

    async with _held_lease(
        f"lock lease for {lock_name}",
        expire,
        renew=_renew,
        release=_release,
        release_failure=_release_failure,
    ):
        yield


@asynccontextmanager
async def redis_semaphore(
    redis: RedisClient,
    sem_name: str,
    limit: int,
    timeout: float = 60.0,
    retry_interval: float = 0.2,
    expire: float = 300,
) -> AsyncGenerator[None, None]:
    """Distributed semaphore with strict lease-loss and cleanup semantics."""
    if limit < 1:
        raise ValueError("Semaphore limit must be at least 1")
    if timeout <= 0 or retry_interval <= 0 or expire <= 0:
        raise ValueError("Semaphore timeout, retry interval, and expiry must be positive")

    sem_key = f"sem:{sem_name}"
    holder_id = f"{settings.environment}:{uuid.uuid4()}"
    expire_ms = max(1, int(expire * 1000))
    semaphore_script = (
        _semaphore_script if redis is redis_client else redis.register_script(_SEMAPHORE_LUA_SCRIPT)
    )

    async def _run_script(op: str = "acquire") -> int:
        try:
            async with asyncio.timeout(1.0):
                result = await semaphore_script(
                    keys=[sem_key],
                    args=[limit, holder_id, op, 0, expire_ms],
                    client=redis,
                )
        except (RedisConnectionError, RedisTimeoutError, BusyLoadingError, TimeoutError) as exc:
            raise RedisSemaphoreUnavailableError(
                f"Redis unavailable while running semaphore operation for {sem_name}"
            ) from exc
        return int(result)

    try:
        async with asyncio.timeout(timeout):
            while True:
                if await _run_script("acquire") == 1:
                    break
                retry_factor = 0.75 + 0.5 * ((hash(holder_id) % 100) / 100.0)
                await asyncio.sleep(retry_interval * retry_factor)
    except RedisConcurrencyError:
        raise
    except TimeoutError:
        raise RedisSemaphoreTimeoutError(
            f"Could not acquire semaphore {sem_name} within {timeout}s"
        ) from None

    async def _renew() -> bool:
        return await _run_script("renew") == 1

    async def _release() -> None:
        async with asyncio.timeout(1.0):
            removed = int(await redis.zrem(sem_key, holder_id))
        if removed != 1:
            raise RedisConcurrencyError(f"Lost semaphore lease for {sem_name} before release")

    def _release_failure(error: BaseException) -> BaseException:
        if isinstance(error, RedisConcurrencyError):
            return error
        logger.warning(
            "Failed to remove semaphore holder '%s' from '%s' during cleanup: %s",
            holder_id,
            sem_key,
            error,
        )
        return RedisSemaphoreUnavailableError(
            f"Redis unavailable while releasing semaphore {sem_name}"
        )

    async with _held_lease(
        f"semaphore lease for {sem_name}",
        expire,
        renew=_renew,
        release=_release,
        release_failure=_release_failure,
    ):
        yield
