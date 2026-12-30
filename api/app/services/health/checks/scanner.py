"""Malware scanner readiness and scan backlog."""

from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.security.contracts.malware_scanner import MalwareScannerContract
from app.models.material import MaterialVersion
from app.schemas.common import ServiceStatus
from app.services.health.contracts.health_check import HealthCheck


class ScannerCheck(HealthCheck):
    name = "scanner"

    def __init__(self, db: AsyncSession, scanner: MalwareScannerContract | None) -> None:
        self._db = db
        self._scanner = scanner

    async def check(self, elapsed_ms: Callable[[], float]) -> ServiceStatus:
        latency = elapsed_ms()

        is_ready = self._scanner is not None and self._scanner.initialized
        pending_scans = await self._db.scalar(
            select(func.count())
            .select_from(MaterialVersion)
            .where(MaterialVersion.virus_scan_result == "pending")
        )

        scan_enabled = settings.malware_scan_enabled
        if not scan_enabled:
            scanner_message = "Malware scanning disabled by MALWARE_SCAN_ENABLED=false"
        elif not is_ready:
            scanner_message = "Scanner not initialized"
        else:
            scanner_message = None

        return ServiceStatus(
            status="healthy" if is_ready and scan_enabled else "degraded",
            latency_ms=latency,
            message=scanner_message,
            metadata={
                "yara_enabled": is_ready and scan_enabled,
                "malwarebazaar_enabled": scan_enabled and bool(settings.malwarebazaar_api_key),
                "pending_scans": pending_scans,
            },
        )
