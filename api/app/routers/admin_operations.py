from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError
from app.core.database.database import get_db
from app.core.database.post_commit import add_post_commit_job
from app.dependencies.auth import require_moderator, require_role
from app.models.content_status import ContentStatus
from app.models.directory import Directory
from app.models.material import Material
from app.models.user import ADMIN_ROLES, GUEST_EMAIL, User, UserRole
from app.services.account_data import hard_delete_user
from app.services.admin_overview import build_admin_overview
from app.services.auth import (
    change_user_role,
    ensure_admin_removal_safe,
    lock_admin_authority_change,
)
from app.services.directory import get_directory_paths
from app.services.notification import notify_user

router = APIRouter(prefix="/api/admin", tags=["admin"])

AdminUser = Annotated[User, Depends(require_role(*ADMIN_ROLES))]
StaffUser = Annotated[User, Depends(require_moderator())]


class BulkUserActionIn(BaseModel):
    user_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    action: Literal["approve", "reject", "set_role", "delete"]
    role: UserRole | None = None


class ContentStatusUpdateIn(BaseModel):
    material_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    directory_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    status: ContentStatus


def _dedupe_ids(values: list[uuid.UUID]) -> list[uuid.UUID]:
    return list(dict.fromkeys(values))


def _browse_path(material: Material, directory_paths: dict[uuid.UUID, str]) -> str:
    if material.directory_id:
        parent = directory_paths.get(material.directory_id)
        if parent:
            return f"/browse/{parent}/{material.slug}"
    return f"/browse/{material.slug}"


@router.get("/overview")
async def admin_operational_overview(
    _user: Annotated[User, Depends(require_moderator())],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    return await build_admin_overview(db, is_admin=_user.role in ADMIN_ROLES)


@router.post("/users/bulk")
async def admin_bulk_users(
    body: Annotated[BulkUserActionIn, Body()],
    _user: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    if body.action == "set_role":
        if body.role is None:
            raise BadRequestError("role is required for set_role")
        if body.role == UserRole.PENDING:
            raise BadRequestError("PENDING can only be entered through account approval")
        if body.role == UserRole.GUEST:
            raise BadRequestError("The guest role is reserved for the shared guest account")

    updated: list[str] = []
    skipped: list[dict[str, str]] = []

    for user_id in _dedupe_ids(body.user_ids):
        if user_id == _user.id:
            skipped.append({"id": str(user_id), "reason": "Cannot bulk-change your own account"})
            continue

        _, target = await lock_admin_authority_change(
            db,
            _user.id,
            user_id,
            expected_auth_generation=_user.auth_generation,
        )
        if target is None:
            skipped.append({"id": str(user_id), "reason": "User not found"})
            continue
        if target.email == GUEST_EMAIL:
            skipped.append({"id": str(user_id), "reason": "Shared guest account"})
            continue

        if body.action == "approve":
            if target.role != UserRole.PENDING:
                skipped.append({"id": str(user_id), "reason": "User is not pending"})
                continue
            target.role = UserRole.STUDENT
            target.auth_generation += 1
            await db.flush()
            await notify_user(
                db,
                target.id,
                notification_type="access_approved",
                title="Access approved",
                body="Your account has been approved. Welcome!",
                link="/",
            )
        elif body.action == "reject":
            if target.role != UserRole.PENDING:
                skipped.append({"id": str(user_id), "reason": "User is not pending"})
                continue
            await hard_delete_user(db, target)
        elif body.action == "set_role":
            assert body.role is not None
            await change_user_role(db, target, body.role)
        elif body.action == "delete":
            if target.is_admin:
                await ensure_admin_removal_safe(db, target.id)
            await hard_delete_user(db, target)

        updated.append(str(user_id))

    return {
        "action": body.action,
        "updated": updated,
        "updated_count": len(updated),
        "skipped": skipped,
        "skipped_count": len(skipped),
    }


@router.get("/content")
async def admin_list_content(
    _user: StaffUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    status: Annotated[str | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=200)] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
) -> dict[str, object]:
    base = select(Material).where(Material.deleted_at.is_(None))

    if status:
        try:
            status_value = ContentStatus(status).value
        except ValueError as exc:
            raise BadRequestError(f"Invalid content status: {status}") from exc
        base = base.where(Material.status == status_value)

    if search:
        pattern = f"%{search.strip()}%"
        base = base.where(or_(Material.title.ilike(pattern), Material.description.ilike(pattern)))

    total = await db.scalar(select(func.count()).select_from(base.subquery())) or 0
    materials = list(
        (
            await db.scalars(
                base.order_by(Material.updated_at.desc(), Material.id.desc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        ).all()
    )
    directory_ids = {m.directory_id for m in materials if m.directory_id is not None}
    paths = await get_directory_paths(db, directory_ids)

    return {
        "items": [
            {
                "id": str(material.id),
                "title": material.title,
                "type": material.type,
                "status": material.status,
                "updated_at": material.updated_at.isoformat(),
                "total_views": material.total_views,
                "like_count": material.like_count,
                "browse_path": _browse_path(material, paths),
            }
            for material in materials
        ],
        "total": total,
        "page": page,
        "pages": max(1, (total + limit - 1) // limit),
    }


@router.patch("/content/status")
async def admin_update_content_status(
    body: Annotated[ContentStatusUpdateIn, Body()],
    _user: StaffUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    requested_mat_ids = _dedupe_ids(body.material_ids)
    requested_dir_ids = _dedupe_ids(body.directory_ids)

    if not requested_mat_ids and not requested_dir_ids:
        raise BadRequestError("Either material_ids or directory_ids must be provided")

    materials: list[Material] = []
    if requested_mat_ids:
        materials = list(
            (
                await db.scalars(
                    select(Material)
                    .where(Material.id.in_(requested_mat_ids), Material.deleted_at.is_(None))
                    .with_for_update()
                )
            ).all()
        )
        for material in materials:
            material.status = body.status.value

    directories: list[Directory] = []
    if requested_dir_ids:
        directories = list(
            (
                await db.scalars(
                    select(Directory)
                    .where(Directory.id.in_(requested_dir_ids), Directory.deleted_at.is_(None))
                    .with_for_update()
                )
            ).all()
        )
        for directory in directories:
            directory.status = body.status.value

    await db.flush()

    if materials:
        add_post_commit_job(
            db,
            ("index_materials_batch", [str(material.id) for material in materials]),
        )
    if directories:
        add_post_commit_job(
            db,
            ("index_directories_batch", [str(directory.id) for directory in directories]),
        )

    return {
        "status": body.status.value,
        "updated": [str(material.id) for material in materials],
        "updated_directories": [str(directory.id) for directory in directories],
        "updated_count": len(materials) + len(directories),
        "missing": [
            str(mat_id) for mat_id in requested_mat_ids if mat_id not in {m.id for m in materials}
        ]
        + [
            str(dir_id) for dir_id in requested_dir_ids if dir_id not in {d.id for d in directories}
        ],
    }
