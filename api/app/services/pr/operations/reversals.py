"""Operations that exist only to revert an applied pull request.

A revert undoes what its contribution did and nothing else. When a later contribution
built on the same item, it is refused with a conflict instead of discarding that work.
"""

import typing
import uuid
from datetime import datetime

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.core.common.exceptions import BadRequestError, ConflictError, NotFoundError
from app.core.events.coalesce import JobKind
from app.models.directory import Directory
from app.models.material import Material, MaterialVersion
from app.models.pull_request import PullRequest
from app.services.pr.contracts import Operation
from app.services.pr.hierarchy import (
    acquire_directory_tree_lock,
    assert_directory_restore_paths_available,
    assert_directory_slug_available,
    enqueue_index_once,
    enqueue_reindex_directory_recursive,
    free_material_slug,
    relocate_material,
    validate_directory_parent,
)
from app.services.pr.operations.directories import DeleteDirectory
from app.services.pr.operations.materials import DeleteMaterial
from app.services.pr.payload import resolve
from app.services.tag import prune_orphan_tags, resolve_tags


def _same_value(field: str, left: typing.Any, right: typing.Any) -> bool:
    if field == "tags":
        return {t.strip().lower() for t in left} == {t.strip().lower() for t in right}
    return bool(left == right)


def _fields_to_restore(
    op: dict[str, typing.Any], current: dict[str, typing.Any], label: str
) -> set[str]:
    """Fields that the contribution changed; a conflict if one was changed again since."""
    pre = op["pre_state"]
    changed = {
        field: value
        for field, value in op["edited"].items()
        if field in pre and not _same_value(field, value, pre[field])
    }
    for field, value in changed.items():
        if not _same_value(field, value, current[field]):
            raise ConflictError(
                f'The {field} of "{label}" was changed again by a later contribution; '
                "revert that one first"
            )
    return set(changed)


class RevertCreateMaterial(DeleteMaterial):
    """Delete a created material, unless a later contribution added something to it."""

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        await acquire_directory_tree_lock(db)
        mat_id = resolve(str(op["material_id"]), id_map)
        own_attachments = [uuid.UUID(value) for value in op.get("attachment_ids", [])]

        later_attachment = await db.scalar(
            select(Material.title)
            .where(Material.parent_material_id == mat_id, Material.id.not_in(own_attachments))
            .limit(1)
        )
        if later_attachment is not None:
            raise ConflictError(
                f'"{later_attachment}" was attached to this document by a later contribution; '
                "revert that one first"
            )

        later_version = await db.scalar(
            select(MaterialVersion.id)
            .where(
                MaterialVersion.material_id.in_([mat_id, *own_attachments]),
                or_(MaterialVersion.pr_id.is_(None), MaterialVersion.pr_id != pr.reverts_pr_id),
            )
            .limit(1)
        )
        if later_version is not None:
            raise ConflictError(
                "A later contribution replaced the file of this document; revert that one first"
            )

        return await super().execute(db, op, pr, id_map)


class RevertCreateDirectory(DeleteDirectory):
    """Delete a created directory, which must be empty again.

    Reverse operations run last to first, so what the contribution itself put in the
    directory is already gone.
    """

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        await acquire_directory_tree_lock(db)
        dir_id = resolve(str(op["directory_id"]), id_map)
        remaining = await db.scalar(
            select(Directory.name).where(Directory.parent_id == dir_id).limit(1)
        ) or await db.scalar(select(Material.title).where(Material.directory_id == dir_id).limit(1))
        if remaining is not None:
            raise ConflictError(
                f'The folder still contains "{remaining}", added by another contribution; '
                "move or delete it first"
            )
        return await super().execute(db, op, pr, id_map)


async def _restore_materials(
    db: AsyncSession, material_ids: list[uuid.UUID], deleted_since: datetime
) -> None:
    """Restore these materials and their versions, except what was deleted earlier."""
    await db.execute(
        update(Material)
        .where(Material.id.in_(material_ids), Material.deleted_at >= deleted_since)
        .values(deleted_at=None)
        .execution_options(synchronize_session="fetch")
    )
    await db.execute(
        update(MaterialVersion)
        .where(
            MaterialVersion.material_id.in_(material_ids),
            MaterialVersion.deleted_at >= deleted_since,
        )
        .values(deleted_at=None)
        .execution_options(synchronize_session="fetch")
    )


async def _deleted_attachment_ids(
    db: AsyncSession, material_ids: list[uuid.UUID], deleted_since: datetime
) -> list[uuid.UUID]:
    return list(
        await db.scalars(
            select(Material.id)
            .where(
                Material.parent_material_id.in_(material_ids),
                Material.deleted_at >= deleted_since,
            )
            .execution_options(include_deleted=True)
        )
    )


