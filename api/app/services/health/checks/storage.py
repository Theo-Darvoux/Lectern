"""Object storage bucket access and usage."""

from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database.redis import RedisClient
from app.core.storage.capacity import get_bucket_bytes, get_storage_usage
from app.core.storage.facade import get_s3_client
from app.schemas.common import ServiceStatus
from app.services.health.contracts.health_check import HealthCheck


class StorageCheck(HealthCheck):
    name = "storage"

    def __init__(self, db: AsyncSession, redis: RedisClient) -> None:
        self._db = db
        self._redis = redis

    async def check(self, elapsed_ms: Callable[[], float]) -> ServiceStatus:
        bucket = settings.s3_bucket
        endpoint = settings.s3_endpoint

        async with get_s3_client() as s3:
            await s3.head_bucket(Bucket=bucket)  # type: ignore[attr-defined]
        latency = elapsed_ms()

        usage_bytes = await get_storage_usage(self._db)
        bucket_bytes = await get_bucket_bytes(self._redis)

        return ServiceStatus(
            status="healthy",
            latency_ms=latency,
            metadata={
                "bucket": bucket,
                "usage_bytes": usage_bytes,
                "bucket_bytes": bucket_bytes,
                "max_storage_bytes": settings.max_storage_gb * 1024 * 1024 * 1024,  # type: ignore[operator]
                "endpoint": endpoint,
                "ssl": settings.s3_use_ssl,
            },
        )
