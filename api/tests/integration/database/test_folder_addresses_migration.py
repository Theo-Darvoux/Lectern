"""The migration that renames the documents hidden by a folder of the same address."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.services.backup.schema_revision import downgrade_schema, upgrade_schema

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def db() -> AsyncGenerator[AsyncSession, None]:
    if not settings.database_url.startswith("postgresql"):
        pytest.skip("real PostgreSQL DATABASE_URL is required")
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    async with AsyncSession(engine) as session:
        yield session
        await session.rollback()
    await engine.dispose()


async def _directory(
    db: AsyncSession, slug: str, parent_id: uuid.UUID | None = None, *, deleted: bool = False
) -> uuid.UUID:
    row_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO directories (id, name, slug, type, parent_id, deleted_at)"
            " VALUES (:id, 'n', :slug, 'folder', :parent, CASE WHEN :deleted THEN now() END)"
        ),
        {"id": row_id, "slug": slug, "parent": parent_id, "deleted": deleted},
    )
    return row_id


async def _material(
    db: AsyncSession,
    slug: str,
    directory_id: uuid.UUID | None,
    parent_id: uuid.UUID | None = None,
    *,
    deleted: bool = False,
) -> uuid.UUID:
    row_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO materials"
            " (id, title, slug, type, directory_id, parent_material_id, deleted_at)"
            " VALUES (:id, 't', :slug, 'document', :directory, :parent,"
            " CASE WHEN :deleted THEN now() END)"
        ),
        {
            "id": row_id,
            "slug": slug,
            "directory": directory_id,
            "parent": parent_id,
            "deleted": deleted,
        },
    )
    return row_id


async def test_hidden_documents_get_their_own_address(db: AsyncSession) -> None:
    await downgrade_schema(db, "attachments_follow_document")
    root = f"root-{uuid.uuid4().hex[:8]}"

    parent = await _directory(db, root)
    await _directory(db, "course", parent)
    await _directory(db, "course-3", parent)
    await _directory(db, "gone", parent, deleted=True)
    hidden_at_root = await _material(db, root, None)
    hidden = await _material(db, "course", parent)
    neighbour = await _material(db, "course-2", parent)
    reachable = await _material(db, "gone", parent)
    both_deleted = await _material(db, "gone", parent, deleted=True)
    attachment = await _material(db, "course", parent, neighbour, deleted=True)

    await upgrade_schema(db, "documents_leave_folder_addresses")

    rows = await db.execute(text("SELECT id, slug FROM materials"))
    slugs = {row.id: row.slug for row in rows}
    assert slugs[hidden_at_root] == f"{root}-2"
    assert slugs[hidden] == "course-4"
    assert slugs[neighbour] == "course-2"
    assert slugs[reachable] == "gone"
    assert slugs[both_deleted] == "gone-2"
    assert slugs[attachment] == "course"
