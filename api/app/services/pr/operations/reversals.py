"""Operations that exist only to revert an applied pull request."""

import typing
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.core.common.exceptions import BadRequestError, NotFoundError
from app.core.events.coalesce import JobKind
from app.models.directory import Directory
from app.models.material import Material, MaterialVersion
from app.models.pull_request import PullRequest
from app.models.tag import Tag
from app.services.pr.contracts import Operation
from app.services.pr.hierarchy import (
    acquire_directory_tree_lock,
    assert_directory_restore_paths_available,
    assert_directory_slug_available,
    enqueue_index_once,
    enqueue_reindex_directory_recursive,
    unique_material_slug,
    validate_directory_parent,
)
from app.services.pr.payload import resolve
from app.services.tag import get_or_create_tags, prune_orphan_tags


class UndeleteMaterial(Operation):
    """Restore a soft-deleted material and all its attachments."""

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

        if mat.directory_id is not None:
            parent_dir = await db.scalar(
                select(Directory.id).where(
                    Directory.id == mat.directory_id, Directory.deleted_at.is_(None)
                )
            )
            if parent_dir is None:
                raise NotFoundError("Parent directory not found")
        if mat.parent_material_id is not None:
            parent_mat = await db.scalar(
                select(Material.id).where(
                    Material.id == mat.parent_material_id, Material.deleted_at.is_(None)
                )
            )
            if parent_mat is None:
                raise NotFoundError("Parent material not found")

        mat.deleted_at = None

        versions = await db.scalars(
            select(MaterialVersion)
            .where(MaterialVersion.material_id == mat.id)
            .execution_options(include_deleted=True)
        )
        for v in versions:
            v.deleted_at = None

        att_mats = (
            await db.scalars(
                select(Material)
                .where(Material.parent_material_id == mat.id)
                .execution_options(include_deleted=True)
            )
        ).all()
        for att in att_mats:
            att.deleted_at = None
            att_vs = await db.scalars(
                select(MaterialVersion)
                .where(MaterialVersion.material_id == att.id)
                .execution_options(include_deleted=True)
            )
            for av in att_vs:
                av.deleted_at = None

        enqueue_index_once(db, JobKind.INDEX_MATERIAL, mat.id)

        return mat.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True


class UndeleteDirectory(Operation):
    """Restore a soft-deleted directory subtree without stealing a live path."""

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

        restore_rows = list(
            (
                await db.scalars(
                    select(Directory)
                    .where(Directory.id.in_(all_dir_ids))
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

        mat_rows = (
            await db.scalars(
                select(Material)
                .where(Material.directory_id.in_(all_dir_ids))
                .execution_options(include_deleted=True)
            )
        ).all()
        for mat in mat_rows:
            mat.deleted_at = None
            vs = await db.scalars(
                select(MaterialVersion)
                .where(MaterialVersion.material_id == mat.id)
                .execution_options(include_deleted=True)
            )
            for v in vs:
                v.deleted_at = None

        await enqueue_reindex_directory_recursive(db, dir_id)
        return dir_id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True


# Reverse edits carry only `pre_state`, not `name`/`title`, and restore the captured slug even
# when it is unchanged: they always count as namespace mutations.
class RevertEditMaterial(Operation):
    """Revert a material to its pre-PR state using the captured pre_state snapshot."""

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        mat_id = resolve(str(op["material_id"]), id_map)
        pre = op.get("pre_state", {})
        mat = await db.scalar(
            select(Material).where(Material.id == mat_id).options(selectinload(Material.tags))
        )
        if not mat:
            raise NotFoundError("Material not found")

        mat.title = pre["title"]
        mat.slug = pre["slug"]
        mat.type = pre["type"]
        mat.description = pre.get("description")
        mat.metadata_ = pre.get("metadata", {})

        if "tags" in pre:
            await get_or_create_tags(db, pre["tags"])
            normalized = [t.strip().lower() for t in pre["tags"] if t.strip()]
            if normalized:
                tag_result = await db.execute(select(Tag).where(Tag.name.in_(normalized)))
                mat.tags = list(tag_result.scalars().all())
            else:
                mat.tags = []

        if pre.get("prev_version_number") is not None:
            versions_to_drop = await db.scalars(
                select(MaterialVersion).where(
                    MaterialVersion.material_id == mat.id,
                    MaterialVersion.version_number > pre["prev_version_number"],
                )
            )
            for v in versions_to_drop:
                await db.delete(v)

            mat.current_version = pre["prev_version_number"]

        await db.flush()
        if "tags" in pre:
            await prune_orphan_tags(db)

        enqueue_index_once(db, JobKind.INDEX_MATERIAL, mat.id)

        return mat.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return "pre_state" in op


class RevertEditDirectory(Operation):
    """Revert a directory to its pre-PR state."""

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        await acquire_directory_tree_lock(db)

        dir_id = resolve(str(op["directory_id"]), id_map)
        pre = op.get("pre_state", {})
        d = await db.scalar(
            select(Directory).where(Directory.id == dir_id).options(selectinload(Directory.tags))
        )
        if not d:
            raise NotFoundError("Directory not found")

        name_changed = d.name != pre["name"]
        await assert_directory_slug_available(db, d.parent_id, pre["slug"], exclude_id=d.id)
        d.name = pre["name"]
        d.slug = pre["slug"]
        d.type = pre["type"]
        d.description = pre.get("description")
        d.metadata_ = pre.get("metadata", {})

        if "tags" in pre:
            await get_or_create_tags(db, pre["tags"])
            normalized = [t.strip().lower() for t in pre["tags"] if t.strip()]
            if normalized:
                tag_result = await db.execute(select(Tag).where(Tag.name.in_(normalized)))
                d.tags = list(tag_result.scalars().all())
            else:
                d.tags = []

        await db.flush()
        if "tags" in pre:
            await prune_orphan_tags(db)

        if name_changed:
            await enqueue_reindex_directory_recursive(db, d.id)
        else:
            enqueue_index_once(db, JobKind.INDEX_DIRECTORY, d.id)

        return d.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return "pre_state" in op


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
            prev_dir = uuid.UUID(pre["prev_directory_id"]) if pre.get("prev_directory_id") else None
            if prev_dir is not None:
                live_parent = await db.scalar(
                    select(Directory.id).where(
                        Directory.id == prev_dir, Directory.deleted_at.is_(None)
                    )
                )
                if live_parent is None:
                    raise NotFoundError("Parent directory not found")
            mat.directory_id = prev_dir
            mat.slug = pre.get("prev_slug") or await unique_material_slug(
                db, prev_dir, mat.title, exclude_id=mat.id
            )
            await db.flush()
            enqueue_index_once(db, JobKind.INDEX_MATERIAL, mat.id)
            return mat.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True
