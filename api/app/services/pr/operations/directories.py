"""Forward operations on directories."""

import typing
import uuid
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.core.common.exceptions import NotFoundError
from app.core.database.post_commit import PostCommitKey
from app.core.events.coalesce import JobKind
from app.models.directory import Directory
from app.models.material import Material
from app.models.pull_request import PullRequest
from app.models.tag import Tag
from app.services.pr.contracts import ForwardOperation
from app.services.pr.hierarchy import (
    acquire_directory_tree_lock,
    enqueue_deindex_directory_recursive,
    enqueue_index_once,
    enqueue_reindex_directory_recursive,
    unique_directory_slug,
)
from app.services.pr.operations.materials import soft_delete_material_tree
from app.services.pr.payload import resolve
from app.services.tag import get_or_create_tags, prune_orphan_tags


async def _soft_delete_directory_tree(db: AsyncSession, directory_id: uuid.UUID) -> None:
    """Soft-delete a directory and its entire subtree (children, materials, versions)."""
    now = datetime.now(UTC)

    dir_cte = (
        select(Directory.id)
        .where(Directory.id == directory_id)
        .cte(name="soft_del_dirs", recursive=True)
    )
    dir_alias = aliased(Directory)
    dir_cte = dir_cte.union_all(
        select(dir_alias.id)
        .join(dir_cte, dir_alias.parent_id == dir_cte.c.id)
        .where(dir_alias.deleted_at.is_(None))
    )
    all_dir_ids = (await db.scalars(select(dir_cte.c.id))).all()

    await db.execute(
        update(Directory)
        .where(Directory.id.in_(all_dir_ids), Directory.deleted_at.is_(None))
        .values(deleted_at=now)
    )
    broadcasts = db.info.setdefault(PostCommitKey.SSE, [])
    for did in all_dir_ids:
        broadcasts.append((str(did), {"type": "directory_deleted"}))

    mat_rows = (
        await db.scalars(select(Material).where(Material.directory_id.in_(all_dir_ids)))
    ).all()
    for mat in mat_rows:
        await soft_delete_material_tree(db, mat)


class CreateDirectory(ForwardOperation):
    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        await acquire_directory_tree_lock(db)
        tags = op.get("tags", [])
        tag_objs = []
        if tags:
            await get_or_create_tags(db, tags)
            normalized = [t.strip().lower() for t in tags if t.strip()]
            tag_result = await db.execute(select(Tag).where(Tag.name.in_(normalized)))
            tag_objs = list(tag_result.scalars().all())

        dir_id = uuid.uuid4()
        parent_id = resolve(str(op["parent_id"]) if op.get("parent_id") else None, id_map)
        if parent_id is not None:
            parent_dir = await db.scalar(
                select(Directory.id).where(
                    Directory.id == parent_id, Directory.deleted_at.is_(None)
                )
            )
            if parent_dir is None:
                raise NotFoundError("Parent directory not found")
        dir_slug = await unique_directory_slug(db, parent_id, op["name"])
        d = Directory(
            id=dir_id,
            name=op["name"],
            slug=dir_slug,
            type=op.get("type", "folder"),
            description=op.get("description"),
            parent_id=parent_id,
            tags=tag_objs,
            metadata_=op.get("metadata", {}),
            created_by=pr.author_id,
        )
        db.add(d)
        await db.flush()

        broadcasts = db.info.setdefault(PostCommitKey.SSE, [])
        parent_topic = str(d.parent_id) if d.parent_id else "root"
        broadcasts.append(
            (parent_topic, {"type": "child_added", "kind": "directory", "id": str(d.id)})
        )

        enqueue_index_once(db, JobKind.INDEX_DIRECTORY, d.id)

        return dir_id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True

    async def capture_pre_state(
        self, db: AsyncSession, op: dict[str, typing.Any], id_map: dict[str, uuid.UUID]
    ) -> dict[str, typing.Any] | None:
        return None

    def reverse(self, enriched: dict[str, typing.Any]) -> dict[str, typing.Any]:
        return {"op": "delete_directory", "directory_id": enriched.get("result_id")}


