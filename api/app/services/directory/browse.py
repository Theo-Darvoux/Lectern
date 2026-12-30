"""Directory listings: root, children, sidebar tree and browse-path resolution."""

import typing
import uuid

from sqlalchemy import exists, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.common.exceptions import NotFoundError
from app.core.common.natural_sorting import content_status_sort_key, natural_sort_key
from app.models.directory import Directory, DirectoryFavourite, DirectoryLike
from app.models.material import Material, MaterialVersion
from app.services.directory.previews import attach_preview_thumbnails, get_preview_material_ids
from app.services.directory.queries import get_directory_by_id, get_directory_path
from app.services.material import (
    attach_material_thumbnails,
    get_liked_favourited_sets,
    get_material_with_version,
    material_orm_to_dict,
)


def directory_orm_to_dict(
    d: Directory,
    *,
    full_path: str,
    is_liked: bool = False,
    is_favourited: bool = False,
    child_directory_count: int | None = None,
    child_material_count: int | None = None,
    preview_material_ids: list[str] | None = None,
) -> dict[str, typing.Any]:
    out: dict[str, typing.Any] = {
        "id": str(d.id),
        "parent_id": str(d.parent_id) if d.parent_id else None,
        "name": d.name,
        "slug": d.slug,
        "type": d.type.value if hasattr(d.type, "value") else d.type,
        "description": d.description,
        "status": getattr(d, "status", "current") or "current",
        "metadata": d.metadata_,
        "sort_order": d.sort_order,
        "tags": [t.name for t in d.tags],
        "full_path": full_path,
        "like_count": d.like_count,
        "is_liked": is_liked,
        "is_favourited": is_favourited,
        "created_at": d.created_at,
        "preview_material_ids": preview_material_ids or [],
    }
    if child_directory_count is not None:
        out["child_directory_count"] = child_directory_count
    if child_material_count is not None:
        out["child_material_count"] = child_material_count
    return out


async def _child_counts(
    db: AsyncSession, dir_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, int], dict[uuid.UUID, int]]:
    """Child directory and top-level material counts per directory."""
    if not dir_ids:
        return {}, {}
    dir_rows = await db.execute(
        select(Directory.parent_id, func.count().label("cnt"))
        .where(Directory.parent_id.in_(dir_ids))
        .group_by(Directory.parent_id)
    )
    mat_rows = await db.execute(
        select(Material.directory_id, func.count().label("cnt"))
        .where(Material.directory_id.in_(dir_ids), Material.parent_material_id.is_(None))
        .group_by(Material.directory_id)
    )
    return (
        {r.parent_id: r.cnt for r in dir_rows.all()},
        {r.directory_id: r.cnt for r in mat_rows.all()},
    )


def _sort_directories(directories: typing.Iterable[Directory]) -> list[Directory]:
    # sort_order stays primary; natural order on name breaks ties ("Chapitre 2"
    # before "Chapitre 10"). Natural sort has no portable SQL form, so order here.
    return sorted(
        directories,
        key=lambda d: (
            content_status_sort_key(getattr(d, "status", "current")),
            d.sort_order,
            natural_sort_key(d.name),
        ),
    )


async def _attach_version_and_counts(
    db: AsyncSession,
    materials: list[Material] | typing.Sequence[Material],
    current_user_id: uuid.UUID | None,
    directory_path: str | None,
) -> list[dict[str, typing.Any]]:
    """Batch-fetch attachment counts and current versions for a list of materials."""
    if not materials:
        return []

    mat_ids = [m.id for m in materials]

    att_rows = await db.execute(
        select(Material.parent_material_id, func.count().label("cnt"))
        .where(Material.parent_material_id.in_(mat_ids))
        .group_by(Material.parent_material_id)
    )
    att_counts: dict[uuid.UUID, int] = {r.parent_material_id: r.cnt for r in att_rows.all()}

    # Batch version fetch — one query for all materials, restricted to the
    # current version of each material so historical rows are never loaded.
    current_version_pairs = [(m.id, m.current_version) for m in materials]
    ver_rows = await db.execute(
        select(MaterialVersion).where(
            tuple_(MaterialVersion.material_id, MaterialVersion.version_number).in_(
                current_version_pairs
            )
        )
    )
    all_versions: dict[tuple[uuid.UUID, int], MaterialVersion] = {}
    for v in ver_rows.scalars().all():
        all_versions[(v.material_id, v.version_number)] = v

    # Batch: liked / favourited sets for the current user. Avoids loading the
    # full likes/favourites collections per material (like_count is a column).
    liked_ids, favourited_ids = await get_liked_favourited_sets(db, current_user_id, mat_ids)

    materials_out = [
        material_orm_to_dict(
            material,
            attachment_count=att_counts.get(material.id, 0),
            current_user_id=current_user_id,
            directory_path=directory_path,
            is_liked=material.id in liked_ids,
            is_favourited=material.id in favourited_ids,
            current_version=all_versions.get((material.id, material.current_version)),
        )
        for material in materials
    ]
    await attach_material_thumbnails(materials_out)
    return materials_out


