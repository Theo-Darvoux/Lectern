"""Storage accounting: PostgreSQL sum, Redis reservations, plain CAS writes."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import BadRequestError
from app.core.common.upload_errors import UploadErrorCode
from app.core.storage import capacity, facade
from app.core.storage.backends.s3 import S3Backend
from app.models.cas_staging_claim import CasStagingClaim
from app.models.material import Material, MaterialVersion
from app.models.upload import Upload
from tests.test_materials import _create_directory, _create_user


def _upload(key: str, size: int, **values: Any) -> Upload:
    return Upload(
        upload_id=str(uuid.uuid4()),
        final_key=key,
        filename="file.pdf",
        status="clean",
        size_bytes=size,
        **values,
    )


async def test_shared_key_counts_once_across_all_owners(db_session: AsyncSession) -> None:
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)
    material = Material(
        directory_id=directory.id, title="Shared", slug="shared", type="document", author_id=user.id
    )
    now = datetime.now(UTC)
    db_session.add(material)
    db_session.add_all(
        MaterialVersion(
            material=material,
            version_number=number,
            file_key=key,
            file_name="file.pdf",
            file_size=size,
            deleted_at=deleted_at,
        )
        for number, key, size, deleted_at in (
            (1, "cas/shared", 100, now),
            (2, "cas/shared", 100, None),
            (3, "materials/legacy.pdf", 20, now),
        )
    )
    db_session.add_all([_upload("cas/shared", 100, cas_ref_count=1) for _ in range(2)])
    db_session.add_all(
        CasStagingClaim(
            user_id=user.id,
            file_key=key,
            sha256="a" * 64,
            size_bytes=size,
            expires_at=now + timedelta(hours=1),
        )
        for key, size in (("cas/shared", 100), ("cas/qcm", 3))
    )
    await db_session.commit()

    assert await capacity.get_storage_usage(db_session) == 123


async def test_upload_counts_only_while_garbage_collection_keeps_its_object(
    db_session: AsyncSession,
) -> None:
    long_ago = datetime.now(UTC) - timedelta(days=3)
    db_session.add_all(
        [
            _upload("cas/referenced", 1, cas_ref_count=1, updated_at=long_ago),
            _upload("cas/just-released", 10, cas_ref_count=0),
            _upload("cas/collected", 100, cas_ref_count=0, updated_at=long_ago),
            # Held by its reservation until the object is deleted.
            _upload("uploads/user/staged.txt", 1000),
        ]
    )
    await db_session.commit()

    assert await capacity.get_storage_usage(db_session) == 11


async def test_concurrent_reservations_respect_the_limit(fake_redis_setup, monkeypatch) -> None:
    monkeypatch.setattr(settings, "max_storage_gb", 100 / 1024**3)
    monkeypatch.setattr(capacity, "get_storage_usage", AsyncMock(return_value=60))

    results = await asyncio.gather(
        *(
            capacity.reserve_storage_limit(10, f"upload-{i}", fake_redis_setup, AsyncMock())
            for i in range(10)
        ),
        return_exceptions=True,
    )

    rejected = [result for result in results if result is not None]
    assert len(rejected) == 6
    assert all(
        isinstance(error, BadRequestError) and error.code == UploadErrorCode.STORAGE_FULL
        for error in rejected
    )


async def test_usage_is_summed_again_only_after_the_cache_expires(
    fake_redis_setup, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "max_storage_gb", 100 / 1024**3)
    usage = AsyncMock(return_value=60)
    monkeypatch.setattr(capacity, "get_storage_usage", usage)
    clock = [1000.0]
    monkeypatch.setattr(capacity.time, "monotonic", lambda: clock[0])

    await capacity.reserve_storage_limit(10, "first", fake_redis_setup, AsyncMock())
    usage.return_value = 95
    clock[0] += capacity._USAGE_CACHE_SECONDS - 0.1
    await capacity.reserve_storage_limit(10, "second", fake_redis_setup, AsyncMock())
    assert usage.await_count == 1

    clock[0] += 0.2
    with pytest.raises(BadRequestError):
        await capacity.reserve_storage_limit(10, "third", fake_redis_setup, AsyncMock())
    assert usage.await_count == 2


async def test_no_limit_means_no_reservation(monkeypatch) -> None:
    monkeypatch.setattr(settings, "max_storage_gb", 0)
    redis = AsyncMock()

    await capacity.reserve_storage_limit(10**15, "upload", redis, AsyncMock())
    await capacity.release_storage_reservation("upload", redis)

    assert redis.mock_calls == []


async def test_outbox_payloads_from_older_versions_still_run(
    db_session: AsyncSession, fake_redis_setup, monkeypatch
) -> None:
    from app.workers import storage_ops

    monkeypatch.setattr(settings, "max_storage_gb", 1)
    monkeypatch.setattr(storage_ops, "delete_object", AsyncMock())
    ctx = {"redis": fake_redis_setup}
    await capacity.reserve_storage_limit(100, "upload-1", fake_redis_setup, db_session)
    await capacity.reserve_storage_limit(100, "upload-2", fake_redis_setup, db_session)

    await storage_ops.release_storage_reservations(
        ctx, {"reservation_ids": ["upload-1"], "refresh_legacy_usage": True}
    )
    await storage_ops.delete_storage_objects(ctx, ["uploads/user/file.txt"], ["upload-2"], True)

    assert await fake_redis_setup.get(capacity._STORAGE_RESERVATION_TOTAL) == 0


class _FlakyClient:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_next = True

    async def put_object(self, **kwargs: Any) -> None:
        if self.fail_next:
            self.fail_next = False
            raise OSError("connection reset")
        self.objects[kwargs["Key"]] = kwargs["Body"]


class _FlakyBackend(S3Backend):
    def __init__(self) -> None:
        self.client = _FlakyClient()

    def _cfg(self) -> dict[str, Any]:
        return {"bucket": "test"}

    @asynccontextmanager
    async def _client(self, _cfg: dict[str, Any] | None = None):
        yield self.client


async def test_failed_cas_write_does_not_block_the_next_one(
    db_session: AsyncSession, fake_redis_setup, monkeypatch
) -> None:
    backend = _FlakyBackend()
    monkeypatch.setattr(facade, "get_storage", lambda: backend)
    monkeypatch.setattr(settings, "max_storage_gb", 1)

    with pytest.raises(OSError, match="connection reset"):
        await facade.upload_file(b"first", "cas/first")

    await capacity.reserve_storage_limit(6, "second", fake_redis_setup, db_session)
    await facade.upload_file(b"second", "cas/second")

    assert backend.client.objects == {"cas/second": b"second"}


async def test_bucket_bytes_counts_every_object_and_lists_once(
    monkeypatch: pytest.MonkeyPatch, fake_redis_setup: Any
) -> None:
    listings = 0

    async def objects() -> Any:
        nonlocal listings
        listings += 1
        for key in ("cas/a", "thumbnails/a.webp", "avatars/u/a.webp"):
            yield {"Key": key, "Size": 10}

    monkeypatch.setattr(capacity, "list_objects", objects)

    assert await capacity.get_bucket_bytes(fake_redis_setup) == 30
    assert await capacity.get_bucket_bytes(fake_redis_setup) == 30
    assert listings == 1
