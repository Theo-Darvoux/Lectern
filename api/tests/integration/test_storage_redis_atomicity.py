"""Capacity reservation scripts against a real Redis."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import Redis

from app.config import settings
from app.core.common.exceptions import BadRequestError
from app.core.storage import capacity

pytestmark = pytest.mark.integration

_REDIS_URL = os.environ.get("AUTH_ATOMICITY_REDIS_URL")


@pytest.fixture
async def redis() -> Redis:  # type: ignore[type-arg]
    if not _REDIS_URL:
        pytest.skip("AUTH_ATOMICITY_REDIS_URL is required for this integration test")
    client = Redis.from_url(
        _REDIS_URL, decode_responses=True, socket_connect_timeout=5, socket_timeout=15
    )
    try:
        await client.flushdb()
        yield client
        await client.flushdb()
    finally:
        await client.aclose()


@pytest.fixture(autouse=True)
def limit_of_100_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "max_storage_gb", 100 / 1024**3)
    monkeypatch.setattr(capacity, "get_storage_usage", AsyncMock(return_value=60))


async def test_concurrent_reservations_never_exceed_the_limit(
    redis: Redis,  # type: ignore[type-arg]
) -> None:
    results = await asyncio.gather(
        *(capacity.reserve_storage_limit(10, f"u{i}", redis, AsyncMock()) for i in range(20)),
        return_exceptions=True,
    )

    assert results.count(None) == 4
    assert all(isinstance(result, BadRequestError) for result in results if result is not None)
    assert await redis.get(capacity._STORAGE_RESERVATION_TOTAL) == "40"


async def test_release_is_idempotent_and_frees_capacity(
    redis: Redis,  # type: ignore[type-arg]
) -> None:
    await capacity.reserve_storage_limit(40, "first", redis, AsyncMock())
    with pytest.raises(BadRequestError):
        await capacity.reserve_storage_limit(1, "second", redis, AsyncMock())

    await capacity.release_storage_reservation("first", redis)
    await capacity.release_storage_reservation("first", redis)

    assert await redis.get(capacity._STORAGE_RESERVATION_TOTAL) == "0"
    await capacity.reserve_storage_limit(40, "second", redis, AsyncMock())


async def test_expired_reservations_stop_counting(
    redis: Redis,  # type: ignore[type-arg]
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await capacity.reserve_storage_limit(40, "abandoned", redis, AsyncMock(), ttl_seconds=10)

    later = capacity.time.time() + 11
    monkeypatch.setattr(capacity.time, "time", lambda: later)
    await capacity.reserve_storage_limit(40, "next", redis, AsyncMock())

    assert await redis.hgetall(capacity._STORAGE_RESERVATION_SIZES) == {"next": "40"}
