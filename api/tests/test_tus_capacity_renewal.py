"""TUS capacity renewal: every PATCH renews the reservation, finalize revalidates it.

The capacity scripts are routed to the real Lua executed with /usr/bin/lua (see
tests/lua_storage_runner.py), so expiration and atomic re-reservation are the
production semantics, not a mock.
"""

from __future__ import annotations

import base64
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.storage import capacity
from app.core.storage.multipart_completion import MultipartCompletionError
from tests.lua_storage_runner import LuaScriptRunner
from tests.test_tus import _auth_headers, _create_user

CAPACITY_BYTES = 100
PDF_CHUNK = b"%PDF-1.4\n%"  # 10 bytes, sniffs as application/pdf

_SCRIPTS = {
    capacity._STORAGE_RESERVE_SCRIPT: "storage_reserve.lua",
    capacity._STORAGE_RENEW_SCRIPT: "storage_renew.lua",
    capacity._STORAGE_RELEASE_SCRIPT: "storage_release.lua",
}


class _Clock:
    """Fake clock for the capacity module only (reservation now/expires_at)."""

    def __init__(self) -> None:
        self.now = time.time()

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return time.monotonic()


@pytest.fixture
def lua_capacity(mock_redis, fake_redis_setup, monkeypatch):
    """Route the capacity scripts to the real Lua executed with /usr/bin/lua."""
    runner = LuaScriptRunner()
    monkeypatch.setattr(settings, "max_storage_gb", CAPACITY_BYTES / 1024**3)
    monkeypatch.setattr(capacity, "get_storage_usage", AsyncMock(return_value=0))
    monkeypatch.setattr(capacity, "_cached_usage", None)
    clock = _Clock()
    monkeypatch.setattr(capacity, "time", clock)

    original = mock_redis.register_script.side_effect

    def register_script(script_text):
        if script_text in _SCRIPTS:
            return runner.register_script(script_text, _SCRIPTS)
        return original(script_text)

    mock_redis.register_script.side_effect = register_script
    return SimpleNamespace(runner=runner, clock=clock)


@pytest.fixture
def mock_storage():
    with (
        patch("app.routers.tus.create_multipart_upload", new_callable=AsyncMock) as m_create,
        patch("app.routers.tus.upload_part", new_callable=AsyncMock) as m_upload,
        patch("app.routers.tus.complete_multipart_verified", new_callable=AsyncMock) as m_complete,
        patch("app.routers.tus.abort_multipart_upload", new_callable=AsyncMock) as m_abort,
        patch("app.routers.tus.delete_object", new_callable=AsyncMock) as m_delete,
    ):
        m_create.return_value = "mock_s3_upload_id"
        m_upload.return_value = "mock_etag"
        yield {
            "create": m_create,
            "upload": m_upload,
            "complete": m_complete,
            "abort": m_abort,
            "delete": m_delete,
        }


def _metadata(filename: str) -> str:
    return (
        f"filename {base64.b64encode(filename.encode()).decode()}, "
        f"filetype {base64.b64encode(b'application/pdf').decode()}"
    )


async def _create_tus(
    client: AsyncClient, headers: dict[str, str], length: int, filename: str
) -> str:
    response = await client.post(
        "/api/upload/tus",
        headers={
            **headers,
            "Tus-Resumable": "1.0.0",
            "Upload-Length": str(length),
            "Upload-Metadata": _metadata(filename),
        },
    )
    assert response.status_code == 201, response.text
    return response.headers["Location"].split("/")[-1]


def _patch_headers(headers: dict[str, str], offset: int) -> dict[str, str]:
    return {
        **headers,
        "Tus-Resumable": "1.0.0",
        "Content-Type": "application/offset+octet-stream",
        "Upload-Offset": str(offset),
    }


def _state(fake_redis_setup, tus_id: str) -> dict:
    return fake_redis_setup.data[f"tus:state:{tus_id}"]


def _upload_id(fake_redis_setup, tus_id: str) -> str:
    return _state(fake_redis_setup, tus_id)[b"upload_id"].decode()


