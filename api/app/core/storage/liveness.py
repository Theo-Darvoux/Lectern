"""Authoritative storage-key liveness and lifecycle serialization."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, or_, select, text, true, union, union_all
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


def upload_holds_objects(now: datetime) -> ColumnElement[bool]:
    """Match uploads whose CAS object and thumbnail garbage collection must still keep."""
    return or_(Upload.cas_ref_count > 0, Upload.updated_at >= now - _ORPHAN_GRACE)


def _owners(prefix: str, now: datetime) -> list[tuple[Any, ColumnElement[bool]]]:
    """List the columns that own keys under ``prefix``, each with the rows that count."""
    if prefix == "cas/":
        # Expired claims and expired soft-deleted versions still own their object: a
        # transaction may be consuming or restoring them. Cleanup deletes those rows,
        # under their row locks, and only then is the object an orphan.
        return [
            (Upload.final_key, upload_holds_objects(now)),
            (CasStagingClaim.file_key, true()),
            (PRFileClaim.file_key, true()),
            (MaterialVersion.file_key, true()),
        ]
    if prefix == "thumbnails/":
        revert_cutoff = now - timedelta(days=settings.pr_revert_grace_days)
        revertible = or_(
            MaterialVersion.deleted_at.is_(None), MaterialVersion.deleted_at >= revert_cutoff
        )
        return [
            (MaterialVersion.thumbnail_key, revertible),
            (Upload.thumbnail_key, upload_holds_objects(now)),
        ]
    raise ValueError(f"No ownership rule for storage prefix {prefix!r}")


async def live_storage_keys(db: AsyncSession, prefix: str) -> set[str]:
    """Return every key under ``prefix`` that a database row owns.

    A key absent from the result is only a deletion candidate: check it again with
    ``storage_key_is_live`` under its lifecycle lock.
    """
    # One statement, so one snapshot: ownership moves between these tables within one
    # transaction, and separate reads could miss both the old owner and the new one.
    owners = union(
        *(
            select(column).where(column.like(f"{prefix}%"), counts)
            for column, counts in _owners(prefix, datetime.now(UTC))
        )
    )
    return set(await db.scalars(owners.execution_options(include_deleted=True)))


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
    if not _is_lifecycle_key(file_key):
        return False
    prefix = file_key.split("/", 1)[0] + "/"
    # One statement, for the same reason as in ``live_storage_keys``.
    owners = union_all(
        *(
            select(column).where(column == file_key, counts)
            for column, counts in _owners(prefix, now or datetime.now(UTC))
        )
    )
    owner = await db.scalar(owners.limit(1).execution_options(include_deleted=True))
    return owner is not None
