"""Registries of the operations, by the names stored in `payload` and `applied_result`."""

from app.services.pr.contracts import ForwardOperation, Operation
from app.services.pr.operations.directories import (
    CreateDirectory,
    DeleteDirectory,
    EditDirectory,
)
from app.services.pr.operations.materials import CreateMaterial, DeleteMaterial, EditMaterial
from app.services.pr.operations.move import MoveItem
from app.services.pr.operations.reversals import (
    RevertCreateDirectory,
    RevertCreateMaterial,
    RevertEditDirectory,
    RevertEditMaterial,
    RevertMoveItem,
    UndeleteDirectory,
    UndeleteMaterial,
)

FORWARD_OPERATIONS: dict[str, ForwardOperation] = {
    "create_material": CreateMaterial(),
    "edit_material": EditMaterial(),
    "delete_material": DeleteMaterial(),
    "create_directory": CreateDirectory(),
    "edit_directory": EditDirectory(),
    "delete_directory": DeleteDirectory(),
    "move_item": MoveItem(),
}

# Keyed by the name of the reverse operation: reverting a create is a `delete_*`.
REVERSE_OPERATIONS: dict[str, Operation] = {
    "delete_material": RevertCreateMaterial(),
    "delete_directory": RevertCreateDirectory(),
    "edit_material": RevertEditMaterial(),
    "edit_directory": RevertEditDirectory(),
    "undelete_material": UndeleteMaterial(),
    "undelete_directory": UndeleteDirectory(),
    "move_item": RevertMoveItem(),
}

__all__ = ["FORWARD_OPERATIONS", "REVERSE_OPERATIONS"]
