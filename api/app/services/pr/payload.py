"""Helpers over a PR's operation list: temp-id references and ordering."""

import typing
import uuid
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.common.exceptions import BadRequestError
from app.models.directory import Directory
from app.models.material import Material


def is_temp_id(value: str | None) -> bool:
    """Check if a value is a $-prefixed temporary inter-reference ID."""
    return isinstance(value, str) and value.startswith("$")


async def pr_directory_topics(
    db: AsyncSession, payload: list[dict[str, typing.Any]]
) -> set[str]:
    """Resolve the real directory topics affected by current or applied operations.

    Future temp-directory IDs have no publishable topic until application. They are
    skipped rather than mislabeled as root; applied results resolve them to real UUIDs.
    """
    definitions = {
        str(op["temp_id"]): op for op in payload if op.get("temp_id")
    }
    applied_ids: dict[str, uuid.UUID] = {}
    for temp_id, op in definitions.items():
        try:
            applied_ids[temp_id] = uuid.UUID(str(op["result_id"]))
        except (KeyError, ValueError, TypeError, AttributeError):
            continue

    def operation_type(op: dict[str, typing.Any]) -> str:
        return str(op.get("op") or op.get("pr_type") or "")

    def real_uuid(value: typing.Any) -> uuid.UUID | None:
        try:
            return uuid.UUID(str(value))
        except (ValueError, TypeError, AttributeError):
            return None

    material_ids = set(applied_ids.values())
    directory_ids = set(applied_ids.values())
    for op in payload:
        for field in ("material_id", "parent_material_id"):
            resolved = real_uuid(op.get(field))
            if resolved is not None:
                material_ids.add(resolved)
        target_id = real_uuid(op.get("target_id"))
        if target_id is not None:
            material_ids.add(target_id)
            directory_ids.add(target_id)

    async def load_parents(
        model: typing.Any,
        parent_column: typing.Any,
        ids: set[uuid.UUID],
    ) -> dict[uuid.UUID, uuid.UUID | None]:
        parents: dict[uuid.UUID, uuid.UUID | None] = {}
        ordered_ids = sorted(ids, key=str)
        for offset in range(0, len(ordered_ids), 500):
            chunk = ordered_ids[offset : offset + 500]
            rows = await db.execute(
                select(model.id, parent_column).where(model.id.in_(chunk))
            )
            for row in rows:
                parents[row.id] = row[1]
        return parents

    material_parents = await load_parents(Material, Material.directory_id, material_ids)
    directory_parents = await load_parents(Directory, Directory.parent_id, directory_ids)

    def directory_reference(value: typing.Any, *, none_topic: str | None) -> str | None:
        if not value:
            return none_topic
        raw = str(value)
        if is_temp_id(raw):
            definition = definitions.get(raw)
            if definition is None or operation_type(definition) != "create_directory":
                return None
            resolved = applied_ids.get(raw)
            return str(resolved) if resolved is not None else None
        resolved = real_uuid(raw)
        return str(resolved) if resolved is not None else None

    def create_material_directory(
        op: dict[str, typing.Any], seen: frozenset[str]
    ) -> str | None:
        parent_material = op.get("parent_material_id")
        if parent_material:
            return material_directory(parent_material, seen)
        return directory_reference(op.get("directory_id"), none_topic="root")

    def material_directory(
        value: typing.Any, seen: frozenset[str] = frozenset()
    ) -> str | None:
        raw = str(value)
        if raw in seen:
            return None
        nested_seen = seen | {raw}
        definition = definitions.get(raw) if is_temp_id(raw) else None
        if definition is not None and operation_type(definition) != "create_material":
            return None
        material_id = applied_ids.get(raw) if is_temp_id(raw) else real_uuid(raw)
        if material_id is None:
            if definition is not None:
                return create_material_directory(definition, nested_seen)
            return None
        if material_id not in material_parents:
            return None
        parent_id = material_parents[material_id]
        return str(parent_id) if parent_id is not None else "root"

    def move_source(op: dict[str, typing.Any]) -> str | None:
        target_type = op.get("target_type")
        pre_state = op.get("pre_state")
        if isinstance(pre_state, dict):
            if target_type == "directory" and "prev_parent_id" in pre_state:
                return directory_reference(pre_state.get("prev_parent_id"), none_topic="root")
            if target_type == "material" and "prev_directory_id" in pre_state:
                return directory_reference(pre_state.get("prev_directory_id"), none_topic="root")

        raw_target = str(op.get("target_id") or "")
        target_id = applied_ids.get(raw_target) if is_temp_id(raw_target) else real_uuid(raw_target)
        if target_id is None:
            definition = definitions.get(raw_target)
            if definition is None:
                return None
            if target_type == "directory" and operation_type(definition) == "create_directory":
                return directory_reference(definition.get("parent_id"), none_topic="root")
            if target_type == "material" and operation_type(definition) == "create_material":
                return create_material_directory(definition, frozenset({raw_target}))
            return None

        if target_type == "directory":
            parents = directory_parents
        elif target_type == "material":
            parents = material_parents
        else:
            return None
        if target_id not in parents:
            return None
        parent_id = parents[target_id]
        return str(parent_id) if parent_id is not None else "root"

    topics: set[str] = set()
    for op in payload:
        op_type = operation_type(op)
        candidates: list[str | None] = []
        if op_type == "create_material":
            candidates.append(create_material_directory(op, frozenset()))
        elif op_type == "create_directory":
            candidates.append(directory_reference(op.get("parent_id"), none_topic="root"))
        elif op_type == "move_item":
            candidates.extend(
                [
                    move_source(op),
                    directory_reference(op.get("new_parent_id"), none_topic="root"),
                ]
            )
        elif op_type in {"edit_material", "delete_material", "undelete_material"}:
            candidates.append(material_directory(op.get("material_id")))
        elif op_type in {"edit_directory", "delete_directory", "undelete_directory"}:
            candidates.append(directory_reference(op.get("directory_id"), none_topic=None))
        else:
            # Legacy rows may not have a discriminator. Explicit IDs remain safe;
            # absent fields no longer imply a root broadcast.
            for field in ("new_parent_id", "directory_id", "parent_id"):
                if field in op and op.get(field) is not None:
                    candidates.append(directory_reference(op.get(field), none_topic=None))
                    break
            else:
                if op.get("material_id") is not None:
                    candidates.append(material_directory(op.get("material_id")))
        topics.update(topic for topic in candidates if topic is not None)
    return topics