async def get_root_directories(
    db: AsyncSession, current_user_id: uuid.UUID | None = None
) -> dict[str, list[dict[str, typing.Any]]]:
    stmt = (
        select(Directory).options(selectinload(Directory.tags)).where(Directory.parent_id.is_(None))
    )
    result = await db.execute(stmt)
    directories = _sort_directories(result.scalars().all())

    dir_ids = [d.id for d in directories]
    dir_counts, mat_counts = await _child_counts(db, dir_ids)

    liked_ids: set[uuid.UUID] = set()
    favourited_ids: set[uuid.UUID] = set()
    if current_user_id and dir_ids:
        like_rows = await db.execute(
            select(DirectoryLike.directory_id).where(
                DirectoryLike.user_id == current_user_id, DirectoryLike.directory_id.in_(dir_ids)
            )
        )
        liked_ids = {r.directory_id for r in like_rows.all()}

        fav_rows = await db.execute(
            select(DirectoryFavourite.directory_id).where(
                DirectoryFavourite.user_id == current_user_id,
                DirectoryFavourite.directory_id.in_(dir_ids),
            )
        )
        favourited_ids = {r.directory_id for r in fav_rows.all()}

    preview_ids = await get_preview_material_ids(db, dir_ids)

    items = [
        directory_orm_to_dict(
            d,
            full_path=d.slug,
            is_liked=d.id in liked_ids,
            is_favourited=d.id in favourited_ids,
            child_directory_count=dir_counts.get(d.id, 0),
            child_material_count=mat_counts.get(d.id, 0),
            preview_material_ids=preview_ids.get(d.id, []),
        )
        for d in directories
    ]
    await attach_preview_thumbnails(db, items)

    # Root-level materials. is_liked/is_favourited are resolved in a batched
    # query inside _attach_version_and_counts, so we don't eagerly load the
    # full likes/favourites collections here.
    mat_stmt = (
        select(Material)
        .options(selectinload(Material.tags))
        .where(Material.directory_id.is_(None), Material.parent_material_id.is_(None))
    )
    mat_result = await db.execute(mat_stmt)
    root_materials = sorted(
        mat_result.scalars().all(),
        key=lambda m: (content_status_sort_key(m.status), natural_sort_key(m.title)),
    )

    materials_out = await _attach_version_and_counts(db, root_materials, current_user_id, "")
    return {"directories": items, "materials": materials_out}


