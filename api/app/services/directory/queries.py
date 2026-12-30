"""Read one directory, and resolve root-to-directory paths."""

import typing
import uuid

from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.core.common.exceptions import NotFoundError
from app.models.directory import Directory


async def get_directory_by_id(db: AsyncSession, directory_id: str | uuid.UUID) -> Directory:
    if isinstance(directory_id, str):
        directory_id = uuid.UUID(directory_id)
    result = await db.execute(
        select(Directory).options(selectinload(Directory.tags)).where(Directory.id == directory_id)
    )
    directory = result.scalar_one_or_none()
    if not directory:
        raise NotFoundError("Directory not found")
    return directory


async def get_directory_path(
    db: AsyncSession, directory_id: str | uuid.UUID
) -> list[dict[str, typing.Any]]:
    """Return [{id, name, slug}] from root to the given directory using a single recursive CTE."""
    if isinstance(directory_id, str):
        directory_id = uuid.UUID(directory_id)

    base_case = (
        select(
            Directory.id,
            Directory.name,
            Directory.slug,
            Directory.parent_id,
            literal(0).label("depth"),
        )
        .where(Directory.id == directory_id)
        .cte(name="dir_path_cte", recursive=True)
    )

    base_alias = aliased(base_case, name="p")
    dir_alias = aliased(Directory, name="d")

    recursive_case = select(
        dir_alias.id,
        dir_alias.name,
        dir_alias.slug,
        dir_alias.parent_id,
        (base_alias.c.depth + 1).label("depth"),
    ).join(base_alias, dir_alias.id == base_alias.c.parent_id)

    cte = base_case.union_all(recursive_case)
    result = await db.execute(select(cte.c.id, cte.c.name, cte.c.slug).order_by(cte.c.depth.desc()))
    return [{"id": str(row.id), "name": row.name, "slug": row.slug} for row in result.all()]


async def get_directory_breadcrumb_paths(
    db: AsyncSession, directory_ids: set[uuid.UUID]
) -> dict[uuid.UUID, list[dict[str, typing.Any]]]:
    """Resolve many root-to-directory breadcrumb paths with one recursive CTE."""
    if not directory_ids:
        return {}

    base_case = (
        select(
            Directory.id,
            Directory.name,
            Directory.slug,
            Directory.parent_id,
            Directory.id.label("requested_id"),
            literal(0).label("depth"),
        )
        .where(Directory.id.in_(directory_ids))
        .cte(name="dir_paths_cte", recursive=True)
    )

    path_alias = aliased(base_case, name="p")
    dir_alias = aliased(Directory, name="d")
    recursive_case = select(
        dir_alias.id,
        dir_alias.name,
        dir_alias.slug,
        dir_alias.parent_id,
        path_alias.c.requested_id,
        (path_alias.c.depth + 1).label("depth"),
    ).join(path_alias, dir_alias.id == path_alias.c.parent_id)

    cte = base_case.union_all(recursive_case)
    rows = (
        await db.execute(
            select(
                cte.c.requested_id,
                cte.c.id,
                cte.c.name,
                cte.c.slug,
                cte.c.depth,
            ).order_by(cte.c.requested_id, cte.c.depth.desc())
        )
    ).all()

    paths: dict[uuid.UUID, list[dict[str, typing.Any]]] = {}
    for row in rows:
        paths.setdefault(row.requested_id, []).append(
            {"id": str(row.id), "name": row.name, "slug": row.slug}
        )
    return paths


async def get_directory_paths(
    db: AsyncSession, directory_ids: set[uuid.UUID]
) -> dict[uuid.UUID, str]:
    if not directory_ids:
        return {}

    # Bottom-up recursive CTE starting ONLY from the requested IDs.
    base_case = (
        select(
            Directory.id.label("start_id"),
            Directory.id,
            Directory.slug,
            Directory.parent_id,
            literal(0).label("depth"),
        )
        .where(Directory.id.in_(directory_ids))
        .cte(name="dir_path_cte", recursive=True)
    )

    base_alias = aliased(base_case, name="p")
    dir_alias = aliased(Directory, name="d")

    recursive_case = select(
        base_alias.c.start_id,
        dir_alias.id,
        dir_alias.slug,
        dir_alias.parent_id,
        (base_alias.c.depth + 1).label("depth"),
    ).join(base_alias, dir_alias.id == base_alias.c.parent_id)

    cte = base_case.union_all(recursive_case)

    # Order by depth descending so that when we iterate, we see the root-most slug first.
    stmt = select(cte.c.start_id, cte.c.slug).order_by(cte.c.start_id, cte.c.depth.desc())
    result = await db.execute(stmt)

    paths: dict[uuid.UUID, list[str]] = {}
    for start_id, slug in result.all():
        paths.setdefault(start_id, []).append(slug)

    return {k: "/".join(v) for k, v in paths.items()}


async def get_ancestor_map(
    db: AsyncSession, directory_ids: set[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, str]]:
    """Return (name_path, slug_path) for each directory_id using a bottom-up recursive CTE.

    name_path: space-joined names from root to the directory (inclusive).
    slug_path: slash-joined slugs from root to the directory (inclusive).

    Used by batch indexers to avoid O(depth × n) individual queries.
    """
    if not directory_ids:
        return {}

    base_case = (
        select(
            Directory.id.label("start_id"),
            Directory.id,
            Directory.parent_id,
            Directory.name,
            Directory.slug,
            literal(0).label("depth"),
        )
        .where(Directory.id.in_(directory_ids))
        .cte(name="ancestor_map_cte", recursive=True)
    )

    base_alias = aliased(base_case, name="p")
    dir_alias = aliased(Directory, name="d")

    recursive_case = select(
        base_alias.c.start_id,
        dir_alias.id,
        dir_alias.parent_id,
        dir_alias.name,
        dir_alias.slug,
        (base_alias.c.depth + 1).label("depth"),
    ).join(base_alias, dir_alias.id == base_alias.c.parent_id)

    cte = base_case.union_all(recursive_case)
    stmt = select(cte.c.start_id, cte.c.name, cte.c.slug).order_by(
        cte.c.start_id, cte.c.depth.desc()
    )
    result = await db.execute(stmt)

    paths: dict[uuid.UUID, tuple[list[str], list[str]]] = {}
    for start_id, name, slug in result.all():
        if start_id not in paths:
            paths[start_id] = ([], [])
        paths[start_id][0].append(name)
        paths[start_id][1].append(slug)

    return {k: (" ".join(v[0]), "/".join(v[1])) for k, v in paths.items()}
