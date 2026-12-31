"""Which tables a backup holds, and how one table is serialised, dumped and restored."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, DateTime, inspect, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.backup.limits import BACKUP_MAX_TABLE_ROWS, BACKUP_TABLE_MAX_BYTES

# All application tables in FK-safe insertion order.
# Rules:
#   • parent tables precede child tables
#   • self-referential tables come after all their non-self dependencies
#   • junction/audit tables that depend on two parents come last among those parents
TABLE_INSERT_ORDER = [
    # ── no FK dependencies ───────────────────────────────────────────────────
    "installation_state",
    "users",
    "tags",
    "allowed_domains",
    "dead_letter_jobs",
    "outbox_jobs",
    "scheduled_job_runs",
    # ── depend only on users / tags ──────────────────────────────────────────
    "directories",  # self-ref: parent_id → topological sort on restore
    "notifications",  # FK: users
    "uploads",  # FK: none (standalone tracking table)
    "cas_staging_claims",  # FK: users
    "collections",  # FK: users
    # ── depend on directories (and optionally users) ─────────────────────────
    "materials",  # FK: directories, users; self-ref: parent_material_id
    "directory_tags",  # FK: directories, tags
    "directory_likes",  # FK: users, directories
    "directory_favourites",  # FK: users, directories
    # ── depend on materials ──────────────────────────────────────────────────
    "pull_requests",  # FK: materials; self-ref: reverts_pr_id / reverted_by_pr_id
    "material_tags",  # FK: materials, tags
    "material_likes",  # FK: users, materials
    "material_favourites",  # FK: users, materials
    "collection_items",  # FK: collections + exactly one material/directory target
    "featured_items",  # FK: materials, directories, users
    "flags",  # FK: users (target_id is a polymorphic UUID, no FK constraint)
    "view_history",  # FK: users, materials
    "download_audit",  # FK: users, materials
    "comments",  # FK: users (standalone threaded comments, no material FK)
    # ── depend on materials + pull_requests ──────────────────────────────────
    "material_versions",  # FK: materials, pull_requests
    # ── depend on materials + material_versions ──────────────────────────────
    "annotations",  # FK: materials, material_versions, users; self-ref: parent_id / thread_root_id
    # ── depend on pull_requests + material_versions ──────────────────────────
    "pr_file_claims",  # FK: pull_requests, material_versions
    "pr_comments",  # FK: pull_requests; self-ref: parent_id
]
TABLE_DELETE_ORDER = list(reversed(TABLE_INSERT_ORDER))

# Self-referential FKs that require topological sort on restore:
#   table → (fk_column, pk_column)
_SELF_REF_FK: dict[str, tuple[str, str]] = {
    "directories": ("parent_id", "id"),
    "materials": ("parent_material_id", "id"),
    "annotations": ("thread_id", "id"),  # thread_id → self-referential thread root
    "pr_comments": ("parent_id", "id"),
}

# Self-references the sort above cannot order (a second one, or a cycle): inserted
# as NULL, then set once every row of the table exists.
_DEFERRED_SELF_REFS: dict[str, tuple[str, ...]] = {
    "pull_requests": ("reverts_pr_id", "reverted_by_pr_id"),
    "annotations": ("reply_to_id",),
}

# Column name → whether it holds a timestamp, for each table of the live schema.
TableColumns = dict[str, dict[str, bool]]


async def read_table_columns(db: AsyncSession) -> TableColumns:
    """Read the columns from the database: during a restore, its schema can be older
    than the models."""

    def read(connection: Connection) -> TableColumns:
        inspector = inspect(connection)
        return {
            table: {
                column["name"]: isinstance(column["type"], DateTime)
                for column in inspector.get_columns(table)
            }
            for table in inspector.get_table_names()
        }

    return await (await db.connection()).run_sync(read)


def _serialize_value(v: Any) -> Any:
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, datetime):
        return v.isoformat()
    return v


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    return {k: _serialize_value(v) for k, v in row.items()}


def _deserialize_row(
    table_name: str, row: dict[str, Any], columns: dict[str, bool]
) -> dict[str, Any]:
    """Convert the ISO strings of timestamp columns, and only those, to datetime.

    UUID strings stay strings: both SQLite and asyncpg accept them.
    """
    unknown = row.keys() - columns.keys()
    if unknown:
        raise ValueError(
            f"Backup table {table_name!r} has columns the database does not: {sorted(unknown)}. "
            "The backup was made on another schema: pass its Alembic revision with "
            "--schema-revision"
        )
    return {
        k: datetime.fromisoformat(v) if columns[k] and isinstance(v, str) else v
        for k, v in row.items()
    }


async def dump_table_to_path(
    db: AsyncSession,
    table_name: str,
    destination: Path,
) -> tuple[int, int]:
    """Stream one table to a JSON array without retaining its rows in memory."""
    result = await db.stream(text(f'SELECT * FROM "{table_name}"'))  # noqa: S608
    row_count = 0
    encoded_bytes = 2
    with destination.open("wb") as output:
        output.write(b"[")
        async for row in result:
            encoded = json.dumps(
                _serialize_row(dict(row._mapping)),
                separators=(",", ":"),
            ).encode()
            row_count += 1
            encoded_bytes += len(encoded) + (1 if row_count > 1 else 0)
            if row_count > BACKUP_MAX_TABLE_ROWS:
                raise RuntimeError(f"Backup table {table_name!r} exceeds the row-count limit")
            if encoded_bytes > BACKUP_TABLE_MAX_BYTES:
                raise RuntimeError(f"Backup table {table_name!r} exceeds the serialized size limit")
            if row_count > 1:
                output.write(b",")
            output.write(encoded)
        output.write(b"]")
    return row_count, encoded_bytes


def _topological_sort(rows: list[dict[str, Any]], pk_col: str, fk_col: str) -> list[dict[str, Any]]:
    """Sort rows so parents precede children (handles self-referential FKs)."""
    by_id: dict[str, dict[str, Any]] = {str(r[pk_col]): r for r in rows}
    visited: set[str] = set()
    result: list[dict[str, Any]] = []

    def visit(row_id: str) -> None:
        if row_id in visited:
            return
        visited.add(row_id)
        row = by_id.get(row_id)
        if row is None:
            return
        parent_id = row.get(fk_col)
        if parent_id is not None and str(parent_id) in by_id:
            visit(str(parent_id))
        result.append(row)

    for row in rows:
        visit(str(row[pk_col]))
    return result


def _coerce_for_insert(v: Any) -> Any:
    """Ensure value is bindable by both SQLite and asyncpg.

    dict/list → JSON string (SQLite stores as TEXT; PostgreSQL casts TEXT→JSONB implicitly).
    All other types pass through unchanged.
    """
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return v


def _build_insert(table_name: str, row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return (sql_text, params_dict) for a single-row INSERT."""
    cols = ", ".join(f'"{k}"' for k in row)
    # Prefix param names with "p_" to avoid collisions with SQL reserved words.
    param_map = {k: f"p_{k}" for k in row}
    placeholders = ", ".join(f":{param_map[k]}" for k in row)
    params = {param_map[k]: _coerce_for_insert(v) for k, v in row.items()}
    return f'INSERT INTO "{table_name}" ({cols}) VALUES ({placeholders})', params


async def restore_table(
    db: AsyncSession, table_name: str, rows: list[dict[str, Any]], columns: dict[str, bool]
) -> None:
    rows = [_deserialize_row(table_name, row, columns) for row in rows]

    if table_name in _SELF_REF_FK:
        fk_col, pk_col = _SELF_REF_FK[table_name]
        rows = _topological_sort(rows, pk_col, fk_col)

    deferred_cols = _DEFERRED_SELF_REFS.get(table_name, ())
    deferred: list[tuple[str, dict[str, Any]]] = []
    for row in rows:
        refs = {c: row[c] for c in deferred_cols if row.get(c) is not None}
        if refs:
            deferred.append((row["id"], refs))
            row = {**row, **dict.fromkeys(refs)}
        sql, params = _build_insert(table_name, row)
        await db.execute(text(sql), params)

    for row_id, refs in deferred:
        set_clause = ", ".join(f'"{c}" = :p_{c}' for c in refs)
        await db.execute(
            text(f'UPDATE "{table_name}" SET {set_clause} WHERE "id" = :p_id'),  # noqa: S608
            {"p_id": row_id, **{f"p_{c}": v for c, v in refs.items()}},
        )
