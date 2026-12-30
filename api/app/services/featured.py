"""Featured items: listing, creation, edition and removal."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.common.exceptions import BadRequestError, NotFoundError
from app.models.directory import Directory
from app.models.featured import FeaturedItem
from app.models.material import Material, MaterialVersion
from app.schemas.directory import DirectoryOut
from app.schemas.featured import FeaturedItemCreate, FeaturedItemUpdate
from app.schemas.home import FeaturedItemOut
from app.schemas.material import MaterialDetail
from app.services.directory import get_directory_paths
from app.services.material import material_orm_to_dict


async def _query_featured_rows(
    db: AsyncSession,
    *,
    featured_id: uuid.UUID | None = None,
    order_by_start: bool = False,
) -> Sequence[Any]:
    stmt = (
        select(FeaturedItem, Material, MaterialVersion, Directory)
        .outerjoin(Material, FeaturedItem.material_id == Material.id)
        .outerjoin(
            MaterialVersion,
            (Material.id == MaterialVersion.material_id)
            & (Material.current_version == MaterialVersion.version_number),
        )
        .outerjoin(Directory, FeaturedItem.directory_id == Directory.id)
        .options(selectinload(Directory.tags))
    )
    if featured_id is not None:
        stmt = stmt.where(FeaturedItem.id == featured_id)
    if order_by_start:
        stmt = stmt.order_by(FeaturedItem.start_at.desc())

    result = await db.execute(stmt)
    return result.all()


async def _rows_to_featured_out(
    db: AsyncSession,
    rows: Sequence[Any],
) -> list[FeaturedItemOut]:
    if not rows:
        return []

    staged_materials: list[tuple[FeaturedItem, dict[str, Any]]] = []
    staged_directories: list[tuple[FeaturedItem, Directory]] = []
    mat_dir_ids: set[uuid.UUID] = set()
    boost_dir_ids: set[uuid.UUID] = set()

    for featured, material, version, directory in rows:
        if material:
            mat_dict: dict[str, Any] = material_orm_to_dict(material, current_version=version)
            if material.directory_id:
                mat_dir_ids.add(material.directory_id)
            staged_materials.append((featured, mat_dict))
        elif directory:
            boost_dir_ids.add(directory.id)
            staged_directories.append((featured, directory))

    all_dir_ids = mat_dir_ids | boost_dir_ids
    paths = await get_directory_paths(db, all_dir_ids)

    out: list[FeaturedItemOut] = []
    for featured, mat_dict in staged_materials:
        mat_dict["directory_path"] = paths.get(mat_dict["directory_id"])
        out.append(
            FeaturedItemOut(
                id=featured.id,
                material=MaterialDetail.model_validate(mat_dict),
                directory=None,
                title=featured.title,
                description=featured.description,
                start_at=featured.start_at,
                end_at=featured.end_at,
                priority=featured.priority,
            )
        )

    for featured, directory in staged_directories:
        dir_dict = {
            "id": directory.id,
            "parent_id": directory.parent_id,
            "name": directory.name,
            "slug": directory.slug,
            "type": directory.type,
            "description": directory.description,
            "metadata_": directory.metadata_,
            "sort_order": directory.sort_order,
            "tags": directory.tags,
            "full_path": paths.get(directory.id),
            "created_at": directory.created_at,
        }
        out.append(
            FeaturedItemOut(
                id=featured.id,
                material=None,
                directory=DirectoryOut.model_validate(dir_dict),
                title=featured.title,
                description=featured.description,
                start_at=featured.start_at,
                end_at=featured.end_at,
                priority=featured.priority,
            )
        )

    row_id_order = {row[0].id: i for i, row in enumerate(rows)}
    out.sort(key=lambda x: row_id_order.get(x.id, 9999))
    return out


async def list_featured(db: AsyncSession) -> list[FeaturedItemOut]:
    rows = await _query_featured_rows(db, order_by_start=True)
    return await _rows_to_featured_out(db, rows)


async def create_featured(
    db: AsyncSession, body: FeaturedItemCreate, *, created_by: uuid.UUID
) -> FeaturedItemOut:
    if body.end_at <= body.start_at:
        raise BadRequestError("end_at must be after start_at")

    if not body.material_id and not body.directory_id:
        raise BadRequestError("Either material_id or directory_id must be provided")
    if body.material_id and body.directory_id:
        raise BadRequestError(
            "Cannot boost both a material and a directory in a single featured item"
        )

    if body.material_id:
        material_exists = await db.scalar(
            select(func.count()).select_from(Material).where(Material.id == body.material_id)
        )
        if not material_exists:
            raise NotFoundError("Material not found")
    else:
        directory_exists = await db.scalar(
            select(func.count()).select_from(Directory).where(Directory.id == body.directory_id)
        )
        if not directory_exists:
            raise NotFoundError("Directory not found")

    featured = FeaturedItem(
        id=uuid.uuid4(),
        material_id=body.material_id,
        directory_id=body.directory_id,
        title=body.title,
        description=body.description,
        start_at=body.start_at,
        end_at=body.end_at,
        priority=body.priority,
        created_by=created_by,
    )
    db.add(featured)
    await db.flush()

    rows = await _query_featured_rows(db, featured_id=featured.id)
    if not rows:
        raise NotFoundError("Featured item not found after creation")
    result = await _rows_to_featured_out(db, rows)
    return result[0]


async def update_featured(
    db: AsyncSession, featured_id: uuid.UUID, body: FeaturedItemUpdate
) -> FeaturedItemOut:
    featured = await db.scalar(select(FeaturedItem).where(FeaturedItem.id == featured_id))
    if not featured:
        raise NotFoundError("Featured item not found")

    if body.title is not None:
        featured.title = body.title
    if body.description is not None:
        featured.description = body.description
    if body.start_at is not None:
        featured.start_at = body.start_at
    if body.end_at is not None:
        featured.end_at = body.end_at
    if body.priority is not None:
        featured.priority = body.priority
    if body.material_id is not None:
        featured.material_id = body.material_id
    if body.directory_id is not None:
        featured.directory_id = body.directory_id

    if not featured.material_id and not featured.directory_id:
        raise BadRequestError("Either material_id or directory_id must be provided")
    if featured.material_id and featured.directory_id:
        raise BadRequestError(
            "Cannot boost both a material and a directory in a single featured item"
        )

    if featured.end_at <= featured.start_at:
        raise BadRequestError("end_at must be after start_at")

    await db.flush()

    rows = await _query_featured_rows(db, featured_id=featured_id)
    if not rows:
        raise NotFoundError("Featured item not found after update")
    result = await _rows_to_featured_out(db, rows)
    return result[0]


async def delete_featured(db: AsyncSession, featured_id: uuid.UUID) -> None:
    featured = await db.scalar(select(FeaturedItem).where(FeaturedItem.id == featured_id))
    if not featured:
        raise NotFoundError("Featured item not found")

    await db.delete(featured)
    await db.flush()
