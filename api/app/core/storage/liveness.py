"""Authoritative storage-key liveness and lifecycle serialization."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, CompoundSelect, or_, select, text, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.cas_staging_claim import CasStagingClaim
from app.models.material import MaterialVersion
from app.models.pull_request import PRFileClaim
from app.models.upload import Upload

_LIFECYCLE_PREFIXES = ("cas/", "thumbnails/")
_ORPHAN_GRACE = timedelta(hours=48)


def _is_lifecycle_key(file_key: str) -> bool:
    return file_key.startswith(_LIFECYCLE_PREFIXES)


def _storage_lifecycle_lock_key(file_key: str) -> int:
    """Map one managed storage key onto PostgreSQL's signed bigint lock key."""
    digest = hashlib.blake2b(
        file_key.encode(),
        digest_size=8,
        person=b"lectern-store",
    ).digest()
    return int.from_bytes(digest, "big", signed=True)


async def acquire_storage_lifecycle_xact_lock(db: AsyncSession, file_key: str) -> None:
    """Serialize publication and deletion of a managed object until ``db`` commits.

    A publisher takes the lock before it writes the object and commits the owning row in
    this same transaction. If the connection drops in between, PostgreSQL frees the lock
    and the commit fails with it, so no row can name an object that cleanup deleted.
    """
    if not _is_lifecycle_key(file_key):
        return
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": _storage_lifecycle_lock_key(file_key)},
        )
    elif dialect != "sqlite":
        raise RuntimeError(f"Unsupported database dialect for storage lifecycle locking: {dialect}")


def upload_holds_cas_object(now: datetime) -> ColumnElement[bool]:
    """Match uploads whose CAS object garbage collection must still keep."""
    return or_(Upload.cas_ref_count > 0, Upload.updated_at >= now - _ORPHAN_GRACE)


async def storage_key_is_live(
    db: AsyncSession,
    file_key: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Re-establish whether a prune candidate has a current authoritative owner.

    This is intentionally conservative. False positives leak storage temporarily;
    false negatives can destroy live data.
    """
    now = now or datetime.now(UTC)
    revert_cutoff = now - timedelta(days=settings.pr_revert_grace_days)
    orphan_cutoff = now - _ORPHAN_GRACE

    if file_key.startswith("cas/"):
        # Ownership moves between these tables within one transaction, so a single
        # statement (one snapshot) always sees either the old owner or the new one.
        # Expired claims and expired soft-deleted versions still own their object: a
        # transaction may be consuming or restoring them. Cleanup deletes those rows,
        # under their row locks, and only then is the object an orphan.
        owners: CompoundSelect[Any] = union_all(
            select(Upload.final_key).where(
                Upload.final_key == file_key, upload_holds_cas_object(now)
            ),
            select(CasStagingClaim.file_key).where(CasStagingClaim.file_key == file_key),
            select(PRFileClaim.file_key).where(PRFileClaim.file_key == file_key),
            select(MaterialVersion.file_key).where(MaterialVersion.file_key == file_key),
        )
        owner = await db.scalar(owners.limit(1).execution_options(include_deleted=True))
        return owner is not None

    if file_key.startswith("thumbnails/"):
        material_live = await db.scalar(
            select(MaterialVersion.id)
            .where(
                MaterialVersion.thumbnail_key == file_key,
                or_(
                    MaterialVersion.deleted_at.is_(None),
                    MaterialVersion.deleted_at >= revert_cutoff,
                ),
            )
            .execution_options(include_deleted=True)
            .limit(1)
        )
        if material_live is not None:
            return True

        upload_live = await db.scalar(
            select(Upload.id)
            .where(
                Upload.thumbnail_key == file_key,
                Upload.updated_at >= orphan_cutoff,
            )
            .limit(1)
        )
        return upload_live is not None

    return False
