"""Tests for Prometheus metrics."""

import pytest

from app.core.observability.metrics import (
    mime_category,
)

# ── mime_category helper ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "mime,expected",
    [
        ("image/png", "image"),
        ("image/svg+xml", "image"),
        ("video/mp4", "video"),
        ("video/webm", "video"),
        ("audio/mpeg", "audio"),
        ("audio/flac", "audio"),
        ("text/plain", "text"),
        ("text/csv", "text"),
        ("application/pdf", "document"),
        ("application/epub+zip", "document"),
        ("image/vnd.djvu", "document"),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "office"),
        ("application/octet-stream", "other"),
        ("application/zip", "other"),
    ],
)
def test_mime_category(mime: str, expected: str) -> None:
    assert mime_category(mime) == expected


# ── /metrics endpoint ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_metrics_endpoint_returns_prometheus_text(client) -> None:
    response = await client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    assert "lectern_upload_pipeline_total" in response.text


@pytest.mark.asyncio
async def test_metrics_endpoint_token_required(client) -> None:
    """When METRICS_TOKEN is configured, unauthenticated requests get 403."""
    from app.config import settings

    original = settings.metrics_token
    try:
        settings.metrics_token = "secret-scrape-token"
        resp = await client.get("/metrics")
        assert resp.status_code == 403
    finally:
        settings.metrics_token = original


@pytest.mark.asyncio
async def test_metrics_endpoint_token_accepted_via_header(client) -> None:
    from app.config import settings

    original = settings.metrics_token
    try:
        settings.metrics_token = "secret-scrape-token"
        resp = await client.get(
            "/metrics",
            headers={"Authorization": "Bearer secret-scrape-token"},
        )
        assert resp.status_code == 200
    finally:
        settings.metrics_token = original


@pytest.mark.asyncio
async def test_metrics_endpoint_token_rejected_via_query(client) -> None:
    from app.config import settings

    original = settings.metrics_token
    try:
        settings.metrics_token = "secret-scrape-token"
        resp = await client.get("/metrics?token=secret-scrape-token")
        assert resp.status_code == 403
    finally:
        settings.metrics_token = original


# ── metrics counted in the workers ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_metrics_endpoint_returns_every_worker(client, mock_redis) -> None:
    from unittest.mock import patch

    from prometheus_client import CollectorRegistry, Counter, Histogram

    from app.core.observability import worker_metrics

    published: dict[str, str] = {}

    async def store(key: str, value: str, ex: int) -> None:
        published[key] = value

    async def keys(**_kwargs):
        for key in list(published):
            yield key

    mock_redis.set.side_effect = store
    mock_redis.get.side_effect = published.get
    mock_redis.scan_iter.side_effect = keys

    for worker, uploads in (("fast-1", 2), ("slow-1", 5)):
        registry = CollectorRegistry()
        labels = {"status": "clean", "mime_category": "image"}
        Counter("lectern_upload_pipeline", "Uploads", list(labels), registry=registry).labels(
            **labels
        ).inc(uploads)
        Histogram("lectern_upload_file_size_bytes", "Size", registry=registry).observe(uploads)
        with patch.object(worker_metrics, "REGISTRY", registry):
            await worker_metrics.publish_metrics(mock_redis, worker)

    body = (await client.get("/metrics")).text

    for worker, uploads in (("fast-1", 2), ("slow-1", 5)):
        assert (
            f'lectern_upload_pipeline_total{{mime_category="image",status="clean",worker="{worker}"}}'
            f" {uploads}.0" in body
        )
        assert f'lectern_upload_file_size_bytes_sum{{worker="{worker}"}} {uploads}.0' in body
    assert body.count("# TYPE lectern_upload_pipeline_total counter") == 1