async def get_directory_children(
    db: AsyncSession,
    directory_id: str | uuid.UUID,
    current_user_id: uuid.UUID | None = None,
    *,
    directory: Directory | None = None,
    parent_full_path: str | None = None,
) -> dict[str, typing.Any]:
    """List a directory's child directories and materials.

    ``directory`` and ``parent_full_path`` may be supplied by callers that have
    already loaded the directory / resolved its full path (e.g.
    ``resolve_browse_path``) to avoid an extra PK lookup and a redundant
    recursive path CTE.
    """
    if isinstance(directory_id, str):
        directory_id = uuid.UUID(directory_id)
    if directory is None or directory.id != directory_id:
        directory = await get_directory_by_id(db, directory_id)

    if parent_full_path is None:
        path_segments = await get_directory_path(db, directory.id)
        parent_full_path = "/".join([s["slug"] for s in path_segments])

    dir_stmt = (
        select(Directory)
        .options(selectinload(Directory.tags))
        .where(Directory.parent_id == directory.id)
    )
    dir_result = await db.execute(dir_stmt)
    child_dirs = _sort_directories(dir_result.scalars().all())

    child_dir_ids = [d.id for d in child_dirs]
    gc_dir_counts, gc_mat_counts = await _child_counts(db, child_dir_ids)

    liked_dir_ids: set[uuid.UUID] = set()
    favourited_dir_ids: set[uuid.UUID] = set()
    if current_user_id and child_dir_ids:
        like_rows = await db.execute(
            select(DirectoryLike.directory_id).where(
                DirectoryLike.user_id == current_user_id,
                DirectoryLike.directory_id.in_(child_dir_ids),
            )
        )
        liked_dir_ids = {r.directory_id for r in like_rows.all()}

        fav_rows = await db.execute(
            select(DirectoryFavourite.directory_id).where(
                DirectoryFavourite.user_id == current_user_id,
                DirectoryFavourite.directory_id.in_(child_dir_ids),
            )
        )
        favourited_dir_ids = {r.directory_id for r in fav_rows.all()}

    preview_ids = await get_preview_material_ids(db, child_dir_ids)

    dirs_with_counts = [
        directory_orm_to_dict(
            d,
            full_path=f"{parent_full_path}/{d.slug}" if parent_full_path else d.slug,
            is_liked=d.id in liked_dir_ids,
            is_favourited=d.id in favourited_dir_ids,
            child_directory_count=gc_dir_counts.get(d.id, 0),
            child_material_count=gc_mat_counts.get(d.id, 0),
            preview_material_ids=preview_ids.get(d.id, []),
        )
        for d in child_dirs
    ]
    await attach_preview_thumbnails(db, dirs_with_counts)

    mat_stmt = (
        select(Material)
        .options(selectinload(Material.tags))
        .where(Material.directory_id == directory.id, Material.parent_material_id.is_(None))
    )
    mat_result = await db.execute(mat_stmt)
    sorted_mats = sorted(
        mat_result.scalars().all(),
        key=lambda m: (content_status_sort_key(m.status), natural_sort_key(m.title)),
    )
    materials_out = await _attach_version_and_counts(
        db, sorted_mats, current_user_id, parent_full_path
    )

    return {"directories": dirs_with_counts, "materials": materials_out}


async def get_tree_children(
    db: AsyncSession, directory_id: uuid.UUID | None
) -> dict[str, list[dict[str, typing.Any]]]:
    """The light listing behind the directory tree sidebar.

    Only what a tree node shows: names, slugs, paths, child counts and what
    picks a material's icon. No versions, likes, previews or signed URLs.
    ``directory_id`` None lists the root.
    """
    parent_path = ""
    if directory_id is not None:
        await get_directory_by_id(db, directory_id)  # 404 for a missing or deleted folder
        segments = await get_directory_path(db, directory_id)
        parent_path = "/".join(s["slug"] for s in segments)

    dir_parent = (
        Directory.parent_id.is_(None)
        if directory_id is None
        else Directory.parent_id == directory_id
    )
    child_dirs = _sort_directories(
        (await db.execute(select(Directory).where(dir_parent))).scalars()
    )
    dir_counts, mat_counts = await _child_counts(db, [d.id for d in child_dirs])

    mat_parent = (
        Material.directory_id.is_(None)
        if directory_id is None
        else Material.directory_id == directory_id
    )
    mat_rows = (
        await db.execute(
            select(
                Material.id,
                Material.title,
                Material.slug,
                Material.type,
                Material.status,
                Material.metadata_,
                MaterialVersion.file_name,
                MaterialVersion.file_mime_type,
            )
            .outerjoin(
                MaterialVersion,
                (MaterialVersion.material_id == Material.id)
                & (MaterialVersion.version_number == Material.current_version),
            )
            .where(mat_parent, Material.parent_material_id.is_(None))
        )
    ).all()
    mat_rows = sorted(
        mat_rows, key=lambda m: (content_status_sort_key(m.status), natural_sort_key(m.title))
    )

    def child_path(slug: str) -> str:
        return f"{parent_path}/{slug}" if parent_path else slug

    return {
        "directories": [
            {
                "id": str(d.id),
                "parent_id": str(d.parent_id) if d.parent_id else None,
                "name": d.name,
                "slug": d.slug,
                "full_path": child_path(d.slug),
                "child_directory_count": dir_counts.get(d.id, 0),
                "child_material_count": mat_counts.get(d.id, 0),
            }
            for d in child_dirs
        ],
        "materials": [
            {
                "id": str(m.id),
                "title": m.title,
                "slug": m.slug,
                "type": m.type.value if hasattr(m.type, "value") else m.type,
                "file_name": m.file_name,
                "file_mime_type": m.file_mime_type,
                "url": str((m.metadata_ or {}).get("url") or "") or None,
            }
            for m in mat_rows
        ],
    }