class UndeleteMaterial(Operation):
    """Restore a soft-deleted material and the attachments deleted with it."""

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        await acquire_directory_tree_lock(db)
        mat_id = resolve(str(op["material_id"]), id_map)
        mat = await db.scalar(
            select(Material).where(Material.id == mat_id).execution_options(include_deleted=True)
        )
        if not mat:
            raise NotFoundError("Material not found (even among deleted)")
        if mat.deleted_at is None:
            return mat.id
        deleted_since = mat.deleted_at

        directory_id = mat.directory_id
        if mat.parent_material_id is not None:
            parent_mat = await db.scalar(
                select(Material).where(
                    Material.id == mat.parent_material_id, Material.deleted_at.is_(None)
                )
            )
            if parent_mat is None:
                raise NotFoundError("Parent material not found")
            # The document may have moved since.
            directory_id = parent_mat.directory_id
        if directory_id is not None:
            parent_dir = await db.scalar(
                select(Directory.id).where(
                    Directory.id == directory_id, Directory.deleted_at.is_(None)
                )
            )
            if parent_dir is None:
                raise NotFoundError("Parent directory not found")

        attachment_ids = await _deleted_attachment_ids(db, [mat.id], deleted_since)
        attachments = await db.scalars(
            select(Material)
            .where(Material.id.in_(attachment_ids))
            .order_by(Material.id)
            .execution_options(include_deleted=True)
        )
        # One row at a time: each slug is checked against the live ones, which include the
        # rows already restored here.
        for row in [mat, *attachments.all()]:
            slug = await free_material_slug(db, row, directory_id, row.slug)
            row.slug, row.directory_id, row.deleted_at = slug, directory_id, None
            await db.flush()
            enqueue_index_once(db, JobKind.INDEX_MATERIAL, row.id)
        await _restore_materials(db, [mat.id, *attachment_ids], deleted_since)

        return mat.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True


class UndeleteDirectory(Operation):
    """Restore a deleted directory and what was deleted with it, without stealing a live path."""

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        dir_id = resolve(str(op["directory_id"]), id_map)
        if dir_id is None:
            raise BadRequestError("Directory ID is required")

        # Serialize against every application path that can allocate/change a
        # directory slug or parent.  The DB unique indexes remain authoritative,
        # while this lock lets us reject obsolete reverts before mutating the tree.
        await acquire_directory_tree_lock(db)

        dir_cte = (
            select(Directory.id)
            .where(Directory.id == dir_id)
            .execution_options(include_deleted=True)
            .cte(name="undelete_dirs", recursive=True)
        )
        dir_alias = aliased(Directory)
        dir_cte = dir_cte.union_all(
            select(dir_alias.id)
            .where(dir_alias.parent_id == dir_cte.c.id)
            .execution_options(include_deleted=True)
        )
        all_dir_ids = list(
            (await db.scalars(select(dir_cte.c.id).execution_options(include_deleted=True))).all()
        )
        if not all_dir_ids:
            raise NotFoundError("Directory not found (even among deleted)")

        deleted_since = await db.scalar(
            select(Directory.deleted_at)
            .where(Directory.id == dir_id)
            .execution_options(include_deleted=True)
        )
        if deleted_since is None:
            return dir_id

        restore_rows = list(
            (
                await db.scalars(
                    select(Directory)
                    .where(Directory.id.in_(all_dir_ids), Directory.deleted_at >= deleted_since)
                    .order_by(Directory.id)
                    .with_for_update()
                    .execution_options(include_deleted=True)
                )
            ).all()
        )
        root_row = next((row for row in restore_rows if row.id == dir_id), None)
        if root_row is None:
            raise NotFoundError("Directory not found (even among deleted)")
        if root_row.parent_id is not None:
            live_parent = await db.scalar(
                select(Directory.id).where(
                    Directory.id == root_row.parent_id, Directory.deleted_at.is_(None)
                )
            )
            if live_parent is None:
                raise NotFoundError("Parent directory not found")

        # Check every path before clearing any deleted_at value.  This covers both
        # the root NULL-parent hole and a child slug that was legitimately reused
        # under a surviving parent after the subtree was deleted.
        await assert_directory_restore_paths_available(db, restore_rows)

        for directory in restore_rows:
            directory.deleted_at = None

        document_ids = list(
            await db.scalars(
                select(Material.id)
                .where(
                    Material.directory_id.in_([row.id for row in restore_rows]),
                    Material.parent_material_id.is_(None),
                    Material.deleted_at >= deleted_since,
                )
                .execution_options(include_deleted=True)
            )
        )
        attachment_ids = await _deleted_attachment_ids(db, document_ids, deleted_since)
        await _restore_materials(db, [*document_ids, *attachment_ids], deleted_since)

        await enqueue_reindex_directory_recursive(db, dir_id)
        return dir_id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True