async def test_final_patch_refused_when_reservation_expired_and_capacity_taken(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
    mock_arq_pool,
    lua_capacity,
    mock_storage,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    headers = _auth_headers(user)

    tus_a = await _create_tus(client, headers, 10, "a.pdf")
    upload_id_a = _upload_id(fake_redis_setup, tus_a)
    assert lua_capacity.runner.sizes == {upload_id_a: 10}

    # 25h later, the creation-time reservation (24h TTL) has expired.
    lua_capacity.clock.now += 25 * 3600

    tus_b = await _create_tus(client, headers, 95, "b.pdf")
    upload_id_b = _upload_id(fake_redis_setup, tus_b)
    # B was accepted because A's expired reservation was purged.
    assert lua_capacity.runner.sizes == {upload_id_b: 95}

    response = await client.patch(
        f"/api/upload/tus/{tus_a}", headers=_patch_headers(headers, 0), content=PDF_CHUNK
    )

    assert response.status_code == 400
    assert response.json()["error_code"] == "ERR_STORAGE_FULL"
    # The refusal comes from the real Lua renew script executed with /usr/bin/lua,
    # not from a mock: it ran with A's reservation id and left the accounting
    # untouched (B still holds the 95 bytes alone).
    assert any(
        name == "storage_renew.lua" and args[0] == upload_id_a
        for name, args in lua_capacity.runner.calls
    )
    # Refused before any byte reached storage, without completing or enqueueing.
    mock_storage["upload"].assert_not_called()
    mock_storage["complete"].assert_not_called()
    mock_arq_pool.enqueue_job.assert_not_called()
    state = _state(fake_redis_setup, tus_a)
    assert state.get(b"enqueued") != b"1"
    assert state[b"offset"] == b"0"
    assert lua_capacity.runner.sizes == {upload_id_b: 95}


async def test_final_patch_rereserves_and_enqueues_exactly_once_on_retry(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
    mock_arq_pool,
    lua_capacity,
    mock_storage,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    headers = _auth_headers(user)

    tus_a = await _create_tus(client, headers, 10, "a.pdf")
    upload_id_a = _upload_id(fake_redis_setup, tus_a)
    lua_capacity.clock.now += 25 * 3600

    tus_b = await _create_tus(client, headers, 50, "b.pdf")
    upload_id_b = _upload_id(fake_redis_setup, tus_b)
    assert lua_capacity.runner.sizes == {upload_id_b: 50}

    response = await client.patch(
        f"/api/upload/tus/{tus_a}", headers=_patch_headers(headers, 0), content=PDF_CHUNK
    )
    assert response.status_code == 204, response.text
    assert response.headers["X-Lectern-File-Key"]
    mock_arq_pool.enqueue_job.assert_called_once()
    # A was atomically re-reserved next to B, without double counting.
    assert lua_capacity.runner.sizes == {upload_id_a: 10, upload_id_b: 50}
    assert lua_capacity.runner.total == 60
    assert any(
        name == "storage_renew.lua" and args[0] == upload_id_a
        for name, args in lua_capacity.runner.calls
    )
    assert _state(fake_redis_setup, tus_a)[b"enqueued"] == b"1"

    # Retry of the finalization (zero-byte PATCH at the final offset) is idempotent.
    retry = await client.patch(
        f"/api/upload/tus/{tus_a}", headers=_patch_headers(headers, 10), content=b""
    )
    assert retry.status_code == 204
    mock_arq_pool.enqueue_job.assert_called_once()


async def test_head_retry_revalidates_expired_reservation_before_completing(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
    mock_redis,
    mock_arq_pool,
    lua_capacity,
    mock_storage,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    headers = _auth_headers(user)

    tus_a = await _create_tus(client, headers, 10, "a.pdf")
    upload_id_a = _upload_id(fake_redis_setup, tus_a)

    # Final PATCH: the S3 completion fails retryably, so nothing is enqueued yet.
    mock_storage["complete"].side_effect = MultipartCompletionError("boom", retryable=True)
    response = await client.patch(
        f"/api/upload/tus/{tus_a}", headers=_patch_headers(headers, 0), content=PDF_CHUNK
    )
    assert response.status_code == 503
    mock_arq_pool.enqueue_job.assert_not_called()
    state = _state(fake_redis_setup, tus_a)
    assert state[b"offset"] == b"10"
    assert state[b"finalizing"] == b"1"
    assert state.get(b"enqueued") != b"1"

    # 25h later the reservation expired and B took the capacity.
    lua_capacity.clock.now += 25 * 3600
    tus_b = await _create_tus(client, headers, 95, "b.pdf")
    upload_id_b = _upload_id(fake_redis_setup, tus_b)
    assert lua_capacity.runner.sizes == {upload_id_b: 95}

    # HEAD retry: finalize revalidates BEFORE completing -> refused, no enqueue.
    head = await client.head(
        f"/api/upload/tus/{tus_a}", headers={**headers, "Tus-Resumable": "1.0.0"}
    )
    assert head.status_code == 400
    assert mock_storage["complete"].await_count == 1  # not called again
    mock_arq_pool.enqueue_job.assert_not_called()
    assert _state(fake_redis_setup, tus_a).get(b"enqueued") != b"1"
    # The refusal was decided by the real Lua renew script on A's expired reservation.
    assert any(
        name == "storage_renew.lua" and args[0] == upload_id_a
        for name, args in lua_capacity.runner.calls
    )

    # Capacity freed: the same HEAD retry now completes and enqueues exactly once.
    await capacity.release_storage_reservation(upload_id_b, mock_redis)
    assert lua_capacity.runner.total == 0
    mock_storage["complete"].side_effect = None

    head = await client.head(
        f"/api/upload/tus/{tus_a}", headers={**headers, "Tus-Resumable": "1.0.0"}
    )
    assert head.status_code == 200
    assert head.headers["X-Lectern-File-Key"]
    assert mock_storage["complete"].await_count == 2
    mock_arq_pool.enqueue_job.assert_called_once()

    # A further HEAD retry hits the enqueued tombstone: no second enqueue.
    head = await client.head(
        f"/api/upload/tus/{tus_a}", headers={**headers, "Tus-Resumable": "1.0.0"}
    )
    assert head.status_code == 200
    mock_arq_pool.enqueue_job.assert_called_once()
