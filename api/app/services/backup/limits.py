"""Backup format identifiers and the size bounds of an archive."""

from __future__ import annotations

from app.config import settings

BACKUP_VERSION = "2.0"
BACKUP_PREFIXES = ("cas/", "uploads/", "thumbnails/", "branding/")
BACKUP_MANIFEST_MAX_BYTES = 1024 * 1024
BACKUP_METADATA_MAX_BYTES = 64 * 1024 * 1024
BACKUP_TABLE_MAX_BYTES = 128 * 1024 * 1024
BACKUP_DATABASE_MAX_BYTES = 256 * 1024 * 1024
BACKUP_MAX_ENTRIES = 100_000
BACKUP_MAX_COMPRESSION_RATIO = 1_000
BACKUP_MAX_OBJECTS = 100_000
BACKUP_MAX_TABLE_ROWS = 250_000
BACKUP_MAX_TOTAL_ROWS = 1_000_000
_BACKUP_METADATA_HEADROOM_BYTES = 512 * 1024 * 1024


def backup_restore_max_bytes() -> int:
    """Bound backup input using the deployment's configured storage capacity."""
    return max(settings.max_storage_gb, 1) * 1024**3 + _BACKUP_METADATA_HEADROOM_BYTES