# Reverse edits may restore a captured slug: they always count as namespace mutations.
class RevertEditMaterial(Operation):
    """Give back the values that an edit replaced, and drop the version it added."""

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        mat_id = resolve(str(op["material_id"]), id_map)
        pre = op["pre_state"]
        mat = await db.scalar(
            select(Material)
            .where(Material.id == mat_id)
            .options(selectinload(Material.tags))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not mat:
            raise NotFoundError("Material not found")

        current = {
            "title": mat.title,
            "type": mat.type,
            "description": mat.description,
            "metadata": mat.metadata_,
            "tags": [t.name for t in mat.tags],
        }
        restored = _fields_to_restore(op, current, mat.title)

        if op["added_version"]:
            if mat.current_version != pre["current_version"] + 1:
                raise ConflictError(
                    f'The file of "{mat.title}" was replaced again by a later contribution; '
                    "revert that one first"
                )
            added_versions = await db.scalars(
                select(MaterialVersion).where(
                    MaterialVersion.material_id == mat.id,
                    MaterialVersion.version_number > pre["current_version"],
                )
            )
            for version in added_versions:
                await db.delete(version)
            mat.current_version = pre["current_version"]

        if "title" in restored:
            mat.title = pre["title"]
            mat.slug = await free_material_slug(db, mat, mat.directory_id, pre["slug"])
        if "type" in restored:
            mat.type = pre["type"]
        if "description" in restored:
            mat.description = pre["description"]
        if "metadata" in restored:
            mat.metadata_ = pre["metadata"]
        if "tags" in restored:
            mat.tags = await resolve_tags(db, pre["tags"])

        await db.flush()
        if "tags" in restored:
            await prune_orphan_tags(db)

        enqueue_index_once(db, JobKind.INDEX_MATERIAL, mat.id)

        return mat.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return "pre_state" in op


class RevertEditDirectory(Operation):
    """Give back the values that an edit of a directory replaced."""

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        await acquire_directory_tree_lock(db)

        dir_id = resolve(str(op["directory_id"]), id_map)
        pre = op["pre_state"]
        d = await db.scalar(
            select(Directory)
            .where(Directory.id == dir_id)
            .options(selectinload(Directory.tags))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not d:
            raise NotFoundError("Directory not found")

        current = {
            "name": d.name,
            "type": d.type,
            "description": d.description,
            "metadata": d.metadata_,
            "tags": [t.name for t in d.tags],
        }
        restored = _fields_to_restore(op, current, d.name)

        if "name" in restored:
            await assert_directory_slug_available(db, d.parent_id, pre["slug"], exclude_id=d.id)
            d.name, d.slug = pre["name"], pre["slug"]
        if "type" in restored:
            d.type = pre["type"]
        if "description" in restored:
            d.description = pre["description"]
        if "metadata" in restored:
            d.metadata_ = pre["metadata"]
        if "tags" in restored:
            d.tags = await resolve_tags(db, pre["tags"])

        await db.flush()
        if "tags" in restored:
            await prune_orphan_tags(db)

        if "name" in restored:
            await enqueue_reindex_directory_recursive(db, d.id)
        else:
            enqueue_index_once(db, JobKind.INDEX_DIRECTORY, d.id)

        return d.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return "pre_state" in op


def _assert_not_moved_since(
    pre: dict[str, typing.Any], parent_id: uuid.UUID | None, label: str
) -> None:
    # Contributions applied before `moved_to` was recorded cannot be checked.
    if "moved_to" in pre and pre["moved_to"] != (str(parent_id) if parent_id else None):
        raise ConflictError(
            f'"{label}" was moved again by a later contribution; revert that one first'
        )


class RevertMoveItem(Operation):
    """Move an item back to its pre-PR location."""

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        target_id = resolve(str(op["target_id"]), id_map)
        if target_id is None:
            raise BadRequestError("Revert move target is required")
        pre = op.get("pre_state", {})

        if pre.get("target_type") == "directory":
            await acquire_directory_tree_lock(db)
            d = await db.scalar(select(Directory).where(Directory.id == target_id))
            if not d:
                raise NotFoundError("Directory not found")
            _assert_not_moved_since(pre, d.parent_id, d.name)
            prev_parent = uuid.UUID(pre["prev_parent_id"]) if pre.get("prev_parent_id") else None
            await validate_directory_parent(db, target_id, prev_parent)
            await assert_directory_slug_available(db, prev_parent, d.slug, exclude_id=d.id)
            d.parent_id = prev_parent
            await db.flush()
            await enqueue_reindex_directory_recursive(db, d.id)
            return d.id
        else:
            await acquire_directory_tree_lock(db)
            mat = await db.scalar(
                select(Material).where(Material.id == target_id, Material.deleted_at.is_(None))
            )
            if not mat:
                raise NotFoundError("Material not found")
            _assert_not_moved_since(pre, mat.directory_id, mat.title)
            prev_dir = uuid.UUID(pre["prev_directory_id"]) if pre.get("prev_directory_id") else None
            if prev_dir is not None:
                live_parent = await db.scalar(
                    select(Directory.id).where(
                        Directory.id == prev_dir, Directory.deleted_at.is_(None)
                    )
                )
                if live_parent is None:
                    raise NotFoundError("Parent directory not found")
            slug = await free_material_slug(db, mat, prev_dir, pre["prev_slug"])
            await relocate_material(db, mat, prev_dir, slug)
            return mat.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True
