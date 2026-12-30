"""What a service health check must provide."""

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import ClassVar

from app.schemas.common import ServiceStatus


class HealthCheck(ABC):
    name: ClassVar[str]

    @abstractmethod
    async def check(self, elapsed_ms: Callable[[], float]) -> ServiceStatus:
        """Probe the service. Any exception is reported as `unhealthy`.

        `elapsed_ms` reads the time since the check started: each check decides when
        its latency stops, and whether to report one.
        """
