"""Search engine availability."""

from collections.abc import Callable

from app.core.search import get_search_index
from app.schemas.common import ServiceStatus
from app.services.health.contracts.health_check import HealthCheck


class SearchCheck(HealthCheck):
    name = "search"

    async def check(self, elapsed_ms: Callable[[], float]) -> ServiceStatus:
        available = await get_search_index().health()
        return ServiceStatus(status="healthy" if available else "degraded", latency_ms=elapsed_ms())
