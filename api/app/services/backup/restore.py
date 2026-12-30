"""Replaces the database and storage from a backup, restoring storage if it fails."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database.post_commit import register_transaction_callbacks
from app.core.security.async_utils import shielded_await
from app.core.storage.facade import (
    copy_object,
    delete_object,
    list_objects,
    upload_file,
    upload_file_multipart,
)
from app.services.backup.archive_validation import validate_backup_archive
from app.services.backup.limits import BACKUP_MAX_OBJECTS, BACKUP_PREFIXES
from app.services.backup.table_io import TABLE_DELETE_ORDER, TABLE_INSERT_ORDER, restore_table

logger = logging.getLogger(__name__)

# Multipart threshold for restore uploads — objects larger than this are streamed
# via upload_file_multipart rather than buffered in RAM.
_RESTORE_MULTIPART_THRESHOLD = 5 * 1024 * 1024  # 5 MiB


async def restore_from_zip_path(db: AsyncSession, zip_path: Path) -> dict[str, Any]:
    """Full-replacement restore from a local ZIP file. Returns the manifest.

    Supports both v1.0 and v2.0 backup archives.  v1 archives lack the
    ``s3_metadata.json`` sidecar; objects are restored with safe defaults
    (``application/octet-stream``, no encoding override).

    S3 objects above 5 MiB are restored via multipart upload to avoid buffering
    the entire object in RAM.
    """

    manifest, db_data, s3_entry_names, s3_metadata = await asyncio.to_thread(
        validate_backup_archive, zip_path
    )

    version = manifest.get("version", "1.0")
    if version not in ("1.0", "2.0"):
        raise ValueError(f"Incompatible backup version {version!r} (supported: '1.0', '2.0')")
    if version == "1.0":
        logger.warning(
            "Restoring a v1.0 backup: S3 object metadata (Content-Type, Content-Encoding, "
            "Content-Disposition) will use safe defaults. Re-backup after restore to capture "
            "full metadata."
        )

    # Wipe existing DB rows (reverse FK order)
    for tbl in TABLE_DELETE_ORDER:
        # Never continue from a partial wipe. PostgreSQL also marks the entire
        # transaction failed after a statement error, so "skip and continue"
        # cannot provide compatibility and only hides destructive failures.
        await db.execute(text(f'DELETE FROM "{tbl}"'))

    # Restore DB rows (forward FK order)
    for tbl in TABLE_INSERT_ORDER:
        await restore_table(db, tbl, db_data.get(tbl, []))

    await db.flush()

    # Snapshot every managed object before changing storage. S3 has no
    # multi-object transaction, so these server-side copies are the rollback
    # journal for upload/delete failures during full replacement.
    existing_keys: list[str] = []
    for prefix in BACKUP_PREFIXES:
        async for obj in list_objects(prefix):
            existing_keys.append(obj["Key"])
            if len(existing_keys) > BACKUP_MAX_OBJECTS:
                raise RuntimeError("Restore target exceeds the storage object-count limit")
    existing_keys = sorted(set(existing_keys))

    rollback_prefix = f"restore-rollback/{uuid.uuid4()}/"
    rollback_keys = {key: f"{rollback_prefix}{index}" for index, key in enumerate(existing_keys)}
    restored_keys: set[str] = set()
    attempted_keys: set[str] = set()
    rollback_completed = False
    snapshot_cleaned = False

    async def _cleanup_rollback_objects(keys: list[str]) -> None:
        cleanup_errors: list[Exception] = []
        for rollback_key in keys:
            try:
                await delete_object(rollback_key)
            except Exception as exc:
                cleanup_errors.append(exc)
                logger.exception("Restore: failed to clean rollback object %r", rollback_key)
        if cleanup_errors:
            raise RuntimeError(
                "Restore rollback snapshot cleanup was incomplete"
            ) from cleanup_errors[0]

    async def _cleanup_rollback_snapshot() -> None:
        nonlocal snapshot_cleaned
        if snapshot_cleaned:
            return
        await _cleanup_rollback_objects(list(rollback_keys.values()))
        snapshot_cleaned = True

    async def _rollback_storage() -> None:
        nonlocal rollback_completed
        if rollback_completed:
            return
        rollback_errors: list[Exception] = []
        for key, rollback_key in rollback_keys.items():
            try:
                await copy_object(rollback_key, key)
            except Exception as exc:
                rollback_errors.append(exc)
                logger.exception("Restore: failed to roll back object %r", key)
        for new_key in attempted_keys - set(existing_keys):
            try:
                await delete_object(new_key)
            except Exception as exc:
                rollback_errors.append(exc)
                logger.exception("Restore: failed to remove newly restored object %r", new_key)
        if rollback_errors:
            raise RuntimeError(
                f"Storage rollback was incomplete; rollback data remains under {rollback_prefix!r}"
            ) from rollback_errors[0]
        await _cleanup_rollback_snapshot()
        rollback_completed = True

    captured_rollback_keys: list[str] = []
    try:
        for key, rollback_key in rollback_keys.items():
            await copy_object(key, rollback_key)
            captured_rollback_keys.append(rollback_key)
    except BaseException:
        await shielded_await(
            _cleanup_rollback_objects(captured_rollback_keys),
            description="incomplete restore snapshot cleanup",
        )
        raise

    managed_transaction = register_transaction_callbacks(
        db,
        on_rollback=_rollback_storage,
        on_commit=_cleanup_rollback_snapshot,
    )

    # Restore S3 objects.  Objects ≥ 5 MiB are streamed via a temp file to
    # avoid loading the full object in RAM.

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)

            for index, entry_name in enumerate(s3_entry_names):
                key = entry_name[3:]  # strip leading "s3/"
                meta = s3_metadata.get(key, {})

                content_type: str = meta.get("content_type") or "application/octet-stream"
                content_encoding: str | None = meta.get("content_encoding")
                content_disposition: str | None = meta.get("content_disposition") or "attachment"

                def _extract_entry(
                    name: str = entry_name, dest: Path = tmp / f"object_{index}"
                ) -> tuple[Path, int]:
                    with zipfile.ZipFile(zip_path, "r") as zf:
                        info = zf.getinfo(name)
                        file_size = info.file_size
                        with zf.open(name) as src, open(dest, "wb") as dst:
                            while chunk := src.read(64 * 1024):
                                dst.write(chunk)
                    return dest, file_size

                local_path, file_size = await asyncio.to_thread(_extract_entry)

                try:
                    # Record before I/O so a lost-success response for a new key
                    # is still removed during rollback.
                    attempted_keys.add(key)
                    if file_size >= _RESTORE_MULTIPART_THRESHOLD:
                        await upload_file_multipart(
                            local_path,
                            key,
                            content_type=content_type,
                            content_encoding=content_encoding,
                            content_disposition=content_disposition,
                        )
                    else:
                        data = await asyncio.to_thread(local_path.read_bytes)
                        await upload_file(
                            data,
                            key,
                            content_type=content_type,
                            content_encoding=content_encoding,
                            content_disposition=content_disposition,
                        )
                    restored_keys.add(key)
                finally:
                    local_path.unlink(missing_ok=True)

        for stale_key in set(existing_keys) - restored_keys:
            await delete_object(stale_key)
    except BaseException:
        await shielded_await(
            _rollback_storage(),
            description="restore storage compensation",
        )
        raise

    if not managed_transaction:
        await _cleanup_rollback_snapshot()

    return manifest
