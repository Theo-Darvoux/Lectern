"""Writes a lossless backup ZIP of the database and the managed storage prefixes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.storage.facade import download_file_raw, get_object_headers, list_objects
from app.services.backup.archive_validation import validate_backup_archive
from app.services.backup.limits import (
    BACKUP_DATABASE_MAX_BYTES,
    BACKUP_MAX_OBJECTS,
    BACKUP_MAX_TOTAL_ROWS,
    BACKUP_PREFIXES,
    BACKUP_VERSION,
)
from app.services.backup.schema_revision import read_schema_revision
from app.services.backup.table_io import TABLE_INSERT_ORDER, dump_table_to_path


async def create_backup_zip(db: AsyncSession, dest_path: Path) -> dict[str, Any]:
    """Create a lossless backup ZIP at dest_path. Returns the manifest dict.

    S3 objects are downloaded via :func:`download_file_raw` so gzip-encoded
    objects are stored as-is (no silent decompression).  Per-object metadata
    (ContentType, ContentEncoding, ContentDisposition, CacheControl) is written
    to ``s3_metadata.json`` inside the ZIP so restore can reproduce the exact
    HTTP headers.

    The archive goes through the checks of a restore before it is returned: a backup
    that cannot be restored must fail here.
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        table_paths: dict[str, Path] = {}
        table_row_counts: dict[str, int] = {}
        total_rows = 0
        total_database_bytes = 0
        for index, table_name in enumerate(TABLE_INSERT_ORDER):
            # A backup that silently omits a table is not a backup. Production
            # startup already requires current migrations, so fail closed here.
            table_path = tmp / f"table_{index}.json"
            row_count, encoded_bytes = await dump_table_to_path(db, table_name, table_path)
            table_paths[table_name] = table_path
            table_row_counts[table_name] = row_count
            total_rows += row_count
            total_database_bytes += encoded_bytes
            if total_rows > BACKUP_MAX_TOTAL_ROWS:
                raise RuntimeError("Backup exceeds the total database row-count limit")
            if total_database_bytes > BACKUP_DATABASE_MAX_BYTES:
                raise RuntimeError("Backup database snapshot exceeds its size limit")

        s3_keys: list[str] = []
        for prefix in BACKUP_PREFIXES:
            async for obj in list_objects(prefix):
                s3_keys.append(obj["Key"])
                if len(s3_keys) > BACKUP_MAX_OBJECTS:
                    raise RuntimeError("Backup exceeds the storage object-count limit")
        s3_keys = sorted(set(s3_keys))

        # Collect per-object metadata and raw bytes concurrently.
        _sem = asyncio.Semaphore(10)

        async def _fetch_one(
            key: str, local: Path
        ) -> tuple[dict[str, str | None], dict[str, str | int]]:
            async with _sem:
                await download_file_raw(key, local)
                metadata = await get_object_headers(key)

                def _integrity() -> dict[str, str | int]:
                    digest = hashlib.sha256()
                    size = 0
                    with open(local, "rb") as source:
                        while chunk := source.read(1024 * 1024):
                            size += len(chunk)
                            digest.update(chunk)
                    return {"size": size, "sha256": digest.hexdigest()}

                return metadata, await asyncio.to_thread(_integrity)

        manifest: dict[str, Any] = {
            "version": BACKUP_VERSION,
            "created_at": datetime.now(UTC).isoformat(),
            "schema_revision": await read_schema_revision(db),
            "tables": TABLE_INSERT_ORDER,
            "s3_prefixes": list(BACKUP_PREFIXES),
            "s3_object_count": len(s3_keys),
            "db_row_counts": table_row_counts,
        }

        # Download all objects and their metadata.
        s3_local: dict[str, Path] = {}
        for index, key in enumerate(s3_keys):
            # Storage keys are not filesystem paths. An ordinal prevents both
            # traversal and collisions such as ``a/b`` versus ``a__b``.
            local = tmp / f"object_{index}"
            s3_local[key] = local

        s3_metadata: dict[str, dict[str, str | None]] = {}
        s3_integrity: dict[str, dict[str, str | int]] = {}
        # Bound both active downloads and task objects. Creating one task per
        # object defeats the semaphore for buckets with millions of keys.
        batch_size = 10
        for offset in range(0, len(s3_keys), batch_size):
            batch_keys = s3_keys[offset : offset + batch_size]
            results = await asyncio.gather(
                *(_fetch_one(key, s3_local[key]) for key in batch_keys),
                return_exceptions=True,
            )
            for key, result in zip(batch_keys, results, strict=True):
                if isinstance(result, BaseException):
                    raise RuntimeError(f"Backup could not capture object {key!r}") from result
                s3_metadata[key], s3_integrity[key] = result
        manifest["s3_objects"] = s3_integrity

        def _write() -> None:
            with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                zf.writestr("manifest.json", json.dumps(manifest, indent=2))
                zf.writestr("s3_metadata.json", json.dumps(s3_metadata, indent=2))
                for table_name, table_path in table_paths.items():
                    zf.write(table_path, f"db/{table_name}.json")
                for key, local in s3_local.items():
                    if local.exists():
                        zf.write(str(local), f"s3/{key}")

        await asyncio.to_thread(_write)

    await asyncio.to_thread(validate_backup_archive, dest_path)

    return manifest
