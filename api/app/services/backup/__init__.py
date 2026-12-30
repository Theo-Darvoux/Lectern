"""Backup and restore service.

Creates ZIP snapshots of the platform state:
  - DB tables: all application tables in FK-safe insertion order
  - S3 prefixes: cas/, uploads/, thumbnails/, branding/

ZIP layout (v2):
  manifest.json          – summary + version
  s3_metadata.json       – per-object HTTP headers (ContentType, ContentEncoding, …)
  db/{table_name}.json   – rows for every table
  s3/{key}               – raw object bytes (gzip-encoded objects are NOT decompressed)

Version history:
  1.0  – original: 10 tables, 3 prefixes, no metadata sidecar, gzip decompressed
  2.0  – lossless: all current application tables, 4 prefixes, metadata sidecar, raw bytes preserved
"""

from app.services.backup.create import (
    create_backup_zip,
)
from app.services.backup.limits import (
    BACKUP_PREFIXES,
    BACKUP_VERSION,
    backup_restore_max_bytes,
)
from app.services.backup.local_files import (
    BACKUP_FILENAME_PREFIX,
    MAX_LOCAL_BACKUPS,
    backup_filename,
    enforce_backup_rotation,
    list_local_backups,
)
from app.services.backup.restore import (
    restore_from_zip_path,
)

__all__ = [
    "BACKUP_FILENAME_PREFIX",
    "BACKUP_PREFIXES",
    "BACKUP_VERSION",
    "MAX_LOCAL_BACKUPS",
    "backup_filename",
    "backup_restore_max_bytes",
    "create_backup_zip",
    "enforce_backup_rotation",
    "list_local_backups",
    "restore_from_zip_path",
]
