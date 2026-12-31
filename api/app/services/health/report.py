"""Run every health check, time it and compute the global status and metrics."""

import time
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database.redis import RedisClient
from app.core.security.contracts.malware_scanner import MalwareScannerContract
from app.models.dead_letter import DeadLetterJob
from app.models.material import Material
from app.models.user import User
from app.schemas.common import DetailedHealthResponse, ServiceStatus
from app.services.health.checks import (
    DatabaseCheck,
    EmailCheck,
    RedisCheck,
    ScannerCheck,
    SearchCheck,
    StorageCheck,
    WorkersCheck,
)
from app.services.health.contracts.health_check import HealthCheck


async def _run(check: HealthCheck) -> ServiceStatus:
    start = time.perf_counter()
    try:
        return await check.check(lambda: (time.perf_counter() - start) * 1000)
    except Exception as e:
        return ServiceStatus(status="unhealthy", message=str(e))


async def build_health_report(
    db: AsyncSession, redis: RedisClient, scanner: MalwareScannerContract | None
) -> DetailedHealthResponse:
    # Run one after the other: several checks share the database session.
    checks: list[HealthCheck] = [
        DatabaseCheck(db),
        RedisCheck(redis),
        StorageCheck(db, redis),
        EmailCheck(),
        SearchCheck(),
        WorkersCheck(redis),
        ScannerCheck(db, scanner),
    ]
    services = {check.name: await _run(check) for check in checks}

    user_count = await db.scalar(select(func.count()).select_from(User))
    material_count = await db.scalar(select(func.count()).select_from(Material))
    pending_dlq = await db.scalar(
        select(func.count()).select_from(DeadLetterJob).where(DeadLetterJob.resolved_at.is_(None))
    )

    overall_status = (
        "healthy" if all(s.status == "healthy" for s in services.values()) else "degraded"
    )
    if any(s.status == "unhealthy" for s in services.values()):
        overall_status = "unhealthy"

    return DetailedHealthResponse(
        status=overall_status,
        timestamp=datetime.now(UTC).isoformat(),
        services=services,
        metrics={
            "total_users": user_count,
            "total_materials": material_count,
            "pending_jobs": pending_dlq,
            "max_upload_size_mb": settings.max_file_size_mb,
            "google_auth_enabled": settings.google_oauth_enabled,
        },
    )
