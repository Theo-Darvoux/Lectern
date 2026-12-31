"""Forward operations on materials, and the soft delete of a material tree."""

import typing
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.common.exceptions import ConflictError, NotFoundError
from app.core.database.post_commit import PostCommitKey
from app.core.events.coalesce import JobKind
from app.models.directory import Directory
from app.models.material import Material, MaterialVersion
from app.models.pull_request import PullRequest
from app.services.pr.contracts import ForwardOperation
from app.services.pr.hierarchy import (
    acquire_directory_tree_lock,
    enqueue_deindex_material_recursive,
    enqueue_index_once,
    unique_material_slug,
)
from app.services.pr.payload import edited_fields, resolve
from app.services.pr.versions import _make_version_for_file
from app.services.tag import prune_orphan_tags, resolve_tags


def _inline_attachment_id(material_id: uuid.UUID, index: int) -> uuid.UUID:
    """Id of the nth `attachments` entry, so that a revert can tell it from later ones."""
    return uuid.uuid5(material_id, f"attachment-{index}")


async def soft_delete_material_tree(
    db: AsyncSession, mat: Material, now: datetime | None = None
) -> None:
    """Soft-delete a material and all its attachments, with the same `deleted_at`."""
    now = now or datetime.now(UTC)
    mat.deleted_at = now

    broadcasts = db.info.setdefault(PostCommitKey.SSE, [])
    broadcasts.append((str(mat.id), {"type": "material_deleted"}))
    parent_topic = str(mat.directory_id) if mat.directory_id else "root"
    broadcasts.append(
        (parent_topic, {"type": "child_removed", "kind": "material", "id": str(mat.id)})
    )

    versions = await db.scalars(
        select(MaterialVersion).where(MaterialVersion.material_id == mat.id)
    )
    for v in versions:
        v.deleted_at = now

    att_mats = (
        await db.scalars(select(Material).where(Material.parent_material_id == mat.id))
    ).all()
    for att in att_mats:
        att.deleted_at = now
        broadcasts.append((str(att.id), {"type": "material_deleted"}))
        att_versions = await db.scalars(
            select(MaterialVersion).where(MaterialVersion.material_id == att.id)
        )
        for av in att_versions:
            av.deleted_at = now