def resolve(value: str | None, id_map: dict[str, uuid.UUID]) -> uuid.UUID | None:
    """Resolve a value that may be a temp ID, a real UUID string, or None."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if is_temp_id(s):
        resolved = id_map.get(s)
        if resolved is None:
            raise BadRequestError(f"Unresolved temp_id reference: {s}")
        return resolved
    try:
        return uuid.UUID(s)
    except ValueError:
        raise BadRequestError(f"Invalid UUID: {s}")


def _collect_temp_refs(op: dict[str, typing.Any]) -> set[str]:
    """Collect all $-prefixed references from an operation dict (not its own temp_id)."""
    refs: set[str] = set()
    for key, val in op.items():
        if key == "temp_id":
            continue
        if isinstance(val, str) and is_temp_id(val):
            refs.add(val)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    for v2 in item.values():
                        if isinstance(v2, str) and is_temp_id(v2):
                            refs.add(v2)
    return refs


def edited_fields(op: dict[str, typing.Any], *fields: str) -> dict[str, typing.Any]:
    """The fields that an edit operation sets; None means "leave as it is"."""
    return {field: op[field] for field in fields if op.get(field) is not None}


_TEMP_REF_FIELDS = (
    "directory_id",
    "parent_id",
    "parent_material_id",
    "material_id",
    "target_id",
    "new_parent_id",
)


def assert_temp_refs_defined(operations: list[dict[str, typing.Any]]) -> None:
    """Reject a batch referencing a $temp-id that no operation in it creates.

    Such a reference can only fail at approval, leaving a contribution that
    nobody can apply.
    """
    defined = {op["temp_id"] for op in operations if op.get("temp_id")}
    for op in operations:
        for field in _TEMP_REF_FIELDS:
            value = op.get(field)
            if is_temp_id(value) and value not in defined:
                raise BadRequestError(
                    "This contribution refers to an item that is no longer in your draft. "
                    "Remove it from the draft and try again."
                )


def topo_sort_operations(operations: list[dict[str, typing.Any]]) -> list[dict[str, typing.Any]]:
    """
    Topologically sort operations so that any op defining a temp_id
    comes before ops referencing that temp_id.  Preserves submission
    order when there are no dependencies.
    """
    n = len(operations)
    # Build mapping: temp_id -> index of the defining op
    definer: dict[str, int] = {}
    for i, op in enumerate(operations):
        tid = op.get("temp_id")
        if tid:
            definer[tid] = i

    # Build adjacency: edges[i] = set of indices that must come before i
    deps: dict[int, set[int]] = defaultdict(set)
    for i, op in enumerate(operations):
        for ref in _collect_temp_refs(op):
            if ref in definer:
                deps[i].add(definer[ref])

    # Kahn's algorithm maintaining original order via index-based BFS
    in_degree = [0] * n
    for i in range(n):
        in_degree[i] = len(deps[i])

    queue: list[int] = [i for i in range(n) if in_degree[i] == 0]
    result: list[int] = []

    while queue:
        # Take the item with the lowest original index (stable order)
        queue.sort()
        idx = queue.pop(0)
        result.append(idx)
        # Release dependents
        for j in range(n):
            if idx in deps[j]:
                deps[j].discard(idx)
                in_degree[j] -= 1
                if in_degree[j] == 0:
                    queue.append(j)

    if len(result) != n:
        raise BadRequestError("Cyclic dependency detected among temp_id references")

    return [operations[i] for i in result]


async def without_deletes_covered_by_parent(
    db: AsyncSession, operations: list[dict[str, typing.Any]]
) -> list[dict[str, typing.Any]]:
    """Drop deletes that another delete in the same batch already performs.

    Deleting a directory soft-deletes its subtree and deleting a material its
    attachments, so a separate delete of one of those items would not find it.
    """

    def real_id(value: object) -> uuid.UUID | None:
        try:
            return uuid.UUID(str(value))
        except ValueError:
            return None  # A temp id, or an invalid one the executor will report.

    def ids_of(op_type: str, field: str) -> set[uuid.UUID]:
        ids = {real_id(op.get(field)) for op in operations if op.get("op") == op_type}
        return {value for value in ids if value is not None}

    deleted_dirs = ids_of("delete_directory", "directory_id")
    deleted_mats = ids_of("delete_material", "material_id")
    if not deleted_dirs and not deleted_mats:
        return operations

    covered_dirs: set[uuid.UUID] = set()
    if deleted_dirs:
        child_cte = (
            select(Directory.id)
            .where(Directory.parent_id.in_(deleted_dirs), Directory.deleted_at.is_(None))
            .cte(name="covered_dirs", recursive=True)
        )
        dir_alias = aliased(Directory)
        child_cte = child_cte.union_all(
            select(dir_alias.id)
            .join(child_cte, dir_alias.parent_id == child_cte.c.id)
            .where(dir_alias.deleted_at.is_(None))
        )
        covered_dirs = set(await db.scalars(select(child_cte.c.id)))

    covered_mats: set[uuid.UUID] = set()
    if deleted_mats:
        rows = await db.execute(
            select(Material.id, Material.directory_id, Material.parent_material_id).where(
                Material.id.in_(deleted_mats)
            )
        )
        all_deleted_dirs = deleted_dirs | covered_dirs
        covered_mats = {
            row.id
            for row in rows
            if row.directory_id in all_deleted_dirs or row.parent_material_id in deleted_mats
        }

    def is_covered(op: dict[str, typing.Any]) -> bool:
        if op.get("op") == "delete_directory":
            return real_id(op.get("directory_id")) in covered_dirs
        if op.get("op") == "delete_material":
            return real_id(op.get("material_id")) in covered_mats
        return False

    return [op for op in operations if not is_covered(op)]
