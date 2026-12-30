"""Directory slugs, and the icon and colour kept in directory metadata."""

import re
import unicodedata
import uuid

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.directory import Directory
from app.services.directory.queries import get_directory_by_id


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^\w\s-]", "", text.lower())
    return re.sub(r"[-\s]+", "-", text).strip("-")


async def _update_metadata_key(
    db: AsyncSession, directory_id: uuid.UUID, key: str, value: str | None
) -> None:
    directory = await get_directory_by_id(db, directory_id)
    metadata = dict(directory.metadata_ or {})
    if value is None:
        metadata.pop(key, None)
    else:
        metadata[key] = value
    await db.execute(
        update(Directory).where(Directory.id == directory_id).values(metadata_=metadata)
    )
    await db.commit()


async def update_directory_icon(
    db: AsyncSession, directory_id: uuid.UUID, icon: str | None
) -> None:
    await _update_metadata_key(db, directory_id, "thumbnail_icon", icon)


async def update_directory_color(
    db: AsyncSession, directory_id: uuid.UUID, color: str | None
) -> None:
    await _update_metadata_key(db, directory_id, "thumbnail_color", color)