class CreateMaterial(ForwardOperation):
    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        tag_objs = await resolve_tags(db, op.get("tags", []))

        mat_id = uuid.uuid4()
        directory_id = resolve(
            str(op.get("directory_id")) if op.get("directory_id") else None, id_map
        )
        if directory_id is not None:
            parent_dir = await db.scalar(
                select(Directory.id).where(
                    Directory.id == directory_id, Directory.deleted_at.is_(None)
                )
            )
            if parent_dir is None:
                raise NotFoundError("Parent directory not found")

        parent_material_id = resolve(
            str(op["parent_material_id"]) if op.get("parent_material_id") else None, id_map
        )
        if parent_material_id is not None:
            parent_mat = await db.scalar(
                select(Material).where(
                    Material.id == parent_material_id, Material.deleted_at.is_(None)
                )
            )
            if parent_mat is None:
                raise NotFoundError("Parent material not found")
            # An attachment is always in the directory of its document.
            directory_id = parent_mat.directory_id

        slug = await unique_material_slug(db, directory_id, op["title"])
        m = Material(
            id=mat_id,
            directory_id=directory_id,
            title=op["title"],
            slug=slug,
            description=op.get("description"),
            type=op["type"],
            parent_material_id=parent_material_id,
            author_id=pr.author_id,
            is_anonymous=pr.is_anonymous,
            metadata_=op.get("metadata", {}),
            tags=tag_objs,
        )
        db.add(m)
        await db.flush()

        broadcasts = db.info.setdefault(PostCommitKey.SSE, [])
        parent_topic = str(m.directory_id) if m.directory_id else "root"
        broadcasts.append(
            (parent_topic, {"type": "child_added", "kind": "material", "id": str(m.id)})
        )

        if op.get("file_key"):
            await _make_version_for_file(
                db,
                file_key=str(op["file_key"]),
                payload=op,
                material_id=m.id,
                version_number=1,
                author_id=pr.author_id,
                pr_id=pr.id,
                is_anonymous=pr.is_anonymous,
            )

        for index, att in enumerate(op.get("attachments") or []):
            att_tags = await resolve_tags(db, att.get("tags", []))
            att_slug = await unique_material_slug(db, directory_id, att["title"])
            att_m = Material(
                id=_inline_attachment_id(m.id, index),
                directory_id=directory_id,
                title=att["title"],
                slug=att_slug,
                type=att["type"],
                parent_material_id=m.id,
                author_id=pr.author_id,
                is_anonymous=pr.is_anonymous,
                tags=att_tags,
                metadata_=att.get("metadata", {}),
            )
            db.add(att_m)
            await db.flush()
            enqueue_index_once(db, JobKind.INDEX_MATERIAL, att_m.id)

            if att.get("file_key"):
                await _make_version_for_file(
                    db,
                    file_key=str(att["file_key"]),
                    payload=att,
                    material_id=att_m.id,
                    version_number=1,
                    author_id=pr.author_id,
                    pr_id=pr.id,
                    is_anonymous=pr.is_anonymous,
                )

        # External object metadata/copies are complete before entering the global
        # hierarchy critical section. Re-read the authoritative parents under the
        # transaction lock so a concurrent soft-delete cannot leave a live child.
        await acquire_directory_tree_lock(db)
        if directory_id is not None:
            parent_dir = await db.scalar(
                select(Directory.id).where(
                    Directory.id == directory_id, Directory.deleted_at.is_(None)
                )
            )
            if parent_dir is None:
                raise NotFoundError("Parent directory not found")
        if parent_material_id is not None:
            parent_mat = await db.scalar(
                select(Material.id).where(
                    Material.id == parent_material_id, Material.deleted_at.is_(None)
                )
            )
            if parent_mat is None:
                raise NotFoundError("Parent material not found")

        enqueue_index_once(db, JobKind.INDEX_MATERIAL, mat_id)

        return mat_id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True

    async def capture_pre_state(
        self, db: AsyncSession, op: dict[str, typing.Any], id_map: dict[str, uuid.UUID]
    ) -> dict[str, typing.Any] | None:
        return None

    def reverse(self, enriched: dict[str, typing.Any]) -> dict[str, typing.Any]:
        reverse: dict[str, typing.Any] = {
            "op": "delete_material",
            "material_id": enriched.get("result_id"),
        }
        if attachments := enriched.get("attachments"):
            material_id = uuid.UUID(str(enriched["result_id"]))
            reverse["attachment_ids"] = [
                str(_inline_attachment_id(material_id, index)) for index in range(len(attachments))
            ]
        return reverse