class EditDirectory(ForwardOperation):
    requires_pre_state = True

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        if op.get("name") is not None:
            await acquire_directory_tree_lock(db)

        dir_id = resolve(str(op["directory_id"]), id_map)
        dir_obj = await db.scalar(
            select(Directory).where(Directory.id == dir_id).options(selectinload(Directory.tags))
        )
        if not dir_obj:
            raise NotFoundError("Directory not found")

        name_or_slug_changed = op.get("name") is not None
        if op.get("name") is not None:
            dir_obj.name = op["name"]
            dir_obj.slug = await unique_directory_slug(
                db, dir_obj.parent_id, op["name"], exclude_id=dir_obj.id
            )
        if op.get("type") is not None:
            dir_obj.type = op["type"]
        if op.get("description") is not None:
            dir_obj.description = op["description"]
        if op.get("tags") is not None:
            await get_or_create_tags(db, op["tags"])
            normalized = [t.strip().lower() for t in op["tags"] if t.strip()]
            tag_result = await db.execute(select(Tag).where(Tag.name.in_(normalized)))
            dir_obj.tags = list(tag_result.scalars().all())
        if op.get("metadata") is not None:
            dir_obj.metadata_ = op["metadata"]

        await db.flush()
        if op.get("tags") is not None:
            await prune_orphan_tags(db)

        if name_or_slug_changed:
            # Rename propagates ancestor_path to all descendants — reindex the whole subtree.
            await enqueue_reindex_directory_recursive(db, dir_obj.id)
        else:
            enqueue_index_once(db, JobKind.INDEX_DIRECTORY, dir_obj.id)

        return dir_obj.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return op.get("name") is not None or "pre_state" in op

    async def capture_pre_state(
        self, db: AsyncSession, op: dict[str, typing.Any], id_map: dict[str, uuid.UUID]
    ) -> dict[str, typing.Any] | None:
        dir_id = resolve(str(op["directory_id"]), id_map)
        d = await db.scalar(
            select(Directory)
            .where(Directory.id == dir_id)
            .options(selectinload(Directory.tags))
            .with_for_update()
        )
        if not d:
            return None
        return {
            "name": d.name,
            "slug": d.slug,
            "type": d.type,
            "description": d.description,
            "metadata": d.metadata_,
            "tags": [t.name for t in d.tags],
            "parent_id": str(d.parent_id) if d.parent_id else None,
        }

    def reverse(self, enriched: dict[str, typing.Any]) -> dict[str, typing.Any]:
        return {
            "op": "edit_directory",
            "directory_id": enriched.get("result_id"),
            "pre_state": enriched.get("pre_state"),
        }


class DeleteDirectory(ForwardOperation):
    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        await acquire_directory_tree_lock(db)
        dir_id = resolve(str(op["directory_id"]), id_map)
        dir_obj = await db.scalar(
            select(Directory).where(Directory.id == dir_id, Directory.deleted_at.is_(None))
        )
        if not dir_obj:
            raise NotFoundError("Directory not found")

        deleted_id = dir_obj.id
        parent_id = dir_obj.parent_id

        await enqueue_deindex_directory_recursive(db, deleted_id)
        await _soft_delete_directory_tree(db, deleted_id)

        parent_topic = str(parent_id) if parent_id else "root"
        db.info.setdefault(PostCommitKey.SSE, []).append(
            (parent_topic, {"type": "child_removed", "kind": "directory", "id": str(deleted_id)})
        )

        return deleted_id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True

    async def capture_pre_state(
        self, db: AsyncSession, op: dict[str, typing.Any], id_map: dict[str, uuid.UUID]
    ) -> dict[str, typing.Any] | None:
        return None

    def reverse(self, enriched: dict[str, typing.Any]) -> dict[str, typing.Any]:
        return {"op": "undelete_directory", "directory_id": enriched.get("result_id")}
