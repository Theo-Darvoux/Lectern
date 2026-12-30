"""Archive entries and safety limits for downloading a directory as a ZIP."""

import re
import typing
import uuid

from sqlalchemy import String, case, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.common.natural_sorting import natural_sort_key
from app.models.directory import Directory
from app.models.material import Material, MaterialVersion
from app.services.directory.queries import get_directory_by_id


def _validate_zip_arcname(arcname: str) -> str:
    """Reject archive member names that can escape or change roots on extraction."""
    if not arcname or "\x00" in arcname or "\\" in arcname or arcname.startswith("/"):
        raise ValueError("Unsafe ZIP member path")

    parts = arcname.split("/")
    if any(not part for part in parts):
        raise ValueError("Unsafe ZIP member path")

    normalized_parts = [part.rstrip(" .") for part in parts]
    if any(part in {"", ".", ".."} for part in normalized_parts):
        raise ValueError("Unsafe ZIP member path")
    if re.match(r"^[A-Za-z]:", normalized_parts[0]):
        raise ValueError("Unsafe ZIP member drive prefix")
    return arcname


_DOWNLOAD_MAX_FILES = 500
_DOWNLOAD_MAX_BYTES = 500 * 1024 * 1024  # 500 MiB


async def _build_zip_entries(
    db: AsyncSession,
    cte: typing.Any,
) -> list[tuple[str, str]]:
    """Execute the ZIP content query for a directory tree CTE and build deduplicated arcnames."""
    stmt = (
        select(
            cte.c.rel_path,
            MaterialVersion.file_key,
            MaterialVersion.file_name,
            MaterialVersion.file_size,
        )
        .join(Material, Material.directory_id == cte.c.id)
        .join(
            MaterialVersion,
            (MaterialVersion.material_id == Material.id)
            & (MaterialVersion.version_number == Material.current_version),
        )
        .where(
            Material.parent_material_id.is_(None),
            MaterialVersion.file_key.isnot(None),
            ~MaterialVersion.file_key.like("quarantine/%"),
        )
    )

    rows = sorted(
        (await db.execute(stmt)).all(),
        key=lambda r: (natural_sort_key(r.rel_path), natural_sort_key(r.file_name)),
    )

    # Fetch attachments (child materials) and place them under a subfolder
    # named after the parent material's file stem.
    parent_version = aliased(MaterialVersion)
    attachment_material = aliased(Material)
    attachment_version = aliased(MaterialVersion)

    attach_stmt = (
        select(
            cte.c.rel_path,
            parent_version.file_name.label("parent_file_name"),
            attachment_version.file_key,
            attachment_version.file_name,
            attachment_version.file_size,
        )
        .join(Material, Material.directory_id == cte.c.id)
        .join(
            parent_version,
            (parent_version.material_id == Material.id)
            & (parent_version.version_number == Material.current_version),
        )
        .join(attachment_material, attachment_material.parent_material_id == Material.id)
        .join(
            attachment_version,
            (attachment_version.material_id == attachment_material.id)
            & (attachment_version.version_number == attachment_material.current_version),
        )
        .where(
            Material.parent_material_id.is_(None),
            Material.deleted_at.is_(None),
            attachment_material.deleted_at.is_(None),
            parent_version.deleted_at.is_(None),
            attachment_version.file_key.isnot(None),
            ~attachment_version.file_key.like("quarantine/%"),
            attachment_version.deleted_at.is_(None),
        )
        # Bypass the global soft-delete event listener: it generates unaliased
        # `material_versions.deleted_at` in ON clauses which SQLite rejects.
        # Explicit conditions above handle filtering instead.
        .execution_options(include_deleted=True)
    )

    attachment_rows = sorted(
        (await db.execute(attach_stmt)).all(),
        key=lambda r: (
            natural_sort_key(r.rel_path),
            natural_sort_key(r.parent_file_name),
            natural_sort_key(r.file_name),
        ),
    )

    total_count = len(rows) + len(attachment_rows)
    if total_count > _DOWNLOAD_MAX_FILES:
        raise ValueError(
            f"This directory contains too many files ({total_count}); limit is {_DOWNLOAD_MAX_FILES}."
        )

    total = sum(r.file_size or 0 for r in rows) + sum(r.file_size or 0 for r in attachment_rows)
    if total > _DOWNLOAD_MAX_BYTES:
        limit_mb = _DOWNLOAD_MAX_BYTES // (1024 * 1024)
        raise ValueError(
            f"This directory is too large to download as a ZIP (limit: {limit_mb} MiB)."
        )

    entries: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add_entry(arcname: str, file_key: str) -> None:
        arcname = _validate_zip_arcname(arcname)
        original = arcname
        n = 1
        while arcname in seen:
            base, _, ext = original.rpartition(".")
            arcname = f"{base}_{n}.{ext}" if ext else f"{original}_{n}"
            n += 1
        seen.add(arcname)
        entries.append((arcname, file_key))

    for row in rows:
        fname = row.file_name or "file"
        arcname = f"{row.rel_path}/{fname}" if row.rel_path else fname
        _add_entry(arcname, row.file_key)

    for row in attachment_rows:
        fname = row.file_name or "file"
        parent_name = row.parent_file_name or "attachments"
        parent_stem = parent_name.rsplit(".", 1)[0] if "." in parent_name else parent_name
        folder = f"{row.rel_path}/{parent_stem}" if row.rel_path else parent_stem
        _add_entry(f"{folder}/{fname}", row.file_key)

    return entries


async def get_directory_download_entries(
    db: AsyncSession,
    directory_id: uuid.UUID,
) -> tuple[str, list[tuple[str, str]]]:
    """Return (directory_name, [(arcname, file_key), ...]) for building a ZIP download.

    arcname preserves the subdirectory structure relative to the requested directory.
    Raises ValueError when the directory exceeds safety limits.
    """
    root = await get_directory_by_id(db, directory_id)

    base_case = (
        select(
            Directory.id,
            literal("").cast(String).label("rel_path"),
        )
        .where(Directory.id == directory_id)
        .cte(name="dir_tree", recursive=True)
    )

    base_alias = aliased(base_case, name="p")
    dir_alias = aliased(Directory, name="d")

    recursive_case = select(
        dir_alias.id,
        case(
            (base_alias.c.rel_path == "", dir_alias.name),
            else_=base_alias.c.rel_path + "/" + dir_alias.name,
        ).label("rel_path"),
    ).join(base_alias, dir_alias.parent_id == base_alias.c.id)

    cte = base_case.union_all(recursive_case)
    return root.name, await _build_zip_entries(db, cte)
