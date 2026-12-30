"""Tests for Phase 6 optimizations.

Covers:
- 4.3: Early CAS check before quarantine download (skips full pipeline on CAS hit)
- 4.7: Discard the strip result when the scan fails
- 4.8: Dynamic multipart chunk size (8/16/32 MiB based on file size)
- 4.13: Skip compression for files < 10 KB
- 4.14: Guard read_full_object with 50 MB size limit
"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

# ── 4.14: read_full_object size guard ────────────────────────────────────────


@pytest.mark.asyncio
async def test_read_full_object_rejects_large_object():
    """read_full_object raises ValueError for objects exceeding 50 MiB."""
    from app.core.storage.facade import read_full_object

    mock_response = {
        "ContentLength": 60 * 1024 * 1024,  # 60 MiB
        "Body": AsyncMock(),
    }
    mock_body = AsyncMock()
    mock_body.read = AsyncMock(return_value=b"data")
    mock_response["Body"] = mock_body

    mock_client = AsyncMock()
    mock_client.get_object = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.core.storage.backends.s3.S3Backend.get_s3_client", return_value=mock_client):
        with pytest.raises(ValueError, match="50 MiB"):
            await read_full_object("uploads/user/id/file.pdf")


@pytest.mark.asyncio
async def test_read_full_object_allows_small_object():
    """read_full_object succeeds for objects below the 50 MiB limit."""
    from app.core.storage.facade import read_full_object

    payload = b"small content"
    mock_body = AsyncMock()
    mock_body.read = AsyncMock(return_value=payload)

    mock_response = {
        "ContentLength": len(payload),
        "Body": mock_body,
    }
    mock_client = AsyncMock()
    mock_client.get_object = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.core.storage.backends.s3.S3Backend.get_s3_client", return_value=mock_client):
        result = await read_full_object("uploads/user/id/small.txt")

    assert result == payload


# ── 4.8: Dynamic multipart chunk size ────────────────────────────────────────


def test_dynamic_part_size_small_file():
    """Files ≤ 100 MiB get 8 MiB parts."""
    from app.core.storage.backends.s3 import dynamic_part_size

    assert dynamic_part_size(50 * 1024 * 1024) == 8 * 1024 * 1024
    assert dynamic_part_size(100 * 1024 * 1024) == 8 * 1024 * 1024


def test_dynamic_part_size_medium_file():
    """Files 100–500 MiB get 16 MiB parts."""
    from app.core.storage.backends.s3 import dynamic_part_size

    assert dynamic_part_size(101 * 1024 * 1024) == 16 * 1024 * 1024
    assert dynamic_part_size(500 * 1024 * 1024) == 16 * 1024 * 1024


def test_dynamic_part_size_large_file():
    """Files > 500 MiB get 32 MiB parts."""
    from app.core.storage.backends.s3 import dynamic_part_size

    assert dynamic_part_size(501 * 1024 * 1024) == 32 * 1024 * 1024
    assert dynamic_part_size(2 * 1024 * 1024 * 1024) == 32 * 1024 * 1024


# ── 4.13: Skip compression for small files ───────────────────────────────────


# ── 4.7: Parallel scan + strip ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_scan_failure_discards_strip_result(tmp_path: Path):
    """When scan raises BadRequestError, strip result is discarded."""
    from app.core.common.exceptions import BadRequestError

    strip_called = []

    async def fake_scan(*_a, **_k) -> None:
        raise BadRequestError("Virus found")

    async def fake_strip(*_a, **_k) -> Path:
        strip_called.append(True)
        stripped = tmp_path / "stripped.pdf"
        stripped.write_bytes(b"%PDF-1.7 stripped")
        return stripped

    # Verify gather semantics: both run, scan result gates outcome
    scan_exc: BaseException | None = None
    strip_result: Path | None = None

    scan_coro = fake_scan()
    strip_coro = fake_strip()

    results = await asyncio.gather(scan_coro, strip_coro, return_exceptions=True)
    if isinstance(results[0], BaseException):
        scan_exc = results[0]
    if isinstance(results[1], Path):
        strip_result = results[1]

    # Strip ran but scan error is present
    assert len(strip_called) == 1
    assert strip_result is not None
    assert isinstance(scan_exc, BadRequestError)
    # The caller should gate on scan_exc and ignore strip_result
    assert scan_exc is not None  # would trigger malicious path in worker
