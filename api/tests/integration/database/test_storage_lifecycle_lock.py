"""PostgreSQL lifecycle locks that keep garbage collection off re-adopted keys."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core.storage.liveness import (
    acquire_storage_lifecycle_xact_lock,
    storage_key_is_live,
)
from app.models.upload import Upload
from app.workers.upload.context import WorkerContext
from app.workers.upload.repository import UploadWorkerRepository

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def lifecycle_engine() -> AsyncEngine:
    """Give each async test an engine bound only to its current event loop."""
    if not settings.database_url.startswith("postgresql"):
        pytest.skip("real PostgreSQL DATABASE_URL is required")

    test_engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        yield test_engine
    finally:
        await test_engine.dispose()


async def _delete_lifecycle_test_upload(
    sessions: async_sessionmaker,
    upload_id: str,
) -> None:
    async with sessions() as cleanup:
        await cleanup.execute(delete(Upload).where(Upload.upload_id == upload_id))
        await cleanup.commit()


async def test_gc_candidate_waits_for_cas_publisher_then_rechecks_liveness(
    lifecycle_engine: AsyncEngine,
) -> None:
    """Reproduce orphan discovery -> concurrent admission -> stale GC deletion attempt."""
    sessions = async_sessionmaker(lifecycle_engine, expire_on_commit=False)
    key = f"cas/lifecycle-{uuid.uuid4().hex}"
    upload_id = f"lifecycle-publish-{uuid.uuid4().hex}"
    object_store: dict[str, bytes] = {key: b"old-orphan"}

    # T1: GC legitimately discovers an orphan before either side owns the
    # lifecycle lock. This is only a candidate decision.
    async with sessions() as discovery:
        assert not await storage_key_is_live(discovery, key)

    object_written = asyncio.Event()
    release_publisher = asyncio.Event()
    gc_attempt_started = asyncio.Event()
    gc_acquired = asyncio.Event()

    async def publish_same_cas() -> None:
        # T2/T3: the upload's transaction owns the lock across the physical write and
        # the authoritative Upload publication.
        async with sessions() as publication:
            await acquire_storage_lifecycle_xact_lock(publication, key)
            object_store[key] = b"newly-published"
            object_written.set()
            await release_publisher.wait()
            publication.add(
                Upload(
                    upload_id=upload_id,
                    final_key=key,
                    status="clean",
                    filename="same.pdf",
                    cas_ref_count=1,
                )
            )
            await publication.commit()

    async def stale_gc_attempt() -> bool:
        # T4: GC reaches the previously recorded candidate. It must block on
        # the same key until publication is completely visible, then re-check.
        async with sessions() as gc:
            gc_attempt_started.set()
            await acquire_storage_lifecycle_xact_lock(gc, key)
            gc_acquired.set()
            live = await storage_key_is_live(gc, key)
            if not live:
                object_store.pop(key, None)
            await gc.commit()
            return live

    publisher = asyncio.create_task(publish_same_cas())
    gc: asyncio.Task[bool] | None = None
    try:
        await asyncio.wait_for(object_written.wait(), timeout=5)
        gc = asyncio.create_task(stale_gc_attempt())
        await asyncio.wait_for(gc_attempt_started.wait(), timeout=5)
        await asyncio.sleep(0.2)
        assert not gc_acquired.is_set(), "GC crossed the publisher lifecycle lock early"

        release_publisher.set()
        await asyncio.wait_for(publisher, timeout=5)
        assert gc is not None
        assert await asyncio.wait_for(gc, timeout=5) is True
        assert object_store[key] == b"newly-published"
    finally:
        release_publisher.set()
        if not publisher.done():
            await publisher
        if gc is not None and not gc.done():
            gc.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await gc
        await _delete_lifecycle_test_upload(sessions, upload_id)


async def test_gc_lock_forces_later_cas_publisher_to_rewrite_after_delete(
    lifecycle_engine: AsyncEngine,
) -> None:
    """Reproduce GC lock first -> uploader blocks -> delete -> uploader rewrites/publishes."""
    sessions = async_sessionmaker(lifecycle_engine, expire_on_commit=False)
    key = f"cas/lifecycle-{uuid.uuid4().hex}"
    upload_id = f"lifecycle-rewrite-{uuid.uuid4().hex}"
    object_store: dict[str, bytes] = {key: b"old-orphan"}
    uploader_attempt_started = asyncio.Event()
    uploader_acquired = asyncio.Event()

    async def publish_same_cas() -> None:
        uploader_attempt_started.set()
        async with sessions() as publication:
            await acquire_storage_lifecycle_xact_lock(publication, key)
            uploader_acquired.set()
            object_store[key] = b"replacement"
            publication.add(
                Upload(
                    upload_id=upload_id,
                    final_key=key,
                    status="clean",
                    filename="same.pdf",
                    cas_ref_count=1,
                )
            )
            await publication.commit()

    uploader: asyncio.Task[None] | None = None
    try:
        async with sessions() as gc:
            # T1/T2: GC owns the transaction lock and has freshly established
            # that the candidate is still an orphan.
            await acquire_storage_lifecycle_xact_lock(gc, key)
            assert not await storage_key_is_live(gc, key)

            uploader = asyncio.create_task(publish_same_cas())
            await asyncio.wait_for(uploader_attempt_started.wait(), timeout=5)
            await asyncio.sleep(0.2)
            assert not uploader_acquired.is_set(), "publisher crossed the GC lifecycle lock early"

            # T3: destructive I/O occurs while admission is excluded.
            object_store.pop(key, None)
            await gc.commit()

        # T4/T5: only after deletion commits may the uploader acquire the lock;
        # it rewrites identical content and publishes ownership before releasing.
        assert uploader is not None
        await asyncio.wait_for(uploader, timeout=5)
        assert object_store[key] == b"replacement"
        async with sessions() as verify:
            assert await storage_key_is_live(verify, key)
    finally:
        if uploader is not None and not uploader.done():
            uploader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await uploader
        await _delete_lifecycle_test_upload(sessions, upload_id)


async def test_thumbnail_lifecycle_lock_conflicts_with_prune_transaction(
    lifecycle_engine: AsyncEngine,
) -> None:
    """Thumbnail publication uses the same fence as CAS."""
    sessions = async_sessionmaker(lifecycle_engine, expire_on_commit=False)
    key = f"thumbnails/{uuid.uuid4().hex}/upload.webp"
    holder_acquired = asyncio.Event()
    release_holder = asyncio.Event()
    prune_attempt_started = asyncio.Event()
    prune_acquired = asyncio.Event()

    async def hold_thumbnail_publication() -> None:
        async with sessions() as publication:
            await acquire_storage_lifecycle_xact_lock(publication, key)
            holder_acquired.set()
            await release_holder.wait()

    async def acquire_prune_lock() -> None:
        async with sessions() as prune:
            prune_attempt_started.set()
            await acquire_storage_lifecycle_xact_lock(prune, key)
            prune_acquired.set()
            await prune.rollback()

    holder = asyncio.create_task(hold_thumbnail_publication())
    prune: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(holder_acquired.wait(), timeout=5)
        prune = asyncio.create_task(acquire_prune_lock())
        await asyncio.wait_for(prune_attempt_started.wait(), timeout=5)
        await asyncio.sleep(0.2)
        assert not prune_acquired.is_set(), "thumbnail prune lock failed to serialize"
        release_holder.set()
        await asyncio.wait_for(holder, timeout=5)
        await asyncio.wait_for(prune, timeout=5)
        assert prune_acquired.is_set()
    finally:
        release_holder.set()
        if not holder.done():
            await holder
        if prune is not None and not prune.done():
            prune.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await prune


async def test_publication_fails_when_its_connection_drops_while_gc_waits(
    lifecycle_engine: AsyncEngine,
) -> None:
    """The lock and the publication are lost together, so no row names a deleted object."""
    sessions = async_sessionmaker(lifecycle_engine, expire_on_commit=False)
    key = f"cas/lifecycle-{uuid.uuid4().hex}"
    upload_id = f"lifecycle-dropped-{uuid.uuid4().hex}"
    object_store: dict[str, bytes] = {}
    async with sessions() as setup:
        setup.add(Upload(upload_id=upload_id, status="processing", filename="same.pdf"))
        await setup.commit()

    async def collect_orphan() -> None:
        async with sessions() as gc:
            await acquire_storage_lifecycle_xact_lock(gc, key)
            assert not await storage_key_is_live(gc, key)
            object_store.pop(key, None)
            await gc.commit()

    repo = UploadWorkerRepository(WorkerContext(redis=AsyncMock(), db_sessionmaker=sessions))
    gc: asyncio.Task[None] | None = None
    try:
        with pytest.raises(DBAPIError):
            async with sessions() as publication:
                await acquire_storage_lifecycle_xact_lock(publication, key)
                pid = await publication.scalar(text("SELECT pg_backend_pid()"))
                object_store[key] = b"new"
                gc = asyncio.create_task(collect_orphan())
                await asyncio.sleep(0.2)
                assert not gc.done()

                async with sessions() as admin:
                    await admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
                await asyncio.wait_for(gc, timeout=5)
                assert key not in object_store

                await repo.publish_clean_upload(
                    publication,
                    upload_id,
                    sha256="a" * 64,
                    content_sha256="b" * 64,
                    final_key=key,
                    cas_key="upload:cas:dropped",
                    cas_ref_count=1,
                    post_scan_kwargs={"upload_id": upload_id},
                )

        async with sessions() as verify:
            row = (
                await verify.execute(
                    select(Upload.status, Upload.final_key).where(Upload.upload_id == upload_id)
                )
            ).one()
        assert tuple(row) == ("processing", None)
    finally:
        if gc is not None and not gc.done():
            gc.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await gc
        await _delete_lifecycle_test_upload(sessions, upload_id)
