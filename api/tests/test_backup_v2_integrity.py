"""v2 backup integrity: an incomplete or incoherent archive must be refused BEFORE any
DELETE, so a restore can never wipe rows the archive does not carry back.

Compatibility deliberately preserved:
  - v1 archives keep the historical lenient reading (old schemas may lack newer tables);
  - a v2 archive may omit installation_state (pre-marker backups): the restore
    bootstraps the marker instead;
  - db_row_counts is only checked when present, so older v2 archives without the
    field (or with an empty one) still restore.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.outbox import OutboxJob
from app.services.backup import BACKUP_PREFIXES, BACKUP_VERSION, restore_from_zip_path
from app.services.backup.table_io import TABLE_INSERT_ORDER


def _make_v2_zip(
    tmp_path: Path,
    *,
    omit_tables: set[str] | None = None,
    table_rows: dict[str, list[dict[str, Any]]] | None = None,
    db_row_counts: dict[str, Any] | None = None,
) -> Path:
    dest = tmp_path / "backup.zip"
    omit = omit_tables or set()
    rows_by_table = table_rows or {}
    manifest = {
        "version": BACKUP_VERSION,
        "created_at": "2026-06-05T00:00:00+00:00",
        "tables": TABLE_INSERT_ORDER,
        "s3_prefixes": list(BACKUP_PREFIXES),
        "s3_object_count": 0,
        "s3_objects": {},
        "db_row_counts": db_row_counts if db_row_counts is not None else {},
    }
    with zipfile.ZipFile(dest, "w", allowZip64=True) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("s3_metadata.json", "{}")
        for tbl in TABLE_INSERT_ORDER:
            if tbl in omit:
                continue
            zf.writestr(f"db/{tbl}.json", json.dumps(rows_by_table.get(tbl, [])))
    return dest


async def _empty_gen(*_a: Any, **_kw: Any) -> Any:
    if False:
        yield


def _patched_storage() -> Any:
    return (
        patch("app.services.backup.restore.list_objects", side_effect=lambda p: _empty_gen()),
        patch("app.services.backup.restore.delete_object", new_callable=AsyncMock),
        patch("app.services.backup.restore.upload_file", new_callable=AsyncMock),
    )


async def _outbox_count(db: AsyncSession) -> int:
    return await db.scalar(select(func.count()).select_from(OutboxJob)) or 0


@pytest.mark.asyncio
async def test_v2_restore_refuses_archive_missing_a_declared_table_before_any_delete(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """Proven data-loss case: a v2 archive without db/outbox_jobs.json used to be
    accepted; the restore DELETEd outbox_jobs and re-inserted nothing (1 -> 0)."""
    job = OutboxJob(job_name="process_upload", args=["user-1"], attempts=0)
    db_session.add(job)
    await db_session.commit()
    job_id = job.id
    assert await _outbox_count(db_session) == 1

    zip_path = _make_v2_zip(tmp_path, omit_tables={"outbox_jobs"})
    list_patch, delete_patch, upload_patch = _patched_storage()
    with list_patch, delete_patch as delete_mock, upload_patch:
        with pytest.raises(ValueError, match="missing declared tables"):
            await restore_from_zip_path(db_session, zip_path)

    # Refused before anything destructive: no storage delete, row still present.
    delete_mock.assert_not_awaited()
    assert await _outbox_count(db_session) == 1
    assert await db_session.get(OutboxJob, job_id) is not None


@pytest.mark.asyncio
async def test_v2_restore_refuses_incoherent_row_counts_before_any_delete(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """A v2 archive whose db_row_counts contradict its table payloads must be
    refused before the restore DELETEs anything."""
    job = OutboxJob(job_name="process_upload", args=["user-1"], attempts=0)
    db_session.add(job)
    await db_session.commit()
    assert await _outbox_count(db_session) == 1

    zip_path = _make_v2_zip(
        tmp_path,
        table_rows={"outbox_jobs": [{"id": "archived-row"}]},
        db_row_counts={"outbox_jobs": 3},
    )
    list_patch, delete_patch, upload_patch = _patched_storage()
    with list_patch, delete_patch as delete_mock, upload_patch:
        with pytest.raises(ValueError, match="row count does not match"):
            await restore_from_zip_path(db_session, zip_path)

    delete_mock.assert_not_awaited()
    assert await _outbox_count(db_session) == 1


@pytest.mark.asyncio
async def test_v2_restore_accepts_coherent_row_counts_and_still_replaces_data(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """Positive control: coherent counts are accepted, and the restore really runs
    (the pre-existing row is wiped) — unlike the refusal cases above."""
    job = OutboxJob(job_name="process_upload", args=["user-1"], attempts=0)
    db_session.add(job)
    await db_session.commit()
    assert await _outbox_count(db_session) == 1

    zip_path = _make_v2_zip(
        tmp_path,
        db_row_counts=dict.fromkeys(TABLE_INSERT_ORDER, 0),
    )
    list_patch, delete_patch, upload_patch = _patched_storage()
    with list_patch, delete_patch, upload_patch:
        manifest = await restore_from_zip_path(db_session, zip_path)

    assert manifest["version"] == BACKUP_VERSION
    assert await _outbox_count(db_session) == 0


@pytest.mark.asyncio
async def test_v2_restore_still_accepts_archive_without_installation_state(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """Documented compatibility: pre-marker backups omit installation_state."""
    zip_path = _make_v2_zip(tmp_path, omit_tables={"installation_state"})
    list_patch, delete_patch, upload_patch = _patched_storage()
    with list_patch, delete_patch, upload_patch:
        manifest = await restore_from_zip_path(db_session, zip_path)

    assert manifest["version"] == BACKUP_VERSION
