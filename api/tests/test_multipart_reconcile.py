import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database.database as database
from app.models.upload import Upload
from app.services.upload import TUS_ACTIVE_SESSIONS, TUS_STATE_PREFIX
from app.workers.reconcile_multipart import reconcile_multipart_uploads


def _multipart(upload_id: str, s3_upload_id: str, age: timedelta) -> dict[str, Any]:
    return {
        "UploadId": s3_upload_id,
        "Key": f"quarantine/user/{upload_id}/f.txt",
        "Initiated": datetime.now(UTC) - age,
    }


def _listing(*items: dict[str, Any]):
    async def list_multipart(prefix: str):
        assert prefix == "quarantine/"
        for item in items:
            yield item

    return list_multipart


async def _add_upload(db_session: AsyncSession, upload_id: str, status: str) -> None:
    db_session.add(
        Upload(
            upload_id=upload_id,
            user_id=uuid.uuid4(),
            quarantine_key=f"quarantine/user/{upload_id}/f.txt",
            filename="f.txt",
            mime_type="text/plain",
            size_bytes=100,
            status=status,
        )
    )
    await db_session.commit()


async def _run_reconcile(
    redis: Any,
    *items: dict[str, Any],
    session_factory: Any = None,
) -> tuple[MagicMock, AsyncMock]:
    listing = MagicMock(side_effect=_listing(*items))
    ctx = {
        "redis": redis,
        "db_sessionmaker": session_factory or database.async_session_factory,
    }
    with (
        patch("app.workers.reconcile_multipart.list_multipart_uploads", new=listing),
        patch(
            "app.workers.reconcile_multipart.abort_multipart_upload", new_callable=AsyncMock
        ) as abort,
    ):
        await reconcile_multipart_uploads(ctx)
    return listing, abort


@pytest.mark.asyncio
async def test_reconcile_aborts_orphan(db_session: AsyncSession, fake_redis_setup: Any) -> None:
    orphan = _multipart("up-orphan", "s3-orphan", timedelta(hours=3))

    listing, abort = await _run_reconcile(fake_redis_setup, orphan)

    listing.assert_called_once_with(prefix="quarantine/")
    abort.assert_awaited_once_with(orphan["Key"], "s3-orphan")


@pytest.mark.asyncio
async def test_reconcile_aborts_finalized_upload(
    db_session: AsyncSession, fake_redis_setup: Any
) -> None:
    await _add_upload(db_session, "up-clean", "clean")
    finalized = _multipart("up-clean", "s3-clean", timedelta(hours=3))

    listing, abort = await _run_reconcile(fake_redis_setup, finalized)

    listing.assert_called_once_with(prefix="quarantine/")
    abort.assert_awaited_once_with(finalized["Key"], "s3-clean")


@pytest.mark.asyncio
async def test_reconcile_skips_active_tus(db_session: AsyncSession) -> None:
    redis = AsyncMock()
    redis.smembers.return_value = [b"tus-active"]
    redis.hget.return_value = b"s3-active"
    active = _multipart("up-active", "s3-active", timedelta(hours=3))

    listing, abort = await _run_reconcile(redis, active)

    redis.smembers.assert_awaited_once_with(TUS_ACTIVE_SESSIONS)
    redis.hget.assert_awaited_once_with(f"{TUS_STATE_PREFIX}tus-active", "s3_upload_id")
    listing.assert_called_once_with(prefix="quarantine/")
    abort.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_skips_recent(db_session: AsyncSession, fake_redis_setup: Any) -> None:
    recent = _multipart("up-recent", "s3-recent", timedelta(minutes=30))

    listing, abort = await _run_reconcile(fake_redis_setup, recent)

    listing.assert_called_once_with(prefix="quarantine/")
    abort.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_fails_closed_when_db_query_fails(fake_redis_setup: Any) -> None:
    mock_session = AsyncMock()
    mock_session.__aenter__.return_value = mock_session
    mock_session.scalars.side_effect = RuntimeError("database unavailable")
    session_factory = MagicMock(return_value=mock_session)
    orphan = _multipart("up-orphan", "s3-orphan", timedelta(hours=3))

    listing, abort = await _run_reconcile(fake_redis_setup, orphan, session_factory=session_factory)

    listing.assert_not_called()
    abort.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "processing"])
async def test_reconcile_preserves_live_upload(
    status: str, db_session: AsyncSession, fake_redis_setup: Any
) -> None:
    await _add_upload(db_session, "up-live", status)
    live = _multipart("up-live", "s3-live", timedelta(hours=3))

    listing, abort = await _run_reconcile(fake_redis_setup, live)

    listing.assert_called_once_with(prefix="quarantine/")
    abort.assert_not_awaited()
