"""A backup gives back every table on real PostgreSQL, from this schema or an older one.

Each test runs in one transaction that is rolled back, schema changes included.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.services.backup import create_backup_zip, restore_from_zip_path
from app.services.backup.schema_revision import (
    downgrade_schema,
    read_schema_revision,
    upgrade_schema,
)
from app.services.backup.table_io import (
    TABLE_DELETE_ORDER,
    TABLE_INSERT_ORDER,
    TableColumns,
    read_table_columns,
)

pytestmark = pytest.mark.integration

Rows = dict[str, list[dict[str, Any]]]


@pytest_asyncio.fixture
async def db() -> AsyncGenerator[AsyncSession, None]:
    if not settings.database_url.startswith("postgresql"):
        pytest.skip("real PostgreSQL DATABASE_URL is required")
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    async with AsyncSession(engine) as session:
        for table in TABLE_DELETE_ORDER:
            await session.execute(text(f'DELETE FROM "{table}"'))
        yield session
        await session.rollback()
    await engine.dispose()


@pytest.fixture(autouse=True)
def _empty_storage():
    async def nothing(_prefix: str):
        return
        yield

    with (
        patch("app.services.backup.create.list_objects", side_effect=nothing),
        patch("app.services.backup.restore.list_objects", side_effect=nothing),
    ):
        yield


async def _insert(db: AsyncSession, table: str, **values: Any) -> uuid.UUID:
    row_id = uuid.uuid4()
    values = {"id": row_id, **values}
    columns = ", ".join(f'"{name}"' for name in values)
    params = ", ".join(f":{name}" for name in values)
    await db.execute(text(f'INSERT INTO "{table}" ({columns}) VALUES ({params})'), values)
    return row_id


async def _fill(db: AsyncSession) -> None:
    """Insert rows that need care: nested rows, cycles, and text that looks like other types."""
    admin = await _insert(db, "users", email="admin@example.invalid", role="bureau")
    root = await _insert(db, "directories", name="Root", slug="root", type="module")
    child = await _insert(
        db, "directories", name="Child", slug="child", type="folder", parent_id=root
    )
    material = await _insert(
        db, "materials", title="M", slug="m", type="document", directory_id=child, author_id=admin
    )
    await _insert(
        db,
        "materials",
        title="A",
        slug="a",
        type="document",
        directory_id=child,
        parent_material_id=material,
    )
    first = await _insert(db, "pull_requests", title="First", payload="[]", author_id=admin)
    second = await _insert(db, "pull_requests", title="Second", payload="[]", reverts_pr_id=first)
    await db.execute(
        text("UPDATE pull_requests SET reverted_by_pr_id = :second WHERE id = :first"),
        {"first": first, "second": second},
    )
    await _insert(db, "material_versions", material_id=material, version_number=1, pr_id=first)

    thread = await _insert(db, "annotations", material_id=material, body="thread")
    in_thread = {"material_id": material, "thread_id": thread}
    late = await _insert(db, "annotations", body="reply to the reply", **in_thread)
    reply = await _insert(
        db, "annotations", body="2026-12-31T23:59", reply_to_id=thread, **in_thread
    )
    await db.execute(
        text("UPDATE annotations SET reply_to_id = :reply WHERE id = :late"),
        {"reply": reply, "late": late},
    )
    # Rewriting the parent puts it after its reply in the table, thus in the backup.
    await db.execute(text("UPDATE annotations SET page = 1 WHERE id = :id"), {"id": reply})

    for body in ("2026-12-31T23:59", "0123456789abcdef0123456789abcdef", "null"):
        await _insert(
            db, "comments", target_type="material", target_id=material, body=body, author_id=admin
        )
    await _insert(db, "uploads", upload_id="u", filename="f.pdf", size_bytes=2**40, status="clean")


async def _read(db: AsyncSession, columns: TableColumns) -> Rows:
    rows: Rows = {}
    for table in TABLE_INSERT_ORDER:
        if table in columns:
            names = ", ".join(f'"{name}"' for name in sorted(columns[table]))
            result = await db.execute(text(f'SELECT {names} FROM "{table}"'))
            rows[table] = sorted((dict(row._mapping) for row in result), key=str)
    return rows


async def test_backup_gives_back_every_table(db: AsyncSession, tmp_path: Path) -> None:
    await _fill(db)
    columns = await read_table_columns(db)
    before = await _read(db, columns)

    await create_backup_zip(db, tmp_path / "backup.zip")
    await db.execute(text("UPDATE comments SET body = 'changed after the backup'"))
    await restore_from_zip_path(db, tmp_path / "backup.zip")

    after = await _read(db, columns)
    assert after == before


@pytest.mark.parametrize("revision", ["drop_text_thumbnails", "add_outbox_jobs", "squashed"])
@pytest.mark.parametrize("recorded", [True, False])
async def test_backup_from_an_older_schema_is_migrated(
    db: AsyncSession, tmp_path: Path, revision: str, recorded: bool
) -> None:
    head = await read_schema_revision(db)
    assert head is not None
    head_columns = await read_table_columns(db)

    await downgrade_schema(db, revision)
    old_columns = await read_table_columns(db)
    await _fill(db)
    before = await _read(db, old_columns)
    with (
        patch(
            "app.services.backup.create.TABLE_INSERT_ORDER",
            [table for table in TABLE_INSERT_ORDER if table in old_columns],
        ),
        patch(
            "app.services.backup.create.read_schema_revision",
            return_value=revision if recorded else None,
        ),
    ):
        # Rolling back closes the cursors of the dump, which would block the migrations.
        savepoint = await db.begin_nested()
        await create_backup_zip(db, tmp_path / "backup.zip")
        await savepoint.rollback()
    for table in reversed([*before]):
        await db.execute(text(f'DELETE FROM "{table}"'))
    await upgrade_schema(db, head)

    if not recorded:
        with pytest.raises(ValueError, match="--schema-revision"):
            async with db.begin_nested():
                await restore_from_zip_path(db, tmp_path / "backup.zip")
    await restore_from_zip_path(
        db, tmp_path / "backup.zip", schema_revision=None if recorded else revision
    )

    assert await read_schema_revision(db) == head
    assert await read_table_columns(db) == head_columns
    shared = {
        table: {name: False for name in names if name in head_columns.get(table, {})}
        for table, names in old_columns.items()
        if table in head_columns
    }
    after = await _read(db, shared)
    for table, rows in before.items():
        kept = sorted(({k: r[k] for k in sorted(shared[table])} for r in rows), key=str)
        assert after[table] == kept, table
    if "installation_state" not in old_columns:
        assert await db.scalar(text("SELECT count(*) FROM installation_state")) == 1


async def test_backup_from_a_newer_schema_is_refused_before_any_change(
    db: AsyncSession, tmp_path: Path
) -> None:
    await _fill(db)
    with patch(
        "app.services.backup.create.read_schema_revision", return_value="revision_from_the_future"
    ):
        await create_backup_zip(db, tmp_path / "backup.zip")

    with pytest.raises(ValueError, match="not an ancestor"):
        await restore_from_zip_path(db, tmp_path / "backup.zip")

    assert await db.scalar(text("SELECT count(*) FROM comments")) == 3
