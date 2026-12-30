"""A user's collections and their items. Every lookup is scoped to the owner."""

import uuid
from collections.abc import Sequence
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import ConflictError, NotFoundError
from app.models.collection import Collection, CollectionItem
from app.models.directory import Directory
from app.models.material import Material
from app.services.saved import get_collection_items

TargetType = Literal["material", "directory"]


def _name_key(name: str) -> str:
    return " ".join(name.split()).casefold()


async def get_owned_collection(
    db: AsyncSession, user_id: uuid.UUID, collection_id: uuid.UUID
) -> Collection:
    collection = await db.scalar(
        select(Collection).where(
            Collection.id == collection_id,
            Collection.user_id == user_id,
        )
    )
    if collection is None:
        # Deliberately return 404 rather than leaking whether another user's
        # collection exists.
        raise NotFoundError("Collection not found")
    return collection


async def _ensure_unique_name(
    db: AsyncSession,
    user_id: uuid.UUID,
    name: str,
    *,
    exclude_id: uuid.UUID | None = None,
) -> None:
    stmt = select(Collection.id).where(
        Collection.user_id == user_id,
        Collection.name_key == _name_key(name),
    )
    if exclude_id is not None:
        stmt = stmt.where(Collection.id != exclude_id)
    if await db.scalar(stmt) is not None:
        raise ConflictError("A collection with this name already exists")


async def _ensure_target_exists(
    db: AsyncSession, target_type: TargetType, target_id: uuid.UUID
) -> None:
    if target_type == "material":
        exists = await db.scalar(
            select(Material.id).where(Material.id == target_id, Material.deleted_at.is_(None))
        )
    else:
        exists = await db.scalar(
            select(Directory.id).where(Directory.id == target_id, Directory.deleted_at.is_(None))
        )
    if exists is None:
        raise NotFoundError(f"{target_type.capitalize()} not found")


def _target_filter(target_type: TargetType, target_id: uuid.UUID) -> Any:
    if target_type == "material":
        return CollectionItem.material_id == target_id
    return CollectionItem.directory_id == target_id


async def list_collections_with_counts(db: AsyncSession, user_id: uuid.UUID) -> Sequence[Any]:
    """Return (collection, visible item count) rows, ordered by name."""
    visible_item_count = func.count(CollectionItem.id).filter(
        (CollectionItem.material_id.is_not(None) & Material.deleted_at.is_(None))
        | (CollectionItem.directory_id.is_not(None) & Directory.deleted_at.is_(None))
    )
    return (
        await db.execute(
            select(Collection, visible_item_count)
            .outerjoin(CollectionItem, CollectionItem.collection_id == Collection.id)
            .outerjoin(Material, Material.id == CollectionItem.material_id)
            .outerjoin(Directory, Directory.id == CollectionItem.directory_id)
            .where(Collection.user_id == user_id)
            .group_by(Collection.id)
            .order_by(func.lower(Collection.name), Collection.id)
        )
    ).all()


async def get_collection_ids_containing(
    db: AsyncSession, user_id: uuid.UUID, target_type: TargetType, target_id: uuid.UUID
) -> set[uuid.UUID]:
    return set(
        (
            await db.scalars(
                select(CollectionItem.collection_id)
                .join(Collection, Collection.id == CollectionItem.collection_id)
                .where(
                    Collection.user_id == user_id,
                    _target_filter(target_type, target_id),
                )
            )
        ).all()
    )


async def create_collection(db: AsyncSession, user_id: uuid.UUID, name: str) -> Collection:
    await _ensure_unique_name(db, user_id, name)
    collection = Collection(
        user_id=user_id,
        name=name,
        name_key=_name_key(name),
    )
    db.add(collection)
    await db.commit()
    await db.refresh(collection)
    return collection


async def rename_collection(
    db: AsyncSession, user_id: uuid.UUID, collection_id: uuid.UUID, name: str
) -> tuple[Collection, int]:
    """Commit the new name; return the collection and its item count."""
    collection = await get_owned_collection(db, user_id, collection_id)
    await _ensure_unique_name(db, user_id, name, exclude_id=collection.id)
    collection.name = name
    collection.name_key = _name_key(name)
    await db.commit()
    await db.refresh(collection)
    item_count = len(await get_collection_items(db, collection.id))
    return collection, item_count


async def delete_collection(db: AsyncSession, user_id: uuid.UUID, collection_id: uuid.UUID) -> None:
    collection = await get_owned_collection(db, user_id, collection_id)
    await db.delete(collection)
    await db.commit()


async def add_collection_item(
    db: AsyncSession,
    user_id: uuid.UUID,
    collection_id: uuid.UUID,
    target_type: TargetType,
    target_id: uuid.UUID,
) -> None:
    await get_owned_collection(db, user_id, collection_id)
    await _ensure_target_exists(db, target_type, target_id)
    existing = await db.scalar(
        select(CollectionItem.id).where(
            CollectionItem.collection_id == collection_id,
            _target_filter(target_type, target_id),
        )
    )
    if existing is None:
        db.add(
            CollectionItem(
                collection_id=collection_id,
                material_id=target_id if target_type == "material" else None,
                directory_id=target_id if target_type == "directory" else None,
            )
        )
        await db.commit()


async def remove_collection_item(
    db: AsyncSession,
    user_id: uuid.UUID,
    collection_id: uuid.UUID,
    target_type: TargetType,
    target_id: uuid.UUID,
) -> None:
    await get_owned_collection(db, user_id, collection_id)
    item = await db.scalar(
        select(CollectionItem).where(
            CollectionItem.collection_id == collection_id,
            _target_filter(target_type, target_id),
        )
    )
    if item is not None:
        await db.delete(item)
        await db.commit()
