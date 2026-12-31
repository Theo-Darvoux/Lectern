"""The migration that puts attachments in the directory of their document."""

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


async def test_misplaced_attachments_join_their_document(db: AsyncSession) -> None:
    await downgrade_schema(db, "drop_upload_webhook_url")
    suffix = uuid.uuid4().hex[:8]

    async def directory(name: str) -> uuid.UUID:
        row_id = uuid.uuid4()
        await db.execute(
            text("INSERT INTO directories (id, name, slug, type) VALUES (:id, :n, :n, 'folder')"),
            {"id": row_id, "n": f"{name}-{suffix}"},
        )
        return row_id

    async def material(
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

    old, new = await directory("old"), await directory("new")
    document = await material("course", new)
    at_root = await material(f"root-{suffix}", None)
    left_behind = await material("annex", old, document)
    deleted = await material("annex", old, document, deleted=True)
    without_directory = await material(f"loose-{suffix}", None, document)
    in_place = await material("fine", new, document)
    to_root = await material(f"up-{suffix}", old, at_root)

    await upgrade_schema(db, "attachments_follow_document")

    rows = await db.execute(text("SELECT id, directory_id, slug FROM materials"))
    placed = {row.id: (row.directory_id, row.slug) for row in rows}
    assert placed[document] == (new, "course")
    assert {placed[left_behind], placed[deleted]} == {(new, "annex"), (new, "annex-2")}
    assert placed[without_directory] == (new, f"loose-{suffix}")
    assert placed[in_place] == (new, "fine")
    assert placed[to_root] == (None, f"up-{suffix}")
