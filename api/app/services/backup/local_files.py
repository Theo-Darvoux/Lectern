"""Naming, listing and rotation of the backups kept on the local disk."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
MAX_LOCAL_BACKUPS = 3
BACKUP_FILENAME_PREFIX = "backup_"


def list_local_backups(backup_dir: Path) -> list[dict[str, Any]]:
    """Return metadata for all local backups, sorted oldest-first."""
    backups: list[dict[str, Any]] = []
    for f in backup_dir.glob(f"{BACKUP_FILENAME_PREFIX}*.zip"):
        stat = f.stat()
        backups.append(
            {
                "id": f.stem,
                "filename": f.name,
                "created_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                "size_bytes": stat.st_size,
            }
        )
    return sorted(backups, key=lambda x: x["filename"])


def enforce_backup_rotation(backup_dir: Path, max_count: int = MAX_LOCAL_BACKUPS) -> list[str]:
    """Delete oldest local backups until at most max_count remain."""
    backups = list_local_backups(backup_dir)
    deleted: list[str] = []
    while len(backups) > max_count:
        oldest = backups.pop(0)
        (backup_dir / oldest["filename"]).unlink(missing_ok=True)
        deleted.append(oldest["filename"])
        logger.info("Backup rotation: removed %s", oldest["filename"])
    return deleted


def backup_filename() -> str:
    """Generate a collision-resistant timestamped backup filename (stem only)."""
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    return f"{BACKUP_FILENAME_PREFIX}{ts}_{uuid.uuid4().hex}"
