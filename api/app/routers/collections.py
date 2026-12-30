import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError
from app.core.database.database import get_db
from app.dependencies.auth import CurrentUser
from app.schemas.collection import (
    CollectionDetailOut,
    CollectionItemIn,
    CollectionNameIn,
    CollectionSummaryOut,
)
from app.services import collection as collection_service
from app.services.collection import TargetType
from app.services.saved import get_collection_items

router = APIRouter(prefix="/api/collections", tags=["collections"])


@router.get("", response_model=list[CollectionSummaryOut])
async def list_collections(
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    target_type: Annotated[TargetType | None, Query()] = None,
    target_id: Annotated[uuid.UUID | None, Query()] = None,
) -> list[CollectionSummaryOut]:
    if (target_type is None) != (target_id is None):
        raise BadRequestError("target_type and target_id must be provided together")

    rows = await collection_service.list_collections_with_counts(db, user.id)

    containing: set[uuid.UUID] = set()
    if target_type is not None and target_id is not None:
        containing = await collection_service.get_collection_ids_containing(
            db, user.id, target_type, target_id
        )

    return [
        CollectionSummaryOut(
            id=collection.id,
            name=collection.name,
            item_count=item_count,
            created_at=collection.created_at,
            updated_at=collection.updated_at,
            contains_target=collection.id in containing,
        )
        for collection, item_count in rows
    ]


@router.post("", response_model=CollectionSummaryOut, status_code=status.HTTP_201_CREATED)
async def create_collection(
    data: CollectionNameIn,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CollectionSummaryOut:
    collection = await collection_service.create_collection(db, user.id, data.name)
    return CollectionSummaryOut(
        id=collection.id,
        name=collection.name,
        item_count=0,
        created_at=collection.created_at,
        updated_at=collection.updated_at,
    )


@router.get("/{collection_id}", response_model=CollectionDetailOut)
async def get_collection(
    collection_id: uuid.UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CollectionDetailOut:
    collection = await collection_service.get_owned_collection(db, user.id, collection_id)
    items = await get_collection_items(db, collection.id)
    return CollectionDetailOut(
        id=collection.id,
        name=collection.name,
        item_count=len(items),
        created_at=collection.created_at,
        updated_at=collection.updated_at,
        items=items,
    )


@router.patch("/{collection_id}", response_model=CollectionSummaryOut)
async def rename_collection(
    collection_id: uuid.UUID,
    data: CollectionNameIn,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CollectionSummaryOut:
    collection, item_count = await collection_service.rename_collection(
        db, user.id, collection_id, data.name
    )
    return CollectionSummaryOut(
        id=collection.id,
        name=collection.name,
        item_count=item_count,
        created_at=collection.created_at,
        updated_at=collection.updated_at,
    )


@router.delete("/{collection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_collection(
    collection_id: uuid.UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    await collection_service.delete_collection(db, user.id, collection_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{collection_id}/items", status_code=status.HTTP_204_NO_CONTENT)
async def add_collection_item(
    collection_id: uuid.UUID,
    data: CollectionItemIn,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    await collection_service.add_collection_item(
        db, user.id, collection_id, data.target_type, data.target_id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/{collection_id}/items/{target_type}/{target_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_collection_item(
    collection_id: uuid.UUID,
    target_type: TargetType,
    target_id: uuid.UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    await collection_service.remove_collection_item(
        db, user.id, collection_id, target_type, target_id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
