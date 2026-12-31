"""Compare object storage with the database, and delete the objects nothing owns."""

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError
from app.core.storage.facade import delete_object, list_objects
from app.core.storage.liveness import (
    acquire_storage_lifecycle_xact_lock,
    live_storage_keys,
    storage_key_is_live,
)
from app.models.material import MaterialVersion

logger = logging.getLogger(__name__)

# Only objects under these prefixes may be pruned.  Active materials live under
# cas/ and thumbnails/ exclusively; blocking other prefixes prevents accidental
# deletion of quarantine/ or uploads/ objects that are still in-flight.
_PRUNEABLE_PREFIXES = ("cas/", "thumbnails/")


async def find_storage_drift(db: AsyncSession) -> dict[str, Any]:
    """Identify orphaned S3 objects and missing database files."""
    # List the bucket before reading the owners, so that an object published meanwhile
    # is not reported as an orphan.
    sizes: dict[str, int] = {}
    folders: dict[str, dict[str, int]] = {}
    async for obj in list_objects():
        key, size = obj["Key"], obj["Size"]
        sizes[key] = size
        folder = folders.setdefault(key.split("/", 1)[0], {"count": 0, "bytes": 0})
        folder["count"] += 1
        folder["bytes"] += size

    orphans: dict[str, list[dict[str, Any]]] = {}
    for prefix in _PRUNEABLE_PREFIXES:
        live = await live_storage_keys(db, prefix)
        orphans[prefix] = [
            {"key": key, "size": size}
            for key, size in sizes.items()
            if key.startswith(prefix) and key not in live
        ]

    # Only published versions count as missing. A released upload keeps the key of an
    # object that cleanup has rightly deleted.
    file_keys = await db.scalars(
        select(MaterialVersion.file_key).where(MaterialVersion.file_key.like("cas/%")).distinct()
    )
    missing_cas = [key for key in file_keys if key and key not in sizes]
    thumbnail_keys = await db.scalars(
        select(MaterialVersion.thumbnail_key)
        .where(MaterialVersion.thumbnail_key.is_not(None))
        .distinct()
    )
    missing_thumbnails = [key for key in thumbnail_keys if key and key not in sizes]

    orphaned = [orphan for group in orphans.values() for orphan in group]
    return {
        "status": "success",
        "stats": {
            "total_s3_objects": len(sizes),
            "total_s3_bytes": sum(sizes.values()),
            "folders": folders,
            "orphaned_objects_count": len(orphaned),
            "orphaned_bytes": sum(orphan["size"] for orphan in orphaned),
            "missing_objects_count": len(missing_cas) + len(missing_thumbnails),
        },
        "orphans": {"cas": orphans["cas/"], "thumbnails": orphans["thumbnails/"]},
        "missing": {"cas": missing_cas, "thumbnails": missing_thumbnails},
    }


async def prune_orphaned_keys(db: AsyncSession, keys: list[str]) -> dict[str, Any]:
    for key in keys:
        if ".." in key.split("/"):
            raise BadRequestError(
                f"Key '{key}' contains a path traversal sequence and is not allowed."
            )
        if not any(key.startswith(p) for p in _PRUNEABLE_PREFIXES):
            raise BadRequestError(
                f"Key '{key}' is not in a pruneable prefix. "
                f"Only {', '.join(_PRUNEABLE_PREFIXES)} are allowed."
            )

    deleted_count = 0
    skipped_live = 0

    for key in keys:
        try:
            # The caller's reconciliation result is only a candidate list. Re-establish
            # liveness while holding the same PostgreSQL advisory lock used by CAS
            # admission, so a stale reconcile response can never authorize deletion.
            await acquire_storage_lifecycle_xact_lock(db, key)
            if await storage_key_is_live(db, key):
                skipped_live += 1
                logger.info("Skipping prune of storage key that became live: %s", key)
                continue
            await delete_object(key)
            deleted_count += 1
        except Exception as e:
            logger.error("Failed to prune object %s: %s", key, e)

    return {
        "status": "success",
        "deleted_count": deleted_count,
        "skipped_live_count": skipped_live,
        "message": (
            f"Successfully pruned {deleted_count} objects; "
            f"skipped {skipped_live} that are now live."
        ),
    }
