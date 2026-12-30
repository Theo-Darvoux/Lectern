"""Tests for MalwareBazaar admission checks.

Covers:
  - The local scanner remains responsible for YARA
  - The upload pipeline waits for MalwareBazaar before successful promotion
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.workers.upload.context import WorkerContext
from app.workers.upload.stages.bazaar import run_bazaar_check
from tests.worker_sessions import idle_sessionmaker

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_ctx(redis: Any, session_factory: Any = None) -> WorkerContext:
    scanner_mock = MagicMock()
    scanner_mock.check_malwarebazaar = AsyncMock(return_value=None)
    scanner_mock.close = AsyncMock()
    return WorkerContext(
        redis=redis,
        db_sessionmaker=session_factory,
        job_try=1,
        scanner=scanner_mock,
    )


@pytest.fixture(autouse=True)
def _bazaar_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "malwarebazaar_api_key", "test-key")


# ── Scanner path: local YARA gate ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_scan_file_path_runs_local_yara_only(
    tmp_path,
    fake_redis_setup,
    mock_redis: AsyncMock,
) -> None:
    """The local scanner leaves the external hash-reputation policy to the pipeline."""
    from app.core.security.scanner import MalwareScanner

    scanner = MalwareScanner()
    # Patch rules so YARA scan returns None (no matches)
    rules_mock = MagicMock()
    rules_mock.match.return_value = []
    scanner.rules = rules_mock
    scanner.client = AsyncMock()

    test_file = tmp_path / "file.pdf"
    test_file.write_bytes(b"%PDF-1.4 test content")
    scanner._compiled_rules_path = test_file

    with (
        patch("app.core.security.scanner.settings") as mock_settings,
        patch(
            "app.core.security.scanner.scan_yara_isolated",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        mock_settings.bazaar_async_enabled = True
        mock_settings.yara_scan_timeout = 10
        bazaar_spy = AsyncMock(return_value=None)
        scanner.check_malwarebazaar = bazaar_spy

        await scanner.scan_file_path(test_file, "file.pdf")

    bazaar_spy.assert_not_called()


async def _check_bazaar(pipeline: Any) -> None:
    await run_bazaar_check(
        pipeline.ctx,
        upload_id=pipeline.upload_id,
        original_filename=pipeline.original_filename,
        original_sha256=pipeline.original_sha256,
        emit_status=pipeline.emit_status,
        remaining_seconds=pipeline._remaining_pipeline_seconds,
    )


# ── Pipeline: MalwareBazaar blocks CLEAN publication ─────────────────────────


@pytest.mark.asyncio
async def test_pipeline_rejects_bazaar_hit_before_clean_even_when_async_enabled(
    mock_redis: AsyncMock,
) -> None:
    """A legacy async setting must not move malware detection past upload completion."""
    from pathlib import Path

    from app.workers.upload.exceptions import UploadError
    from app.workers.upload.pipeline import UploadPipeline

    arq_pool_mock = AsyncMock()
    arq_pool_mock.enqueue_job = AsyncMock()

    scanner = MagicMock()
    scanner.check_malwarebazaar = AsyncMock(return_value="Win32.Test.Malware")
    ctx = WorkerContext(
        redis=mock_redis,
        db_sessionmaker=idle_sessionmaker(),
        job_try=1,
        scanner=scanner,
    )
    pipeline = UploadPipeline(
        ctx,
        user_id="user-123",
        upload_id="upload-abc",
        quarantine_key="quarantine/user-123/upload-abc/file.pdf",
        original_filename="file.pdf",
        mime_type="application/pdf",
        expected_sha256=None,
    )
    import time

    pipeline.original_sha256 = "deadbeef" * 8  # 64-char sha256
    pipeline.initial_size = 1024
    pipeline.mime_category = "document"
    pipeline.pipeline_start = time.monotonic()
    pipeline.cas_key = "upload:cas:abc"
    pipeline.pf = MagicMock(sha256=AsyncMock(return_value="d" * 64))
    pipeline.tmp_path = Path("/tmp/t")

    final_res_mock = MagicMock()
    final_res_mock.final_key = "cas/abc123"
    final_res_mock.safe_name = "file.pdf"
    final_res_mock.final_size = 900
    final_res_mock.content_sha256 = "content_sha"
    final_res_mock.db_cas_key = "upload:cas:abc"
    finalize = AsyncMock(return_value=final_res_mock)

    with (
        patch("app.workers.upload.stages.bazaar.settings") as mock_settings,
        patch("app.workers.upload.pipeline.run_finalize_storage", finalize),
        patch("app.core.database.redis.arq_pool", arq_pool_mock),
    ):
        mock_settings.bazaar_async_enabled = True
        mock_settings.malwarebazaar_fail_closed = False
        mock_settings.upload_pipeline_max_seconds = 600
        pipeline.cache = MagicMock()
        pipeline.cache.emit_event = AsyncMock()
        pipeline.cache.is_cancelled = AsyncMock(return_value=False)
        pipeline.repo = MagicMock()
        pipeline.repo.publish_clean_upload = AsyncMock()
        pipeline.repo.is_upload_cancelled = AsyncMock(return_value=False)
        pipeline.repo.dispatch_durable_jobs = AsyncMock()
        pipeline.repo.update_upload_status = AsyncMock()
        pipeline.repo.update_processing_status = AsyncMock()

        with pytest.raises(
            UploadError,
            match='File hash matched known malware signature "Win32.Test.Malware"',
        ):
            await pipeline._fast_finalize_and_enqueue_post_scan()

    enqueued_job_names = [call.args[0] for call in arq_pool_mock.enqueue_job.call_args_list]
    assert enqueued_job_names == []
    scanner.check_malwarebazaar.assert_awaited_once_with(
        "deadbeef" * 8,
        "file.pdf",
        fail_closed=True,
    )
    finalize.assert_not_awaited()


@pytest.mark.asyncio
async def test_pipeline_caches_clean_bazaar_verdict_without_background_enqueue(
    mock_redis: AsyncMock,
) -> None:
    """A clean synchronous verdict is cached and never followed by a duplicate job."""
    from pathlib import Path

    from app.workers.upload.pipeline import UploadPipeline

    arq_pool_mock = AsyncMock()
    arq_pool_mock.enqueue_job = AsyncMock()

    scanner = MagicMock()
    scanner.check_malwarebazaar = AsyncMock(return_value=None)
    ctx = WorkerContext(
        redis=mock_redis, db_sessionmaker=idle_sessionmaker(), job_try=1, scanner=scanner
    )
    pipeline = UploadPipeline(
        ctx,
        user_id="user-123",
        upload_id="upload-abc",
        quarantine_key="quarantine/user-123/upload-abc/file.pdf",
        original_filename="file.pdf",
        mime_type="application/pdf",
        expected_sha256=None,
    )
    import time

    pipeline.original_sha256 = "deadbeef" * 8
    pipeline.initial_size = 1024
    pipeline.mime_category = "document"
    pipeline.pipeline_start = time.monotonic()
    pipeline.cas_key = "upload:cas:abc"
    pipeline.pf = MagicMock(sha256=AsyncMock(return_value="d" * 64))
    pipeline.tmp_path = Path("/tmp/t")

    final_res_mock = MagicMock()
    final_res_mock.final_key = "cas/abc123"
    final_res_mock.safe_name = "file.pdf"
    final_res_mock.final_size = 900
    final_res_mock.content_sha256 = "content_sha"
    final_res_mock.db_cas_key = "upload:cas:abc"

    with (
        patch("app.workers.upload.stages.bazaar.settings") as mock_settings,
        patch(
            "app.workers.upload.pipeline.run_finalize_storage",
            AsyncMock(return_value=final_res_mock),
        ),
        patch("app.core.database.redis.arq_pool", arq_pool_mock),
    ):
        mock_settings.bazaar_async_enabled = False
        mock_settings.malwarebazaar_fail_closed = False
        mock_settings.upload_pipeline_max_seconds = 600
        pipeline.cache = MagicMock()
        pipeline.cache.emit_event = AsyncMock()
        pipeline.cache.is_cancelled = AsyncMock(return_value=False)
        pipeline.repo = MagicMock()
        pipeline.repo.publish_clean_upload = AsyncMock()
        pipeline.repo.is_upload_cancelled = AsyncMock(return_value=False)
        pipeline.repo.dispatch_durable_jobs = AsyncMock()
        pipeline.repo.update_upload_status = AsyncMock()
        pipeline.repo.update_processing_status = AsyncMock()

        await pipeline._fast_finalize_and_enqueue_post_scan()

    pipeline.repo.dispatch_durable_jobs.assert_awaited_once()
    arq_pool_mock.enqueue_job.assert_not_awaited()
    scanner.check_malwarebazaar.assert_awaited_once_with(
        "deadbeef" * 8,
        "file.pdf",
        fail_closed=True,
    )
    mock_redis.set.assert_any_await(
        f"bazaar:clean:{'deadbeef' * 8}",
        "1",
        ex=7 * 24 * 3600,
    )


@pytest.mark.asyncio
async def test_fail_closed_bazaar_error_prevents_publication(mock_redis: AsyncMock) -> None:
    """Fail-closed mode checks Bazaar before CAS promotion or CLEAN publication."""
    from pathlib import Path

    from app.workers.upload.pipeline import UploadPipeline

    scanner = MagicMock()
    scanner.check_malwarebazaar = AsyncMock(side_effect=RuntimeError("Bazaar unavailable"))
    ctx = WorkerContext(
        redis=mock_redis, db_sessionmaker=idle_sessionmaker(), job_try=1, scanner=scanner
    )
    pipeline = UploadPipeline(
        ctx,
        user_id="user-123",
        upload_id="upload-abc",
        quarantine_key="quarantine/user-123/upload-abc/file.pdf",
        original_filename="file.pdf",
        mime_type="application/pdf",
        expected_sha256=None,
    )
    pipeline.original_sha256 = "deadbeef" * 8
    pipeline.initial_size = 1024
    pipeline.cas_key = "upload:cas:abc"
    pipeline.pf = MagicMock(sha256=AsyncMock(return_value="d" * 64))
    pipeline.tmp_path = Path("/tmp/t")
    pipeline.cache = MagicMock()
    pipeline.cache.emit_event = AsyncMock()
    pipeline.repo = MagicMock()
    pipeline.repo.update_upload_status = AsyncMock()
    mock_redis.get.return_value = None
    finalize = AsyncMock()

    with (
        patch("app.workers.upload.stages.bazaar.settings") as mock_settings,
        patch("app.workers.upload.pipeline.run_finalize_storage", finalize),
        pytest.raises(RuntimeError, match="Bazaar unavailable"),
    ):
        mock_settings.bazaar_async_enabled = True
        mock_settings.malwarebazaar_fail_closed = True
        mock_settings.upload_pipeline_max_seconds = 600
        await pipeline._fast_finalize_and_enqueue_post_scan()

    finalize.assert_not_awaited()
    emitted = [call.args[2] for call in pipeline.cache.emit_event.await_args_list]
    assert all('"status": "clean"' not in payload for payload in emitted)


@pytest.mark.asyncio
async def test_fail_closed_bazaar_retries_transient_outage(mock_redis: AsyncMock) -> None:
    """A brief Bazaar outage must not fail an otherwise clean folder entry."""
    from app.core.common.exceptions import ServiceUnavailableError
    from app.workers.upload.pipeline import UploadPipeline

    scanner = MagicMock()
    scanner.check_malwarebazaar = AsyncMock(
        side_effect=[
            ServiceUnavailableError("Bazaar unavailable"),
            ServiceUnavailableError("Bazaar unavailable"),
            None,
        ]
    )
    pipeline = UploadPipeline(
        WorkerContext(
            redis=mock_redis, db_sessionmaker=idle_sessionmaker(), job_try=1, scanner=scanner
        ),
        user_id="user-123",
        upload_id="upload-abc",
        quarantine_key="quarantine/user-123/upload-abc/file.pdf",
        original_filename="file.pdf",
        mime_type="application/pdf",
        expected_sha256=None,
    )
    pipeline.original_sha256 = "deadbeef" * 8
    pipeline.cache = MagicMock()
    pipeline.cache.emit_event = AsyncMock()
    mock_redis.get.return_value = None

    with (
        patch("app.workers.upload.stages.bazaar.settings") as mock_settings,
        patch("app.workers.upload.stages.bazaar.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        mock_settings.bazaar_async_enabled = True
        mock_settings.malwarebazaar_fail_closed = True
        mock_settings.upload_pipeline_max_seconds = 600
        await _check_bazaar(pipeline)

    assert scanner.check_malwarebazaar.await_count == 3
    assert sleep.await_count == 2


@pytest.mark.asyncio
async def test_fail_closed_bazaar_exhaustion_has_retryable_error(mock_redis: AsyncMock) -> None:
    """A sustained outage remains fail-closed but is not mislabeled as malware."""
    from app.core.common.exceptions import ServiceUnavailableError
    from app.workers.upload.exceptions import UploadError
    from app.workers.upload.pipeline import UploadPipeline

    scanner = MagicMock()
    scanner.check_malwarebazaar = AsyncMock(
        side_effect=ServiceUnavailableError("Bazaar unavailable")
    )
    pipeline = UploadPipeline(
        WorkerContext(
            redis=mock_redis, db_sessionmaker=idle_sessionmaker(), job_try=1, scanner=scanner
        ),
        user_id="user-123",
        upload_id="upload-abc",
        quarantine_key="quarantine/user-123/upload-abc/file.pdf",
        original_filename="file.pdf",
        mime_type="application/pdf",
        expected_sha256=None,
    )
    pipeline.original_sha256 = "deadbeef" * 8
    pipeline.cache = MagicMock()
    pipeline.cache.emit_event = AsyncMock()
    mock_redis.get.return_value = None

    with (
        patch("app.workers.upload.stages.bazaar.settings") as mock_settings,
        patch("app.workers.upload.stages.bazaar.asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(UploadError, match="temporarily unavailable.*retry"),
    ):
        mock_settings.bazaar_async_enabled = True
        mock_settings.malwarebazaar_fail_closed = True
        mock_settings.upload_pipeline_max_seconds = 600
        await _check_bazaar(pipeline)

    assert scanner.check_malwarebazaar.await_count == 3


@pytest.mark.asyncio
async def test_fail_open_bazaar_outage_is_not_cached_as_clean(mock_redis: AsyncMock) -> None:
    """Fail-open may admit on outage, but must not turn an unknown verdict into clean."""
    from app.core.common.exceptions import ServiceUnavailableError
    from app.workers.upload.pipeline import UploadPipeline

    scanner = MagicMock()
    scanner.check_malwarebazaar = AsyncMock(
        side_effect=ServiceUnavailableError("Bazaar unavailable")
    )
    pipeline = UploadPipeline(
        WorkerContext(
            redis=mock_redis, db_sessionmaker=idle_sessionmaker(), job_try=1, scanner=scanner
        ),
        user_id="user-123",
        upload_id="upload-abc",
        quarantine_key="quarantine/user-123/upload-abc/file.pdf",
        original_filename="file.pdf",
        mime_type="application/pdf",
        expected_sha256=None,
    )
    pipeline.original_sha256 = "deadbeef" * 8
    pipeline.cache = MagicMock()
    pipeline.cache.emit_event = AsyncMock()
    mock_redis.get.return_value = None
    mock_redis.set.reset_mock()

    with (
        patch("app.workers.upload.stages.bazaar.settings") as mock_settings,
        patch("app.workers.upload.stages.bazaar.asyncio.sleep", new_callable=AsyncMock),
    ):
        mock_settings.malwarebazaar_fail_closed = False
        mock_settings.upload_pipeline_max_seconds = 600
        await _check_bazaar(pipeline)

    assert scanner.check_malwarebazaar.await_count == 3
    assert not any(
        call.args and call.args[0] == f"bazaar:clean:{'deadbeef' * 8}"
        for call in mock_redis.set.await_args_list
    )
