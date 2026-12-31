"""Carries the metrics counted in the worker processes to the API's ``/metrics``.

Uploads are processed in the workers, which serve no HTTP. Each worker stores its metrics
in Redis, and the API returns them all with a ``worker`` label. A stopped worker disappears
after ``_TTL_SECONDS``.
"""

import asyncio
import logging
import socket
from collections.abc import Iterable

from prometheus_client import CollectorRegistry, Metric, generate_latest
from prometheus_client.parser import text_string_to_metric_families
from prometheus_client.registry import Collector

from app.core.database.redis import RedisClient
from app.core.observability.metrics import REGISTRY

logger = logging.getLogger(__name__)

_KEY_PREFIX = "metrics:worker:"
_PUBLISH_INTERVAL_SECONDS = 15.0
_TTL_SECONDS = 60


async def publish_metrics(redis: RedisClient, worker: str) -> None:
    await redis.set(f"{_KEY_PREFIX}{worker}", generate_latest(REGISTRY).decode(), ex=_TTL_SECONDS)


async def _publish_forever(redis: RedisClient) -> None:
    while True:
        try:
            # In a container, the host name is the container ID: unique per replica.
            await publish_metrics(redis, socket.gethostname())
        except Exception as exc:
            logger.warning("Cannot publish worker metrics: %s", exc)
        await asyncio.sleep(_PUBLISH_INTERVAL_SECONDS)


def start_metrics_publisher(redis: RedisClient) -> asyncio.Task[None]:
    return asyncio.create_task(_publish_forever(redis))


class _Families(Collector):
    def __init__(self, families: Iterable[Metric]) -> None:
        self._families = families

    def collect(self) -> Iterable[Metric]:
        return self._families


async def render_metrics(redis: RedisClient) -> bytes:
    """Return the metrics of this process and of every running worker."""
    families = {family.name: family for family in REGISTRY.collect()}
    async for key in redis.scan_iter(match=f"{_KEY_PREFIX}*", count=1000):
        published = await redis.get(key)
        if published is None:
            continue
        worker = key.removeprefix(_KEY_PREFIX)
        for family in text_string_to_metric_families(published):
            merged = families.setdefault(
                family.name, Metric(family.name, family.documentation, family.type)
            )
            for sample in family.samples:
                merged.add_sample(sample.name, {**sample.labels, "worker": worker}, sample.value)

    registry = CollectorRegistry()
    registry.register(_Families(families.values()))
    return generate_latest(registry)
