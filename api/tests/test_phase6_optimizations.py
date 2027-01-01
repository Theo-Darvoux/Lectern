"""Tests for storage read limits and dynamic multipart chunk sizes."""

from unittest.mock import AsyncMock, patch

import pytest

# ── read_full_object size guard ──────────────────────────────────────────────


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


# ── Dynamic multipart chunk size ─────────────────────────────────────────────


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
