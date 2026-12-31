"""The detailed health report: order, failure isolation, latency and global status."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.health import build_health_report

_CHECKS = "app.services.health.checks"


@pytest.fixture
def services():
    redis = AsyncMock()
    redis.get.return_value = "alive"
    redis.zcard.return_value = 0
    index = AsyncMock()
    index.health.return_value = True
    s3 = AsyncMock()
    with (
        patch(f"{_CHECKS}.storage.get_s3_client") as get_s3_client,
        patch(f"{_CHECKS}.storage.get_storage_usage", AsyncMock(return_value=42)),
        patch(f"{_CHECKS}.storage.get_bucket_bytes", AsyncMock(return_value=50)),
        patch(f"{_CHECKS}.search.get_search_index", return_value=index),
        patch(f"{_CHECKS}.email.settings") as smtp,
        patch(f"{_CHECKS}.scanner.settings") as scan,
    ):
        get_s3_client.return_value.__aenter__.return_value = s3
        smtp.smtp_host = smtp.smtp_ip = None
        scan.malware_scan_enabled = True
        scan.malwarebazaar_api_key = "key"
        yield SimpleNamespace(redis=redis, index=index, s3=s3)


async def test_report_lists_services_in_order(db_session: AsyncSession, services) -> None:
    report = await build_health_report(
        db_session, services.redis, SimpleNamespace(initialized=True)
    )

    assert list(report.services) == [
        "database",
        "redis",
        "storage",
        "email",
        "search",
        "workers",
        "scanner",
    ]
    assert report.services["storage"].metadata["usage_bytes"] == 42
    assert report.services["storage"].metadata["bucket_bytes"] == 50
    assert report.services["email"].status == "degraded"
    assert report.services["email"].latency_ms is None
    assert report.status == "degraded"


async def test_one_failure_does_not_hide_the_other_services(
    db_session: AsyncSession, services
) -> None:
    services.s3.head_bucket.side_effect = RuntimeError("bucket unreachable")

    report = await build_health_report(db_session, services.redis, None)

    assert report.services["storage"].status == "unhealthy"
    assert report.services["storage"].message == "bucket unreachable"
    assert report.services["storage"].latency_ms is None
    assert report.services["search"].status == "healthy"
    assert report.services["scanner"].message == "Scanner not initialized"
    assert report.status == "unhealthy"
