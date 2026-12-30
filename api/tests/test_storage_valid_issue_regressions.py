from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.workers.upload.exceptions import UploadError
from app.workers.upload.pipeline import UploadPipeline
from tests.worker_sessions import idle_sessionmaker

_MIB = 1024 * 1024


def test_pipeline_remaining_budget_is_not_a_fixed_finalize_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline = object.__new__(UploadPipeline)
    pipeline._elapsed = lambda: 125.0  # type: ignore[method-assign]
    monkeypatch.setattr(settings, "upload_pipeline_max_seconds", 600)

    assert pipeline._remaining_pipeline_seconds("finalizing") == 475.0

    pipeline._elapsed = lambda: 600.1  # type: ignore[method-assign]
    with pytest.raises(UploadError, match="Pipeline deadline exceeded"):
        pipeline._remaining_pipeline_seconds("finalizing")


def _minimal_finalize_pipeline(timeout_seconds: float) -> UploadPipeline:
    pipeline = object.__new__(UploadPipeline)
    pipeline._check_deadline = lambda _stage: None  # type: ignore[method-assign]
    pipeline._remaining_pipeline_seconds = (  # type: ignore[method-assign]
        lambda _stage: timeout_seconds
    )
    pipeline._elapsed = lambda: float(settings.upload_pipeline_max_seconds)  # type: ignore[method-assign]
    pipeline.emit_status = AsyncMock()  # type: ignore[method-assign]
    pipeline._check_cancellation = AsyncMock()  # type: ignore[method-assign]
    pipeline.ctx = SimpleNamespace(db_sessionmaker=idle_sessionmaker())
    pipeline.pf = SimpleNamespace(sha256=AsyncMock(return_value="a" * 64))  # type: ignore[assignment]
    pipeline.user_id = "user"
    pipeline.upload_id = "upload"
    pipeline.original_filename = "file.bin"
    pipeline.original_sha256 = "a" * 64
    pipeline.cas_key = "cas:key"
    pipeline.initial_size = 1
    pipeline.mime_type = "application/octet-stream"
    pipeline.redis = object()
    pipeline.tracer = object()
    return pipeline


@pytest.mark.asyncio
async def test_finalize_stage_is_cancelled_by_remaining_pipeline_budget() -> None:
    pipeline = _minimal_finalize_pipeline(0.01)

    async def slow_finalize(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(1)

    with (
        patch("app.workers.upload.pipeline.run_bazaar_check", AsyncMock()),
        patch("app.workers.upload.pipeline.run_finalize_storage", side_effect=slow_finalize),
        pytest.raises(UploadError, match="Pipeline deadline exceeded at stage 'finalizing'"),
    ):
        await pipeline._fast_finalize_and_enqueue_post_scan()


@pytest.mark.asyncio
async def test_backend_timeout_is_not_mislabeled_as_pipeline_deadline() -> None:
    pipeline = _minimal_finalize_pipeline(10.0)

    with (
        patch("app.workers.upload.pipeline.run_bazaar_check", AsyncMock()),
        patch(
            "app.workers.upload.pipeline.run_finalize_storage",
            side_effect=TimeoutError("backend timeout"),
        ),
        pytest.raises(TimeoutError, match="backend timeout"),
    ):
        await pipeline._fast_finalize_and_enqueue_post_scan()
