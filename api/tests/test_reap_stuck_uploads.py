"""Uploads whose job disappeared are settled; uploads that still have one are left alone."""

import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from arq.jobs import serialize_job
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database.database as database
from app.models.upload import Upload
from app.workers.reap_stuck_uploads import STUCK_AFTER, reap_stuck_uploads
from app.workers.upload.context import WorkerContext
from app.workers.upload.repository import PUBLISHED_STAGE, UploadWorkerRepository

_OLD = STUCK_AFTER + timedelta(minutes=1)


def _redis(queued: dict[str, str] | None = None) -> AsyncMock:
    """Queue content as ARQ stores it: ``queued`` maps an upload id to its queue."""
    queued = queued or {}
    redis = AsyncMock()

    async def zrange(queue: str, _start: int, _end: int) -> list[bytes]:
        return [upload_id.encode() for upload_id, name in queued.items() if name == queue]

    async def mget(keys: list[str]) -> list[bytes | None]:
        return [
            serialize_job("job", (), {"upload_id": key.removeprefix("arq:job:")}, 1, 0)
            for key in keys
        ]

    redis.zrange = zrange
    redis.mget = mget
    redis.exists.return_value = 0
    return redis


async def _add(db: AsyncSession, *, age: timedelta, **values: Any) -> Upload:
    upload_id = str(uuid.uuid4())
    user_id = uuid.uuid4()
    row = Upload(
        **{
            "upload_id": upload_id,
            "user_id": user_id,
            "quarantine_key": f"quarantine/{user_id}/{upload_id}/f.pdf",
            "filename": "f.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 100,
            "updated_at": datetime.now(UTC) - age,
            **values,
        }
    )
    db.add(row)
    await db.commit()
    return row


async def _reap(redis: AsyncMock) -> None:
    await reap_stuck_uploads(
        {"redis": redis, "db_sessionmaker": database.async_session_factory, "job_try": 1}
    )


@pytest.fixture
def effects() -> Iterator[dict[str, AsyncMock]]:
    mocks = {name: AsyncMock() for name in ("emit", "release", "merge", "webhook")}
    module = "app.workers.process_upload_post_scan"
    with (
        patch("app.workers.upload.pipeline.UploadCacheRepository.emit_event", mocks["emit"]),
        patch("app.workers.upload.pipeline.release_storage_reservation", mocks["release"]),
        patch(f"{module}.trigger_pending_auto_merges", mocks["merge"]),
        patch(f"{module}.UploadWorkerRepository.maybe_dispatch_webhook", mocks["webhook"]),
        patch(
            "app.workers.upload.lifecycle_lock.redis_lock", lambda *_args, **_kwargs: nullcontext()
        ),
    ):
        yield mocks


async def test_stuck_processing_upload_fails_and_frees_its_resources(
    db_session: AsyncSession, effects: dict[str, AsyncMock]
) -> None:
    row = await _add(db_session, age=_OLD, status="processing")
    redis = _redis()

    await _reap(redis)

    await db_session.refresh(row)
    assert row.status == "failed"
    assert row.error_detail
    assert '"status": "failed"' in effects["emit"].await_args.args[2]
    effects["release"].assert_awaited_once_with(row.upload_id, redis)
    redis.zrem.assert_awaited_once_with(f"quota:uploads:{row.user_id}", row.quarantine_key)


@pytest.mark.parametrize("queue", ["arq:queue", "upload-fast", "upload-slow"])
async def test_upload_with_a_live_or_queued_job_is_left_alone(
    db_session: AsyncSession, effects: dict[str, AsyncMock], queue: str
) -> None:
    row = await _add(db_session, age=_OLD, status="processing")
    await _reap(_redis({row.upload_id: queue}))
    await db_session.refresh(row)
    assert row.status == "processing"
    effects["emit"].assert_not_awaited()


async def test_recent_and_waiting_uploads_are_left_alone(
    db_session: AsyncSession, effects: dict[str, AsyncMock]
) -> None:
    recent = await _add(db_session, age=timedelta(minutes=5), status="processing")
    waiting = await _add(db_session, age=_OLD, status="pending")
    await _reap(_redis())
    for row, status in ((recent, "processing"), (waiting, "pending")):
        await db_session.refresh(row)
        assert row.status == status


