"""Checks a backup archive completely before anything destructive happens."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any

from app.services.backup.limits import (
    BACKUP_DATABASE_MAX_BYTES,
    BACKUP_DEFAULT_PREFIXES,
    BACKUP_MANIFEST_MAX_BYTES,
    BACKUP_MAX_COMPRESSION_RATIO,
    BACKUP_MAX_ENTRIES,
    BACKUP_MAX_OBJECTS,
    BACKUP_MAX_TABLE_ROWS,
    BACKUP_MAX_TOTAL_ROWS,
    BACKUP_METADATA_MAX_BYTES,
    BACKUP_PREFIXES,
    BACKUP_TABLE_MAX_BYTES,
    backup_restore_max_bytes,
)
from app.services.backup.table_io import TABLE_INSERT_ORDER


def _read_zip_entry_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.file_size > limit:
        raise ValueError(f"Backup entry {info.filename!r} exceeds its size limit")
    with zf.open(info) as source:
        data = source.read(limit + 1)
    if len(data) > limit or len(data) != info.file_size:
        raise ValueError(f"Backup entry {info.filename!r} has an invalid expanded size")
    return data


def archived_tables(manifest: dict[str, Any]) -> list[str]:
    """Return the archive's tables, in the insertion order of the schema it was made on."""
    tables = manifest.get("tables") if manifest.get("version") == "2.0" else None
    if tables is None:
        return TABLE_INSERT_ORDER
    if (
        not isinstance(tables, list)
        or any(not isinstance(t, str) or not re.fullmatch(r"[a-z_]+", t) for t in tables)
        or len(set(tables)) != len(tables)
    ):
        raise ValueError("Backup table list is invalid")
    return tables


def archived_prefixes(manifest: dict[str, Any]) -> tuple[str, ...]:
    """Return the storage prefixes the archive covers. A restore replaces only those."""
    prefixes = manifest.get("s3_prefixes", BACKUP_DEFAULT_PREFIXES)
    if not isinstance(prefixes, (list, tuple)) or any(p not in BACKUP_PREFIXES for p in prefixes):
        raise ValueError("Backup storage prefix list is invalid")
    return tuple(prefixes)


