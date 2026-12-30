from app.services.pr.operations import FORWARD_OPERATIONS, REVERSE_OPERATIONS


def test_hierarchy_lock_predicate_covers_namespace_and_revert_mutations() -> None:
    forward = FORWARD_OPERATIONS
    assert forward["edit_material"].changes_directory_tree({"title": "Renamed"})
    assert not forward["edit_material"].changes_directory_tree({"description": "Only text"})
    assert forward["edit_directory"].changes_directory_tree({"name": "Renamed"})
    assert not forward["edit_directory"].changes_directory_tree({"description": "Only text"})

    # Reverse edit operations restore captured slugs via pre_state rather than
    # carrying the original forward title/name field.
    reverse = REVERSE_OPERATIONS
    assert reverse["edit_material"].changes_directory_tree({"pre_state": {"slug": "old"}})
    assert reverse["edit_directory"].changes_directory_tree({"pre_state": {"slug": "old"}})
    assert reverse["undelete_material"].changes_directory_tree({})
    assert reverse["undelete_directory"].changes_directory_tree({})
