"""The storage quota sums each stored object once, on real PostgreSQL."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.storage.capacity import get_storage_usage
from app.models.cas_staging_claim import CasStagingClaim
from app.models.material import Material, MaterialVersion
from app.models.upload import Upload
from app.models.user import User, UserRole

DATABASE_URL = os.environ.get("REVERT_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DATABASE_URL, reason="REVERT_TEST_DATABASE_URL is not configured"),
]

NOW = datetime.now(UTC)
LONG_AGO = NOW - timedelta(days=30)


@pytest_asyncio.fixture
async def db() -> AsyncGenerator[AsyncSession, None]:
    """Hide the rows of other modules in a transaction that is always rolled back."""
    assert DATABASE_URL is not None
    engine = create_async_engine(DATABASE_URL)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        for model in (MaterialVersion, Upload, CasStagingClaim):
            await session.execute(delete(model))
        yield session
        await session.rollback()
    await engine.dispose()


async def _add_versions(db: AsyncSession, *versions: MaterialVersion) -> None:
    material = Material(title="Usage", slug=f"usage-{uuid.uuid4().hex}", type="document")
    db.add(material)
    await db.flush()
    for number, version in enumerate(versions, start=1):
        version.material_id = material.id
        version.version_number = number
    db.add_all(versions)
    await db.flush()


def _upload(final_key: str | None, size_bytes: int | None, **values: object) -> Upload:
    return Upload(
        upload_id=uuid.uuid4().hex,
        filename="usage.pdf",
        status="clean",
        final_key=final_key,
        size_bytes=size_bytes,
        **values,
    )


async def _add_claims(db: AsyncSession, *claims: tuple[str, int | None, datetime]) -> None:
    user = User(email=f"usage-{uuid.uuid4()}@example.invalid", role=UserRole.STUDENT)
    db.add(user)
    await db.flush()
    db.add_all(
        CasStagingClaim(
            user_id=user.id,
            file_key=file_key,
            sha256="0" * 64,
            size_bytes=size_bytes,
            expires_at=expires_at,
        )
        for file_key, size_bytes, expires_at in claims
    )
    await db.flush()


@pytest.mark.asyncio
async def test_empty_database_uses_no_storage(db: AsyncSession) -> None:
    assert await get_storage_usage(db) == 0


@pytest.mark.asyncio
async def test_key_shared_by_versions_uploads_and_claims_counts_once(db: AsyncSession) -> None:
    await _add_versions(
        db,
        MaterialVersion(file_key="cas/shared", file_size=100),
        MaterialVersion(file_key="cas/shared", file_size=100),
        MaterialVersion(file_key="cas/other", file_size=7),
    )
    db.add_all(_upload("cas/shared", 100, cas_ref_count=1) for _ in range(2))
    await _add_claims(db, ("cas/shared", 100, NOW + timedelta(hours=1)))

    assert await get_storage_usage(db) == 107


@pytest.mark.asyncio
async def test_soft_deleted_versions_still_count(db: AsyncSession) -> None:
    await _add_versions(
        db,
        MaterialVersion(file_key="cas/live", file_size=1),
        MaterialVersion(file_key="cas/deleted", file_size=20, deleted_at=NOW),
    )

    # The global soft-delete filter is active, so only include_deleted explains the 20 bytes.
    visible = await db.scalars(select(MaterialVersion.file_key))
    assert visible.all() == ["cas/live"]
    assert await get_storage_usage(db) == 21


@pytest.mark.asyncio
async def test_only_uploads_that_hold_a_cas_object_count(db: AsyncSession) -> None:
    db.add_all(
        [
            _upload("cas/referenced", 1, cas_ref_count=1, updated_at=LONG_AGO),
            _upload("cas/recent", 20, cas_ref_count=0, updated_at=NOW),
            _upload("cas/released", 300, cas_ref_count=0, updated_at=LONG_AGO),
            _upload("uploads/staging", 4000, cas_ref_count=1),
            _upload(None, 50000, cas_ref_count=1),
        ]
    )
    await db.flush()

    assert await get_storage_usage(db) == 21


@pytest.mark.asyncio
async def test_expired_claims_count_until_cleanup_removes_them(db: AsyncSession) -> None:
    await _add_claims(
        db,
        ("cas/pending", 1, NOW + timedelta(hours=1)),
        ("cas/expired", 20, LONG_AGO),
    )

    assert await get_storage_usage(db) == 21


@pytest.mark.asyncio
async def test_null_sizes_do_not_hide_known_sizes(db: AsyncSession) -> None:
    await _add_versions(
        db,
        MaterialVersion(file_key="cas/partly-known", file_size=None),
        MaterialVersion(file_key="cas/unknown", file_size=None),
        MaterialVersion(file_key=None, file_size=300),
    )
    await _add_claims(db, ("cas/unknown", None, NOW))
    assert await get_storage_usage(db) == 0

    db.add(_upload("cas/partly-known", 20, cas_ref_count=1))
    await db.flush()
    assert await get_storage_usage(db) == 20
