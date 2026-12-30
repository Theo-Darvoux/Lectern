"""Redis ping."""

from collections.abc import Callable

from app.core.database.redis import RedisClient
from app.schemas.common import ServiceStatus
from app.services.health.contracts.health_check import HealthCheck


class RedisCheck(HealthCheck):
    name = "redis"

    def __init__(self, redis: RedisClient) -> None:
        self._redis = redis

    async def check(self, elapsed_ms: Callable[[], float]) -> ServiceStatus:
        await self._redis.ping()
        return ServiceStatus(status="healthy", latency_ms=elapsed_ms())
