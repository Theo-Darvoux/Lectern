"""Likes and favourites of directories."""

import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import NotFoundError
from app.models.directory import Directory, DirectoryFavourite, DirectoryLike
from app.services.reaction_lock import acquire_reaction_toggle_lock


async def toggle_directory_like(
    db: AsyncSession, user_id: uuid.UUID, directory_id: uuid.UUID
) -> bool:
    """Toggle a like atomically for one user/directory pair."""
    await acquire_reaction_toggle_lock(
        db,
        kind="directory-like",
        user_id=user_id,
        target_id=directory_id,
    )

    if await db.scalar(select(Directory.id).where(Directory.id == directory_id)) is None:
        raise NotFoundError("Directory not found")

    like = await db.scalar(
        select(DirectoryLike).where(
            DirectoryLike.user_id == user_id,
            DirectoryLike.directory_id == directory_id,
        )
    )

    if like is not None:
        await db.delete(like)
        await db.flush()
        await db.execute(
            update(Directory)
            .where(Directory.id == directory_id, Directory.like_count > 0)
            .values(like_count=Directory.like_count - 1)
        )
        return False

    db.add(DirectoryLike(id=uuid.uuid4(), user_id=user_id, directory_id=directory_id))
    await db.flush()
    await db.execute(
        update(Directory)
        .where(Directory.id == directory_id)
        .values(like_count=Directory.like_count + 1)
    )
    return True


async def set_directory_favourite(
    db: AsyncSession, user_id: uuid.UUID, directory_id: uuid.UUID, favourited: bool
) -> None:
    """Add or remove one user's favourite on a directory; repeating a call changes nothing."""
    await acquire_reaction_toggle_lock(
        db,
        kind="directory-favourite",
        user_id=user_id,
        target_id=directory_id,
    )

    if await db.scalar(select(Directory.id).where(Directory.id == directory_id)) is None:
        raise NotFoundError("Directory not found")

    result = await db.execute(
        select(DirectoryFavourite).where(
            DirectoryFavourite.user_id == user_id, DirectoryFavourite.directory_id == directory_id
        )
    )
    favourite = result.scalar_one_or_none()

    if favourite and not favourited:
        await db.delete(favourite)
    elif not favourite and favourited:
        db.add(DirectoryFavourite(id=uuid.uuid4(), user_id=user_id, directory_id=directory_id))

    await db.flush()