class EditMaterial(ForwardOperation):
    requires_pre_state = True

    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        mat_id = resolve(str(op["material_id"]), id_map)
        mat = await db.scalar(
            select(Material).where(Material.id == mat_id).options(selectinload(Material.tags))
        )
        if not mat:
            raise NotFoundError("Material not found")

        if op.get("title") is not None:
            mat.title = op["title"]
            mat.slug = await unique_material_slug(
                db, mat.directory_id, op["title"], exclude_id=mat.id
            )
        if op.get("type") is not None:
            mat.type = op["type"]
        if op.get("description") is not None:
            mat.description = op["description"]
        if op.get("tags") is not None:
            mat.tags = await resolve_tags(db, op["tags"])
            await db.flush()
            await prune_orphan_tags(db)
        if op.get("metadata") is not None:
            mat.metadata_ = op["metadata"]

        if op.get("file_key"):
            # Optimistic locking: fetch the current head version before mutation.
            # Only enforced when the PR payload includes version_lock.
            _latest_mv = await db.scalar(
                select(MaterialVersion)
                .where(MaterialVersion.material_id == mat.id)
                .order_by(MaterialVersion.version_number.desc())
                .limit(1)
            )
            if "version_lock" in op and _latest_mv is not None:
                if _latest_mv.version_lock != op["version_lock"]:
                    raise ConflictError(
                        f"Optimistic lock conflict on material {mat.id}: "
                        f"expected version_lock={op['version_lock']}, "
                        f"found {_latest_mv.version_lock}. "
                        "Another edit was applied after this PR was submitted."
                    )

            _next_version_lock = (_latest_mv.version_lock + 1) if _latest_mv is not None else 0
            mat.current_version += 1

            await _make_version_for_file(
                db,
                file_key=str(op["file_key"]),
                payload=op,
                material_id=mat.id,
                version_number=mat.current_version,
                author_id=pr.author_id,
                pr_id=pr.id,
                is_anonymous=pr.is_anonymous,
                diff_summary=op.get("diff_summary"),
                version_lock=_next_version_lock,
            )

        parent_topic = str(mat.directory_id) if mat.directory_id else "root"
        broadcasts = db.info.setdefault(PostCommitKey.SSE, [])
        broadcasts.append(
            (parent_topic, {"type": "child_updated", "kind": "material", "id": str(mat.id)})
        )
        # Also notify clients viewing the material directly so they drop any cached
        # file URL and re-fetch the new version's content.
        broadcasts.append((str(mat.id), {"type": "material_updated", "id": str(mat.id)}))

        enqueue_index_once(db, JobKind.INDEX_MATERIAL, mat.id)

        return mat.id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return op.get("title") is not None or "pre_state" in op

    async def capture_pre_state(
        self, db: AsyncSession, op: dict[str, typing.Any], id_map: dict[str, uuid.UUID]
    ) -> dict[str, typing.Any] | None:
        mat_id = resolve(str(op["material_id"]), id_map)
        mat = await db.scalar(
            select(Material)
            .where(Material.id == mat_id)
            .options(selectinload(Material.tags))
            .with_for_update()
        )
        if not mat:
            return None
        pre: dict[str, typing.Any] = {
            "title": mat.title,
            "slug": mat.slug,
            "type": mat.type,
            "description": mat.description,
            "metadata": mat.metadata_,
            "tags": [t.name for t in mat.tags],
            "current_version": mat.current_version,
            "directory_id": str(mat.directory_id) if mat.directory_id else None,
        }
        if op.get("file_key"):
            latest_mv = await db.scalar(
                select(MaterialVersion)
                .where(MaterialVersion.material_id == mat.id)
                .order_by(MaterialVersion.version_number.desc())
                .limit(1)
            )
            if latest_mv:
                pre["prev_version_number"] = latest_mv.version_number
                pre["prev_file_key"] = latest_mv.file_key
                pre["prev_file_name"] = latest_mv.file_name
                pre["prev_cas_sha256"] = latest_mv.cas_sha256
        return pre

    def reverse(self, enriched: dict[str, typing.Any]) -> dict[str, typing.Any]:
        return {
            "op": "edit_material",
            "material_id": enriched.get("result_id"),
            "pre_state": enriched.get("pre_state"),
            "edited": edited_fields(enriched, "title", "type", "description", "metadata", "tags"),
            "added_version": bool(enriched.get("file_key")),
        }


class DeleteMaterial(ForwardOperation):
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
            select(Material).where(Material.id == mat_id, Material.deleted_at.is_(None))
        )
        if not mat:
            raise NotFoundError("Material not found")

        deleted_id = mat.id

        await enqueue_deindex_material_recursive(db, deleted_id)
        await soft_delete_material_tree(db, mat)

        return deleted_id

    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        return True

    async def capture_pre_state(
        self, db: AsyncSession, op: dict[str, typing.Any], id_map: dict[str, uuid.UUID]
    ) -> dict[str, typing.Any] | None:
        return None

    def reverse(self, enriched: dict[str, typing.Any]) -> dict[str, typing.Any]:
        return {"op": "undelete_material", "material_id": enriched.get("result_id")}
