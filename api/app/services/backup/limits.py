"""Backup format identifiers and the size bounds of an archive."""

from __future__ import annotations

import sys

from app.config import settings

BACKUP_VERSION = "2.0"
BACKUP_PREFIXES = ("cas/", "materials/", "uploads/", "thumbnails/", "avatars/", "branding/")
# What an archive covers when its manifest does not say.
BACKUP_DEFAULT_PREFIXES = ("cas/", "uploads/", "thumbnails/", "branding/")
# The manifest holds the size and hash of every object, about 300 bytes each.
BACKUP_MANIFEST_MAX_BYTES = 64 * 1024 * 1024
BACKUP_METADATA_MAX_BYTES = 64 * 1024 * 1024
BACKUP_TABLE_MAX_BYTES = 128 * 1024 * 1024
BACKUP_DATABASE_MAX_BYTES = 256 * 1024 * 1024
BACKUP_MAX_OBJECTS = 100_000
# Every object, plus the manifest, the metadata and one file per table.
BACKUP_MAX_ENTRIES = BACKUP_MAX_OBJECTS + 1_000
# Deflate, which the backup uses, cannot exceed 1032: a silent WAV file comes close.
BACKUP_MAX_COMPRESSION_RATIO = 1_100
BACKUP_MAX_TABLE_ROWS = 250_000
BACKUP_MAX_TOTAL_ROWS = 1_000_000
_BACKUP_METADATA_HEADROOM_BYTES = 512 * 1024 * 1024


def backup_restore_max_bytes() -> int:
    """Bound backup input using the deployment's configured storage capacity."""
    if settings.max_storage_gb <= 0:  # no storage limit
        return sys.maxsize
    return settings.max_storage_gb * 1024**3 + _BACKUP_METADATA_HEADROOM_BYTES
