"""The forward move of a material or a directory."""

import typing
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError, NotFoundError
from app.core.events.coalesce import JobKind
from app.models.directory import Directory
from app.models.material import Material
from app.models.pull_request import PullRequest
from app.services.pr.contracts import ForwardOperation
from app.services.pr.hierarchy import (
    acquire_directory_tree_lock,
    assert_directory_slug_available,
    enqueue_index_once,
    enqueue_reindex_directory_recursive,
    unique_material_slug,
    validate_directory_parent,
)
from app.services.pr.payload import resolve


class MoveItem(ForwardOperation):
    requires_pre_state = True

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        target_id = resolve(str(op["target_id"]), id_map)
        if target_id is None:
            raise BadRequestError("Move target is required")

        if op["target_type"] == "directory":
            await acquire_directory_tree_lock(db)
            dir_obj = await db.scalar(select(Directory).where(Directory.id == target_id))
            if not dir_obj:
                raise NotFoundError("Directory not found")
            new_parent_id = resolve(
                str(op["new_parent_id"]) if op.get("new_parent_id") else None, id_map
            )
            await validate_directory_parent(db, target_id, new_parent_id)
            await assert_directory_slug_available(
                db, new_parent_id, dir_obj.slug, exclude_id=dir_obj.id
            )
            dir_obj.parent_id = new_parent_id
            await db.flush()
            # Moving a directory changes ancestor_path for the whole subtree.
            await enqueue_reindex_directory_recursive(db, dir_obj.id)
            return dir_obj.id
        else:
            await acquire_directory_tree_lock(db)
            mat = await db.scalar(
                select(Material).where(Material.id == target_id, Material.deleted_at.is_(None))
            )
            if not mat:
                raise NotFoundError("Material not found")
            new_parent = resolve(
                str(op["new_parent_id"]) if op.get("new_parent_id") else None, id_map
            )
            if new_parent is not None:
                parent_dir = await db.scalar(
                    select(Directory.id).where(
                        Directory.id == new_parent, Directory.deleted_at.is_(None)
                    )
                )
                if parent_dir is None:
                    raise NotFoundError("Parent directory not found")
            mat.directory_id = new_parent
            # Re-slug to ensure uniqueness in new location
            mat.slug = await unique_material_slug(db, new_parent, mat.title, exclude_id=mat.id)
            await db.flush()
            enqueue_index_once(db, JobKind.INDEX_MATERIAL, mat.id)
            return mat.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True

    async def capture_pre_state(
        self, db: AsyncSession, op: dict[str, typing.Any], id_map: dict[str, uuid.UUID]
    ) -> dict[str, typing.Any] | None:
        target_id = resolve(str(op["target_id"]), id_map)
        if op["target_type"] == "directory":
            d = await db.scalar(
                select(Directory).where(Directory.id == target_id).with_for_update()
            )
            if d:
                return {
                    "target_type": "directory",
                    "prev_parent_id": str(d.parent_id) if d.parent_id else None,
                }
        else:
            mat = await db.scalar(
                select(Material).where(Material.id == target_id).with_for_update()
            )
            if mat:
                return {
                    "target_type": "material",
                    "prev_directory_id": str(mat.directory_id) if mat.directory_id else None,
                    "prev_slug": mat.slug,
                }

        return None

    def reverse(self, enriched: dict[str, typing.Any]) -> dict[str, typing.Any]:
        return {
            "op": "move_item",
            "target_id": enriched.get("result_id"),
            "target_type": enriched.get("target_type"),
            "pre_state": enriched.get("pre_state"),
        }
