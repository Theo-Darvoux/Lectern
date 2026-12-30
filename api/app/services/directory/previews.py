"""Preview material IDs and thumbnails of directory cards, cached in Redis."""

import asyncio
import json
import logging
import typing
import uuid

from sqlalchemy import case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.database import redis as redis_module
from app.core.database.content_generation import get_content_generation
from app.models.directory import Directory
from app.models.material import Material, MaterialVersion
from app.services.material import resolve_thumbnail

logger = logging.getLogger(__name__)


_PREVIEW_MAX_DEPTH = 32
_PREVIEW_CACHE_PREFIX = "dir-preview:v1"
# Safety net: entries are orphaned by the content generation on every relevant
# commit, and expire on their own for changes made where Redis was unreachable.
_PREVIEW_CACHE_TTL_SECONDS = 600


def _redis_client() -> typing.Any:
    return redis_module.redis_client


async def get_preview_material_ids(
    db: AsyncSession, dir_ids: list[uuid.UUID], redis: typing.Any = None
) -> dict[uuid.UUID, list[str]]:
    """Return up to four preview material IDs from each bounded subtree.

    Direct materials win over descendants. Results are cached per directory
    under the browse content generation (see ``content_generation``), because
    the subtree walk is the costliest query of a listing.
    """
    if not dir_ids:
        return {}
    redis = redis if redis is not None else _redis_client()
    generation = await get_content_generation(redis)
    if generation is None:
        return await _compute_preview_material_ids(db, dir_ids)

    keys = [f"{_PREVIEW_CACHE_PREFIX}:{generation}:{dir_id}" for dir_id in dir_ids]
    result: dict[uuid.UUID, list[str]] = {}
    misses: list[uuid.UUID] = []
    try:
        cached = list(await redis.mget(keys))
        if len(cached) != len(dir_ids):
            raise ValueError("unexpected MGET reply length")
    except Exception as exc:
        logger.debug("Preview cache read failed: %s", exc)
        cached = [None] * len(dir_ids)
    for dir_id, raw in zip(dir_ids, cached, strict=True):
        try:
            ids = json.loads(raw) if raw is not None else None
        except (TypeError, ValueError):
            ids = None
        if not isinstance(ids, list):
            misses.append(dir_id)
        elif ids:
            result[dir_id] = [str(i) for i in ids]
    if not misses:
        return result

    computed = await _compute_preview_material_ids(db, misses)
    result.update(computed)
    try:
        pipe = redis.pipeline(transaction=False)
        for dir_id in misses:
            pipe.set(
                f"{_PREVIEW_CACHE_PREFIX}:{generation}:{dir_id}",
                json.dumps(computed.get(dir_id, [])),
                ex=_PREVIEW_CACHE_TTL_SECONDS,
            )
        await pipe.execute()
    except Exception as exc:
        logger.debug("Preview cache write failed: %s", exc)
    return result


async def attach_preview_thumbnails(
    db: AsyncSession, directories: list[dict[str, typing.Any]], redis: typing.Any = None
) -> None:
    """Add ``preview_thumbnails`` (signed WebP URLs) to serialized directories.

    One query covers every preview material of the listing, so collage cards
    need no request of their own. A material without a generated WebP gets a
    null URL (the card shows a file icon). Signing failures leave the field
    unset and the client falls back to ``GET /materials/{id}/thumbnail``.
    """
    wanted = {mid for d in directories for mid in d.get("preview_material_ids") or []}
    if not wanted:
        for d in directories:
            d["preview_thumbnails"] = []
        return
    rows = await db.execute(
        select(
            Material.id,
            MaterialVersion.thumbnail_key,
            MaterialVersion.file_key,
            MaterialVersion.file_mime_type,
            MaterialVersion.file_name,
        )
        .join(MaterialVersion, MaterialVersion.material_id == Material.id)
        .where(
            Material.id.in_([uuid.UUID(mid) for mid in wanted]),
            MaterialVersion.version_number == Material.current_version,
        )
    )
    versions = {
        str(row.id): {
            "thumbnail_key": row.thumbnail_key,
            "file_key": row.file_key,
            "file_mime_type": row.file_mime_type,
            "file_name": row.file_name,
        }
        for row in rows
    }
    redis = redis if redis is not None else _redis_client()

    async def sign(mid: str) -> str | None:
        version = versions.get(mid)
        if version is None:
            return None
        resolved = await resolve_thumbnail(version, redis)
        # Only a generated WebP fits a collage cell; a "fallback" may be a PDF.
        return resolved[0] if resolved and resolved[1] == "webp" else None

    ids = sorted(wanted)
    try:
        urls = dict(zip(ids, await asyncio.gather(*(sign(mid) for mid in ids)), strict=True))
    except Exception as exc:
        logger.warning("Could not sign directory preview thumbnails: %s", exc)
        return
    for d in directories:
        d["preview_thumbnails"] = [
            {"material_id": mid, "url": urls.get(mid)}
            for mid in d.get("preview_material_ids") or []
        ]


async def _compute_preview_material_ids(
    db: AsyncSession, dir_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """The uncached subtree walk. The depth cap stops a corrupted cycle."""
    base = select(
        Directory.id.label("root_id"),
        Directory.id.label("dir_id"),
        literal(0).label("depth"),
    ).where(Directory.id.in_(dir_ids))
    subtree = base.cte("preview_subtree", recursive=True)
    child = aliased(Directory)
    subtree = subtree.union_all(
        select(
            subtree.c.root_id,
            child.id,
            (subtree.c.depth + 1).label("depth"),
        ).where(
            child.parent_id == subtree.c.dir_id,
            child.deleted_at.is_(None),
            subtree.c.depth < _PREVIEW_MAX_DEPTH,
        )
    )

    ranked = (
        select(
            subtree.c.root_id,
            Material.id.label("material_id"),
            func.row_number()
            .over(
                partition_by=subtree.c.root_id,
                order_by=(
                    subtree.c.depth,
                    case(
                        (Material.status == "important", 0),
                        (Material.status == "current", 1),
                        (Material.status == "deprecated", 2),
                        (Material.status == "archived", 3),
                        else_=1,
                    ),
                    func.lower(Material.title),
                    Material.id,
                ),
            )
            .label("preview_rank"),
        )
        .join(Material, Material.directory_id == subtree.c.dir_id)
        .where(
            Material.parent_material_id.is_(None),
            Material.deleted_at.is_(None),
        )
        .subquery()
    )

    rows = await db.execute(
        select(ranked.c.root_id, ranked.c.material_id)
        .where(ranked.c.preview_rank <= 4)
        .order_by(ranked.c.root_id, ranked.c.preview_rank)
    )

    result: dict[uuid.UUID, list[str]] = {}
    for root_id, material_id in rows:
        result.setdefault(root_id, []).append(str(material_id))
    return result