async def test_nothing_is_failed_when_the_queues_cannot_be_read(
    db_session: AsyncSession, effects: dict[str, AsyncMock]
) -> None:
    row = await _add(db_session, age=_OLD, status="processing")
    redis = _redis()
    redis.zrange = AsyncMock(side_effect=ConnectionError("redis down"))
    with pytest.raises(ConnectionError):
        await _reap(redis)
    await db_session.refresh(row)
    assert row.status == "processing"


@pytest.mark.parametrize(
    ("status", "cas_ref_count", "processing_status"),
    [("clean", 1, "pending"), ("clean", 1, "running"), ("applied", 0, "running")],
)
async def test_stuck_post_scan_is_degraded_and_unblocks_its_followups(
    db_session: AsyncSession,
    effects: dict[str, AsyncMock],
    status: str,
    cas_ref_count: int,
    processing_status: str,
) -> None:
    row = await _add(
        db_session,
        age=_OLD,
        status=status,
        final_key="cas/stuck",
        cas_ref_count=cas_ref_count,
        processing_status=processing_status,
    )
    await _reap(_redis())
    await db_session.refresh(row)
    assert (row.status, row.processing_status) == (status, "degraded")
    effects["webhook"].assert_awaited_once_with(row.upload_id)
    effects["merge"].assert_awaited_once()


async def test_staged_text_edit_is_not_a_stuck_post_scan(
    db_session: AsyncSession, effects: dict[str, AsyncMock]
) -> None:
    row = await _add(
        db_session, age=_OLD, status="clean", quarantine_key=None, final_key="uploads/u/i/f.md"
    )
    await _reap(_redis())
    await db_session.refresh(row)
    assert row.processing_status == "pending"


def _repo() -> UploadWorkerRepository:
    return UploadWorkerRepository(
        WorkerContext(redis=AsyncMock(), db_sessionmaker=database.async_session_factory)
    )


async def test_post_scan_job_still_in_the_outbox_is_not_stuck(db_session: AsyncSession) -> None:
    row = await _add(db_session, age=timedelta(0), status="processing")
    repo = _repo()
    assert await repo.publish_clean_upload(
        db_session,
        row.upload_id,
        sha256="a" * 64,
        content_sha256="b" * 64,
        final_key="cas/outbox",
        cas_key="upload:cas:outbox",
        cas_ref_count=1,
        post_scan_kwargs={"upload_id": row.upload_id},
    )
    future = datetime.now(UTC) + timedelta(hours=1)
    assert await repo.list_unsettled_post_scans(future, 10) == []


async def test_publication_sets_the_stage_and_cannot_be_undone(db_session: AsyncSession) -> None:
    row = await _add(db_session, age=timedelta(0), status="processing")
    repo = _repo()
    assert not await repo.is_published(row.upload_id)
    assert await repo.publish_clean_upload(
        db_session,
        row.upload_id,
        sha256="a" * 64,
        content_sha256="b" * 64,
        final_key="cas/published",
        cas_key="upload:cas:published",
        cas_ref_count=1,
        post_scan_kwargs={"upload_id": row.upload_id},
    )
    await db_session.refresh(row)
    assert (row.status, row.pipeline_stage) == ("clean", PUBLISHED_STAGE)
    assert await repo.is_published(row.upload_id)

    for status in ("clean", "applied"):
        row.status = status
        await db_session.commit()
        assert not await repo.update_upload_status(row.upload_id, "processing")
        assert not await repo.update_upload_status(row.upload_id, "failed")
        await db_session.refresh(row)
        assert row.status == status


async def test_dead_letter_rerun_can_start_from_a_failed_row(db_session: AsyncSession) -> None:
    row = await _add(db_session, age=timedelta(0), status="failed")
    repo = _repo()
    assert not await repo.is_published(row.upload_id)
    assert await repo.update_upload_status(row.upload_id, "processing")
