from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.natural_sorting import natural_sort_key
from app.core.database.database import get_db
from app.dependencies.auth import require_moderator
from app.models.directory import Directory
from app.models.flag import Flag
from app.models.material import Material
from app.models.pull_request import PRStatus, PullRequest
from app.models.user import User
from app.schemas.featured import FeaturedItemCreate, FeaturedItemUpdate
from app.schemas.home import FeaturedItemOut
from app.services import featured as featured_service

router = APIRouter(prefix="/api/moderator", tags=["moderator"])


@router.get("/stats")
async def moderator_stats(
    _user: Annotated[User, Depends(require_moderator())],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    user_count = await db.scalar(select(func.count()).select_from(User)) or 0
    material_count = await db.scalar(select(func.count()).select_from(Material)) or 0
    open_pr_count = (
        await db.scalar(
            select(func.count()).select_from(PullRequest).where(PullRequest.status == PRStatus.OPEN)
        )
        or 0
    )
    open_flag_count = (
        await db.scalar(select(func.count()).select_from(Flag).where(Flag.status == "open")) or 0
    )
    return {
        "user_count": user_count,
        "material_count": material_count,
        "open_pr_count": open_pr_count,
        "open_flag_count": open_flag_count,
    }


@router.get("/directories")
async def moderator_list_directories(
    _user: Annotated[User, Depends(require_moderator())],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict[str, Any]]:
    result = await db.execute(select(Directory))
    dirs = sorted(
        result.scalars().all(),
        key=lambda d: (d.sort_order, natural_sort_key(d.name)),
    )
    return [
        {
            "id": str(d.id),
            "name": d.name,
            "slug": d.slug,
            "type": d.type.value if d.type else None,
            "parent_id": str(d.parent_id) if d.parent_id else None,
        }
        for d in dirs
    ]


@router.get("/featured", response_model=list[FeaturedItemOut])
async def moderator_list_featured(
    _user: Annotated[User, Depends(require_moderator())],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[FeaturedItemOut]:
    return await featured_service.list_featured(db)


@router.post("/featured", response_model=FeaturedItemOut, status_code=201)
async def moderator_create_featured(
    _user: Annotated[User, Depends(require_moderator())],
    db: Annotated[AsyncSession, Depends(get_db)],
    body: Annotated[FeaturedItemCreate, Body()],
) -> FeaturedItemOut:
    return await featured_service.create_featured(db, body, created_by=_user.id)


@router.patch("/featured/{featured_id}", response_model=FeaturedItemOut)
async def moderator_update_featured(
    featured_id: uuid.UUID,
    _user: Annotated[User, Depends(require_moderator())],
    db: Annotated[AsyncSession, Depends(get_db)],
    body: Annotated[FeaturedItemUpdate, Body()],
) -> FeaturedItemOut:
    return await featured_service.update_featured(db, featured_id, body)


@router.delete("/featured/{featured_id}")
async def moderator_delete_featured(
    featured_id: uuid.UUID,
    _user: Annotated[User, Depends(require_moderator())],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, str]:
    await featured_service.delete_featured(db, featured_id)
    return {"status": "ok"}
