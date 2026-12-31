"""The Alembic revision a backup was made on, and moving the schema to it and back."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.script.revision import RevisionError
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import AsyncSession

_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def _alembic_config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(_MIGRATIONS_DIR))
    return config


async def read_schema_revision(db: AsyncSession) -> str | None:
    """Return the revision of the live schema, or None if Alembic never ran on it."""
    connection = await db.connection()
    return await connection.run_sync(
        lambda sync_connection: MigrationContext.configure(sync_connection).get_current_revision()
    )


def check_restorable_revision(backup_revision: str, live_revision: str | None) -> None:
    """Raise ValueError unless the live schema descends from the backup's schema."""
    script = ScriptDirectory.from_config(_alembic_config())
    try:
        # None would read as "no revision at all", from which nothing descends.
        list(script.iterate_revisions(live_revision or "base", backup_revision))
    except RevisionError as exc:
        raise ValueError(
            f"Backup schema {backup_revision!r} is not an ancestor of the live schema "
            f"{live_revision!r}: restore it with the application version that made it, or newer"
        ) from exc


async def _run_alembic(
    db: AsyncSession, migrate: Callable[[Config, str], None], revision: str
) -> None:
    def run(sync_connection: Connection) -> None:
        config = _alembic_config()
        # env.py migrates on this connection, so a failed restore also undoes the DDL.
        config.attributes["connection"] = sync_connection
        migrate(config, revision)

    connection = await db.connection()
    await connection.run_sync(run)


async def downgrade_schema(db: AsyncSession, revision: str) -> None:
    """Move the schema back to ``revision`` inside the session's transaction."""
    await _run_alembic(db, command.downgrade, revision)


async def upgrade_schema(db: AsyncSession, revision: str) -> None:
    """Move the schema forward to ``revision`` inside the session's transaction."""
    await _run_alembic(db, command.upgrade, revision)
