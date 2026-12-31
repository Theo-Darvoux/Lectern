"""Directory-tree locking, slug allocation, browse paths and search reindexing
shared by PR application and revert."""

import re
import uuid
from collections.abc import Iterable

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.core.common.exceptions import BadRequestError, ConflictError, NotFoundError
from app.core.database.post_commit import PostCommitKey
from app.core.events.coalesce import JobKind
from app.models.directory import Directory
from app.models.material import Material
from app.services.directory import get_directory_path, slugify

# All directory-parent mutations take this transaction-level lock on PostgreSQL.
# Row locks cannot prevent two independent directory rows from being moved below
# one another concurrently, so the tree invariant needs a shared serialization
# point.  The value is arbitrary but stable (ASCII "WIKINT").
_DIRECTORY_TREE_LOCK_KEY = 0x57494B494E54


async def acquire_directory_tree_lock(db: AsyncSession) -> None:
    """Serialize directory hierarchy and live namespace mutation on PostgreSQL."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _DIRECTORY_TREE_LOCK_KEY},
        )


async def validate_directory_parent(
    db: AsyncSession, target_id: uuid.UUID, new_parent_id: uuid.UUID | None
) -> None:
    """Require a present parent and preserve an acyclic directory hierarchy."""
    if new_parent_id == target_id:
        raise BadRequestError("Cannot move a directory into itself")

    check_id = new_parent_id
    seen: set[uuid.UUID] = set()
    while check_id is not None:
        if check_id == target_id:
            raise BadRequestError("Cannot move a directory into one of its own descendants")
        if check_id in seen:
            raise BadRequestError("Cannot move a directory below an existing circular hierarchy")
        seen.add(check_id)

        row = (
            await db.execute(
                select(Directory.id, Directory.parent_id).where(
                    Directory.id == check_id, Directory.deleted_at.is_(None)
                )
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError("Parent directory not found")
        check_id = row.parent_id


def _directories_in(parent_id: uuid.UUID | None) -> ColumnElement[bool]:
    return Directory.parent_id.is_(None) if parent_id is None else Directory.parent_id == parent_id


def _materials_in(directory_id: uuid.UUID | None) -> ColumnElement[bool]:
    if directory_id is None:
        return Material.directory_id.is_(None)
    return Material.directory_id == directory_id


def _first_free_slug(base: str, siblings: Iterable[str]) -> str:
    """Return `base`, or `base-2`, `base-3`, … when siblings already use it.

    Only exact matches (`base` or `base-<digits>`) count, so a slug that merely shares a
    prefix is no collision (e.g. `linear-algebra` vs `linear-algebra-notes`).
    """
    pattern = re.compile(r"^" + re.escape(base) + r"(?:-\d+)?$")
    existing = {slug for slug in siblings if pattern.match(slug)}

    if base not in existing:
        return base
    for i in range(2, len(existing) + 100):
        candidate = f"{base}-{i}"
        if candidate not in existing:
            return candidate
    return f"{base}-{uuid.uuid4().hex[:8]}"


async def unique_material_slug(
    db: AsyncSession,
    directory_id: uuid.UUID | None,
    title: str,
    exclude_id: uuid.UUID | None = None,
) -> str:
    """Generate a slug that no other material or folder of the directory uses.

    A document and a folder with the same slug share one address, and the folder wins.

    Uses SELECT ... FOR UPDATE to prevent race conditions between concurrent
    PR applications.
    """
    base = slugify(title) or "untitled"
    materials = select(Material.slug).where(
        _materials_in(directory_id),
        (Material.slug == base) | Material.slug.like(f"{base}-%"),
    )
    if exclude_id:
        materials = materials.where(Material.id != exclude_id)
    directories = select(Directory.slug).where(
        _directories_in(directory_id),
        (Directory.slug == base) | Directory.slug.like(f"{base}-%"),
    )

    material_slugs = (await db.scalars(materials.with_for_update())).all()
    directory_slugs = (await db.scalars(directories)).all()
    return _first_free_slug(base, [*material_slugs, *directory_slugs])


async def free_material_slug(
    db: AsyncSession, material: Material, directory_id: uuid.UUID | None, slug: str
) -> str:
    """Return `slug` if no other live item of the directory has it, else a new one."""
    material_id = await db.scalar(
        select(Material.id)
        .where(_materials_in(directory_id), Material.slug == slug, Material.id != material.id)
        .limit(1)
    )
    folder_id = await db.scalar(
        select(Directory.id).where(_directories_in(directory_id), Directory.slug == slug).limit(1)
    )
    if material_id is None and folder_id is None:
        return slug
    return await unique_material_slug(db, directory_id, material.title, exclude_id=material.id)


async def relocate_material(
    db: AsyncSession, material: Material, directory_id: uuid.UUID | None, slug: str
) -> None:
    """Put a material and its attachments in a directory: attachments follow their document."""
    material.slug, material.directory_id = slug, directory_id
    await db.flush()
    enqueue_index_once(db, JobKind.INDEX_MATERIAL, material.id)

    attachments = await db.scalars(
        select(Material).where(Material.parent_material_id == material.id).order_by(Material.id)
    )
    for attachment in attachments.all():
        attachment_slug = await free_material_slug(db, attachment, directory_id, attachment.slug)
        attachment.slug, attachment.directory_id = attachment_slug, directory_id
        await db.flush()
        enqueue_index_once(db, JobKind.INDEX_MATERIAL, attachment.id)


async def assert_directory_slug_available(
    db: AsyncSession,
    parent_id: uuid.UUID | None,
    slug: str,
    *,
    exclude_id: uuid.UUID | None = None,
) -> None:
    """Reject a slug that a live sibling folder or document uses, under the namespace lock.

    PostgreSQL's partial unique indexes remain the final authority between folders; only
    this lock separates folders from documents.  The shared
    transaction-level lock makes application create/move/restore schedules
    deterministic even when there is no existing row available to lock.
    """
    await acquire_directory_tree_lock(db)

    folders = select(Directory.id).where(
        _directories_in(parent_id), Directory.slug == slug, Directory.deleted_at.is_(None)
    )
    if exclude_id is not None:
        folders = folders.where(Directory.id != exclude_id)
    documents = select(Material.id).where(
        _materials_in(parent_id),
        Material.slug == slug,
        Material.parent_material_id.is_(None),
        Material.deleted_at.is_(None),
    )

    if (
        await db.scalar(folders.limit(1)) is not None
        or await db.scalar(documents.limit(1)) is not None
    ):
        raise ConflictError(
            f'Directory path "{slug}" is already in use at this location; reload and retry'
        )


async def assert_directory_restore_paths_available(
    db: AsyncSession, restore_rows: list[Directory]
) -> None:
    """Preflight an entire undelete subtree against the current live namespace."""
    await acquire_directory_tree_lock(db)

    restoring_ids = {directory.id for directory in restore_rows}
    restoring_keys: set[tuple[uuid.UUID | None, str]] = set()
    for directory in restore_rows:
        key = (directory.parent_id, directory.slug)
        if key in restoring_keys:
            raise ConflictError(
                "Cannot restore directory subtree because it contains duplicate paths"
            )
        restoring_keys.add(key)

    if not restoring_keys:
        return

    slugs = {slug for _parent_id, slug in restoring_keys}
    parent_ids = {parent_id for parent_id, _slug in restoring_keys if parent_id is not None}
    folder_scope: ColumnElement[bool] = Directory.parent_id.in_(parent_ids)
    document_scope: ColumnElement[bool] = Material.directory_id.in_(parent_ids)
    if any(parent_id is None for parent_id, _slug in restoring_keys):
        folder_scope = folder_scope | Directory.parent_id.is_(None)
        document_scope = document_scope | Material.directory_id.is_(None)

    live_folders = await db.execute(
        select(Directory.parent_id, Directory.slug).where(
            Directory.deleted_at.is_(None),
            Directory.id.not_in(restoring_ids),
            Directory.slug.in_(slugs),
            folder_scope,
        )
    )
    live_documents = await db.execute(
        select(Material.directory_id, Material.slug).where(
            Material.deleted_at.is_(None),
            Material.parent_material_id.is_(None),
            Material.slug.in_(slugs),
            document_scope,
        )
    )
    live_keys = {(row.parent_id, row.slug) for row in live_folders} | {
        (row.directory_id, row.slug) for row in live_documents
    }
    conflicts = restoring_keys & live_keys
    if conflicts:
        _parent_id, slug = sorted(conflicts, key=lambda item: (str(item[0]), item[1]))[0]
        raise ConflictError(
            f'Directory path "{slug}" is already in use at this location; reload and retry'
        )


async def unique_directory_slug(
    db: AsyncSession,
    parent_id: uuid.UUID | None,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> str:
    """Generate a slug that no other folder or document of the parent directory uses.

    The transaction-level directory namespace lock closes the empty-result race
    that SELECT ... FOR UPDATE alone cannot serialize.
    """
    await acquire_directory_tree_lock(db)

    base = slugify(name) or "untitled"
    directories = select(Directory.slug).where(
        _directories_in(parent_id),
        (Directory.slug == base) | Directory.slug.like(f"{base}-%"),
    )
    if exclude_id:
        directories = directories.where(Directory.id != exclude_id)
    documents = select(Material.slug).where(
        _materials_in(parent_id),
        Material.parent_material_id.is_(None),
        (Material.slug == base) | Material.slug.like(f"{base}-%"),
    )

    directory_slugs = (await db.scalars(directories.with_for_update())).all()
    document_slugs = (await db.scalars(documents)).all()
    return _first_free_slug(base, [*directory_slugs, *document_slugs])


def enqueue_index_once(db: AsyncSession, kind: JobKind, item_id: uuid.UUID) -> None:
    """Add an index job unless its key is already queued."""
    seen: set[tuple[str, str]] = db.info.setdefault(PostCommitKey.JOB_KEYS, set())
    key = (str(kind), str(item_id))
    if key not in seen:
        seen.add(key)
        db.info.setdefault(PostCommitKey.JOBS, []).append((kind, item_id))


async def enqueue_deindex_material_recursive(db: AsyncSession, material_id: uuid.UUID) -> None:
    """Recursively find a material and all its attachments and enqueue de-indexing."""
    mat_cte = (
        select(Material.id)
        .where(Material.id == material_id)
        .cte(name="descendant_mats", recursive=True)
    )
    mat_alias = aliased(Material)
    mat_cte = mat_cte.union_all(
        select(mat_alias.id).join(mat_cte, mat_alias.parent_material_id == mat_cte.c.id)
    )

    all_mat_ids = (await db.scalars(select(mat_cte.c.id))).all()

    for mid in all_mat_ids:
        db.info.setdefault(PostCommitKey.JOBS, []).append(
            ("delete_indexed_item", "materials", str(mid))
        )


async def enqueue_reindex_directory_recursive(db: AsyncSession, directory_id: uuid.UUID) -> None:
    """Enqueue index_directory for a directory and all its descendants, plus their materials."""
    dir_cte = (
        select(Directory.id)
        .where(Directory.id == directory_id)
        .cte(name="reindex_descendant_dirs", recursive=True)
    )
    dir_alias = aliased(Directory)
    dir_cte = dir_cte.union_all(
        select(dir_alias.id).join(dir_cte, dir_alias.parent_id == dir_cte.c.id)
    )

    all_dir_ids = (await db.scalars(select(dir_cte.c.id))).all()

    mat_ids = (
        await db.scalars(select(Material.id).where(Material.directory_id.in_(all_dir_ids)))
    ).all()

    for did in all_dir_ids:
        enqueue_index_once(db, JobKind.INDEX_DIRECTORY, did)

    for mid in mat_ids:
        enqueue_index_once(db, JobKind.INDEX_MATERIAL, mid)


async def enqueue_deindex_directory_recursive(db: AsyncSession, directory_id: uuid.UUID) -> None:
    """Recursively find all subdirectories and materials (including attachments) to de-index them."""
    dir_cte = (
        select(Directory.id)
        .where(Directory.id == directory_id)
        .cte(name="descendant_dirs", recursive=True)
    )
    dir_alias = aliased(Directory)
    dir_cte = dir_cte.union_all(
        select(dir_alias.id).join(dir_cte, dir_alias.parent_id == dir_cte.c.id)
    )

    all_dir_ids = (await db.scalars(select(dir_cte.c.id))).all()

    mat_ids = (
        await db.scalars(
            select(Material.id).where(
                Material.directory_id.in_(all_dir_ids), Material.parent_material_id.is_(None)
            )
        )
    ).all()

    # Recursive de-indexing also handles attachments.
    for mid in mat_ids:
        await enqueue_deindex_material_recursive(db, mid)

    seen_deindex: set[tuple[str, str, str]] = db.info.setdefault(PostCommitKey.DEINDEX_KEYS, set())
    for did in all_dir_ids:
        key = ("delete_indexed_item", "directories", str(did))
        if key not in seen_deindex:
            seen_deindex.add(key)
            db.info.setdefault(PostCommitKey.JOBS, []).append(key)


async def _material_browse_path(db: AsyncSession, material_id: uuid.UUID) -> str | None:
    mat = await db.scalar(select(Material).where(Material.id == material_id))
    if not mat:
        return None
    slugs = []
    if mat.directory_id is not None:
        slugs = [p["slug"] for p in await get_directory_path(db, mat.directory_id)]
    slugs.append(mat.slug)
    return "/".join(slugs)


async def _directory_browse_path(db: AsyncSession, directory_id: uuid.UUID) -> str | None:
    path_parts = await get_directory_path(db, directory_id)
    return "/".join(p["slug"] for p in path_parts) if path_parts else None


async def build_browse_path(db: AsyncSession, op_type: str, result_id: uuid.UUID) -> str | None:
    """Build the slug-based browse path for a result item."""
    if "directory" in op_type:
        return await _directory_browse_path(db, result_id)
    if "material" in op_type:
        return await _material_browse_path(db, result_id)
    if op_type == "move_item":
        # A move targets either kind; the id tells which.
        if await db.scalar(select(Directory.id).where(Directory.id == result_id)):
            return await _directory_browse_path(db, result_id)
        return await _material_browse_path(db, result_id)
    return None