def _chain_breadcrumbs(chain: list[Directory]) -> list[dict[str, typing.Any]]:
    return [{"id": str(d.id), "name": d.name, "slug": d.slug} for d in chain]


async def resolve_browse_path(
    db: AsyncSession, path: str, current_user_id: uuid.UUID | None = None
) -> dict[str, typing.Any]:
    segments = [s for s in path.split("/") if s]

    if not segments:
        roots = await get_root_directories(db, current_user_id=current_user_id)
        return {"type": "directory_listing", **roots}

    current_dir: Directory | None = None
    # Directories walked so far: they are the breadcrumbs, so no path CTE is needed.
    chain: list[Directory] = []

    # Resolve the directory chain in a single query rather than one round-trip
    # per segment: fetch every directory whose slug appears in the path, then
    # walk the chain in-memory keyed by (parent_id, slug). Unrelated directories
    # that happen to share a slug are simply never matched during the walk.
    unique_slugs = list(set(segments))
    dir_result = await db.execute(
        select(Directory)
        .options(selectinload(Directory.tags))
        .where(Directory.slug.in_(unique_slugs))
    )
    dir_map = {(d.parent_id, d.slug): d for d in dir_result.scalars().all()}

    # Also fetch candidate materials for the very last segment
    last_segment = segments[-1]
    mat_result = await db.execute(
        select(Material)
        .options(selectinload(Material.tags))
        .where(Material.slug == last_segment, Material.parent_material_id.is_(None))
    )
    mat_map = {m.directory_id: m for m in mat_result.scalars().all()}

    for i, segment in enumerate(segments):
        parent_key = current_dir.id if current_dir else None

        nxt_dir = dir_map.get((parent_key, segment))
        if nxt_dir:
            current_dir = nxt_dir
            chain.append(nxt_dir)
            continue

        # If no directory found, check for material in current_dir (or root if current_dir is None)
        if i == len(segments) - 1:
            mat = mat_map.get(parent_key)
            if mat:
                detail = await get_material_with_version(
                    db, mat.id, current_user_id=current_user_id, material=mat
                )
                return {
                    "type": "material",
                    "material": detail,
                    "_breadcrumbs": _chain_breadcrumbs(chain),
                }

        raise NotFoundError(f"Path segment '{segment}' not found")

    if current_dir:
        # The walked chain is the directory's path: reuse it for its full_path,
        # the children listing and the breadcrumbs.
        path_segments = _chain_breadcrumbs(chain)
        current_dir_full_path = "/".join(d.slug for d in chain)

        is_liked = False
        is_favourited = False
        if current_user_id:
            flags = (
                await db.execute(
                    select(
                        exists().where(
                            DirectoryLike.directory_id == current_dir.id,
                            DirectoryLike.user_id == current_user_id,
                        ),
                        exists().where(
                            DirectoryFavourite.directory_id == current_dir.id,
                            DirectoryFavourite.user_id == current_user_id,
                        ),
                    )
                )
            ).one()
            is_liked, is_favourited = bool(flags[0]), bool(flags[1])

        children = await get_directory_children(
            db,
            str(current_dir.id),
            current_user_id=current_user_id,
            directory=current_dir,
            parent_full_path=current_dir_full_path,
        )
        return {
            "type": "directory_listing",
            "directory": directory_orm_to_dict(
                current_dir,
                full_path=current_dir_full_path,
                is_liked=is_liked,
                is_favourited=is_favourited,
            ),
            "directories": children["directories"],
            "materials": children["materials"],
            "_breadcrumbs": path_segments,
        }

    raise NotFoundError("Path not found")
