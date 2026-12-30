"""Directory service: reading, browsing, reactions, appearance and ZIP download.

Each submodule owns one concern; this package re-exports the public entry points.
"""

from app.services.directory.browse import (
    get_directory_children,
    get_root_directories,
    get_tree_children,
    resolve_browse_path,
)
from app.services.directory.download import get_directory_download_entries
from app.services.directory.editing import (
    slugify,
    update_directory_color,
    update_directory_icon,
)
from app.services.directory.previews import get_preview_material_ids
from app.services.directory.queries import (
    get_ancestor_map,
    get_directory_breadcrumb_paths,
    get_directory_by_id,
    get_directory_path,
    get_directory_paths,
)
from app.services.directory.reactions import set_directory_favourite, toggle_directory_like

__all__ = [
    "get_ancestor_map",
    "get_directory_breadcrumb_paths",
    "get_directory_by_id",
    "get_directory_children",
    "get_directory_download_entries",
    "get_directory_path",
    "get_directory_paths",
    "get_preview_material_ids",
    "get_root_directories",
    "get_tree_children",
    "resolve_browse_path",
    "set_directory_favourite",
    "slugify",
    "toggle_directory_like",
    "update_directory_color",
    "update_directory_icon",
]
