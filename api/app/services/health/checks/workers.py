"""Heartbeats and backlog of the ARQ worker queues."""

from collections.abc import Callable

from app.core.database.redis import RedisClient
from app.schemas.common import ServiceStatus
from app.services.health.contracts.health_check import HealthCheck

_QUEUES = ["arq:queue", "upload-fast", "upload-slow"]


class WorkersCheck(HealthCheck):
    name = "workers"

    def __init__(self, redis: RedisClient) -> None:
        self._redis = redis

    async def check(self, elapsed_ms: Callable[[], float]) -> ServiceStatus:
        heartbeats = {}
        queue_counts = {}
        for q in _QUEUES:
            hc = await self._redis.get(f"{q}:health-check")
            heartbeats[q] = hc is not None
            # ARQ queues are sorted sets scored by scheduled time
            count = await self._redis.zcard(q)
            queue_counts[q] = count

        active_queues = [q for q, alive in heartbeats.items() if alive]
        latency = elapsed_ms()

        return ServiceStatus(
            status="healthy"
            if len(active_queues) == len(_QUEUES)
            else "unhealthy"
            if not active_queues
            else "degraded",
            latency_ms=latency,
            message=None if active_queues else "No active heartbeats detected from worker pool",
            metadata={
                "active_queues": active_queues,
                "missing_queues": [q for q, alive in heartbeats.items() if not alive],
                "queue_counts": queue_counts,
            },
        )
