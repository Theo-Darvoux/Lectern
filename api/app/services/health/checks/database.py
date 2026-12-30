"""PostgreSQL round trip."""

from collections.abc import Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.common import ServiceStatus
from app.services.health.contracts.health_check import HealthCheck


class DatabaseCheck(HealthCheck):
    name = "database"

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def check(self, elapsed_ms: Callable[[], float]) -> ServiceStatus:
        await self._db.execute(text("SELECT 1"))
        return ServiceStatus(status="healthy", latency_ms=elapsed_ms())