def validate_backup_archive(
    zip_path: Path,
) -> tuple[
    dict[str, Any], dict[str, list[dict[str, Any]]], list[str], dict[str, dict[str, str | None]]
]:
    """Validate and fully read a backup before any destructive restore step."""
    max_total_bytes = backup_restore_max_bytes()
    try:
        archive = zipfile.ZipFile(zip_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError("Uploaded backup is not a valid ZIP archive") from exc

    try:
        with archive as zf:
            entries = zf.infolist()
            if len(entries) > BACKUP_MAX_ENTRIES:
                raise ValueError("Backup contains too many ZIP entries")

            by_name: dict[str, zipfile.ZipInfo] = {}
            total_declared = 0
            for info in entries:
                name = info.filename
                if (
                    not name
                    or name in by_name
                    or "\\" in name
                    or name.startswith("/")
                    or any(part in {"", ".", ".."} for part in name.split("/"))
                ):
                    raise ValueError(f"Backup contains an unsafe or duplicate entry: {name!r}")
                if info.is_dir() or info.flag_bits & 0x1:
                    raise ValueError(f"Backup contains an unsupported ZIP entry: {name!r}")
                if info.compress_size == 0 and info.file_size > 0:
                    raise ValueError(f"Backup entry {name!r} has an invalid compressed size")
                if (
                    info.file_size >= 1024 * 1024
                    and info.compress_size
                    and info.file_size / info.compress_size > BACKUP_MAX_COMPRESSION_RATIO
                ):
                    raise ValueError(f"Backup entry {name!r} has a suspicious compression ratio")
                total_declared += info.file_size
                if total_declared > max_total_bytes:
                    raise ValueError(
                        "Backup expands beyond the configured storage capacity: "
                        "raise MAX_STORAGE_GB for this command (0 removes the limit)"
                    )
                by_name[name] = info

            manifest_info = by_name.get("manifest.json")
            if manifest_info is None:
                raise ValueError("Backup is missing manifest.json")
            manifest = json.loads(
                _read_zip_entry_bounded(zf, manifest_info, BACKUP_MANIFEST_MAX_BYTES)
            )
            if not isinstance(manifest, dict):
                raise ValueError("Backup manifest must be a JSON object")

            version = manifest.get("version", "1.0")
            if version not in ("1.0", "2.0"):
                raise ValueError(
                    f"Incompatible backup version {version!r} (supported: '1.0', '2.0')"
                )

            tables = archived_tables(manifest)
            prefixes = archived_prefixes(manifest)
            db_data: dict[str, list[dict[str, Any]]] = {}
            total_rows = 0
            total_database_bytes = 0
            for table in tables:
                name = f"db/{table}.json"
                table_info = by_name.get(name)
                if table_info is None:
                    continue
                total_database_bytes += table_info.file_size
                if total_database_bytes > BACKUP_DATABASE_MAX_BYTES:
                    raise ValueError("Backup database snapshot exceeds its size limit")
                rows = json.loads(_read_zip_entry_bounded(zf, table_info, BACKUP_TABLE_MAX_BYTES))
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise ValueError(f"Backup table {table!r} must contain a JSON row array")
                if len(rows) > BACKUP_MAX_TABLE_ROWS:
                    raise ValueError(f"Backup table {table!r} exceeds the row-count limit")
                total_rows += len(rows)
                if total_rows > BACKUP_MAX_TOTAL_ROWS:
                    raise ValueError("Backup exceeds the total database row-count limit")
                db_data[table] = rows

            if version == "2.0":
                missing = [t for t in tables if t != "installation_state" and t not in db_data]
                if missing:
                    raise ValueError(f"Backup is missing declared tables: {missing[:3]!r}")
                row_counts = manifest.get("db_row_counts")
                if row_counts is not None:
                    if not isinstance(row_counts, dict):
                        raise ValueError("Backup row-count manifest is invalid")
                    for table, count in row_counts.items():
                        if (
                            not isinstance(table, str)
                            or table not in tables
                            or not isinstance(count, int)
                            or isinstance(count, bool)
                            or count < 0
                        ):
                            raise ValueError("Backup row-count manifest is invalid")
                        if table in db_data and len(db_data[table]) != count:
                            raise ValueError(
                                f"Backup table {table!r} row count does not match its manifest"
                            )

            metadata_info = by_name.get("s3_metadata.json")
            raw_metadata = (
                json.loads(_read_zip_entry_bounded(zf, metadata_info, BACKUP_METADATA_MAX_BYTES))
                if metadata_info is not None
                else {}
            )
            if not isinstance(raw_metadata, dict):
                raise ValueError("Backup object metadata must be a JSON object")
            s3_metadata: dict[str, dict[str, str | None]] = {}
            for key, metadata in raw_metadata.items():
                if not isinstance(key, str) or not isinstance(metadata, dict):
                    raise ValueError("Backup object metadata has an invalid shape")
                if any(
                    value is not None and not isinstance(value, str) for value in metadata.values()
                ):
                    raise ValueError(f"Backup object metadata for {key!r} is invalid")
                s3_metadata[key] = metadata

            s3_entries: list[str] = []
            object_hashes = manifest.get("s3_objects")
            if version == "2.0":
                if not isinstance(object_hashes, dict):
                    raise ValueError("Backup object integrity manifest is invalid")
            else:
                object_hashes = object_hashes if isinstance(object_hashes, dict) else {}

            for name, info in by_name.items():
                if not name.startswith("s3/"):
                    continue
                key = name[3:]
                if not key.startswith(prefixes):
                    raise ValueError(f"Backup contains an object outside managed prefixes: {key!r}")
                digest = hashlib.sha256()
                actual_size = 0
                with zf.open(info) as source:
                    while chunk := source.read(1024 * 1024):
                        actual_size += len(chunk)
                        if actual_size > info.file_size:
                            raise ValueError(
                                f"Backup object {key!r} expanded beyond its declared size"
                            )
                        digest.update(chunk)
                if actual_size != info.file_size:
                    raise ValueError(f"Backup object {key!r} was truncated")
                expected = object_hashes.get(key)
                if version == "2.0" and expected is None:
                    raise ValueError(f"Backup object {key!r} is missing from integrity manifest")
                if expected is not None:
                    if (
                        not isinstance(expected, dict)
                        or expected.get("size") != actual_size
                        or expected.get("sha256") != digest.hexdigest()
                    ):
                        raise ValueError(f"Backup object {key!r} failed its integrity check")
                s3_entries.append(name)
                if len(s3_entries) > BACKUP_MAX_OBJECTS:
                    raise ValueError("Backup exceeds the storage object-count limit")

            if version == "2.0":
                archived_keys = {name[3:] for name in s3_entries}
                manifested_keys = set(object_hashes.keys())
                if archived_keys != manifested_keys:
                    raise ValueError(
                        "Backup object integrity manifest keyset does not match archive contents"
                    )

            declared_count = manifest.get("s3_object_count")
            if not isinstance(declared_count, int) or declared_count != len(s3_entries):
                raise ValueError("Backup object count does not match its manifest")

            allowed_names = {
                "manifest.json",
                "s3_metadata.json",
                *(f"db/{table}.json" for table in tables),
                *s3_entries,
            }
            unexpected = set(by_name) - allowed_names
            if unexpected:
                raise ValueError(f"Backup contains unexpected entries: {sorted(unexpected)[:3]!r}")

            return manifest, db_data, s3_entries, s3_metadata
    except (json.JSONDecodeError, UnicodeDecodeError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError("Backup contains corrupt or invalid data") from exc
