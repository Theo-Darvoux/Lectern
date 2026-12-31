"""A revert undoes its contribution and nothing else.

Each test applies a contribution, lets another one touch the same place, reverts, then
compares the whole tree, deleted rows included.
"""

import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError, ConflictError
from app.core.database.post_commit import PostCommitKey
from app.core.events.coalesce import JobKind
from app.models.directory import Directory
from app.models.material import Material, MaterialVersion
from app.models.pull_request import PRFileClaim, PRStatus, PullRequest
from app.models.tag import Tag
from app.models.user import User, UserRole
from app.services.account_data import hard_delete_user
from app.services.pr import apply_pr, revert_pr_service

Op = dict[str, Any]


@pytest.fixture
async def admin(db_session: AsyncSession) -> User:
    user = User(email="admin@example.com", display_name="Admin", role=UserRole.BUREAU)
    db_session.add(user)
    await db_session.flush()
    return user


@pytest.fixture(autouse=True)
def _files_already_stored():
    async def prepare(_db: AsyncSession, *, file_key: str, **_: Any) -> dict[str, Any]:
        return {
            "file_key": file_key,
            "file_size": 1,
            "file_mime_type": "application/pdf",
            "cas_sha256": None,
            "thumbnail_key": None,
            "thumbnail_status": None,
        }

    with patch("app.services.pr.versions._prepare_version_file", side_effect=prepare):
        yield


async def _apply(db: AsyncSession, author: User, *operations: Op) -> PullRequest:
    pr = PullRequest(
        status=PRStatus.APPROVED,
        title="Contribution",
        payload=list(operations),
        summary_types=[],
        author_id=author.id,
    )
    db.add(pr)
    await db.flush()
    await apply_pr(db, pr)
    await db.flush()
    return pr


async def _directory(db: AsyncSession, name: str, parent: Directory | None = None) -> Directory:
    directory = Directory(
        name=name, slug=name.lower(), type="folder", parent_id=parent.id if parent else None
    )
    db.add(directory)
    await db.flush()
    return directory


async def _document(
    db: AsyncSession,
    title: str,
    directory: Directory | None,
    parent: Material | None = None,
    *,
    file: bool = True,
) -> Material:
    document = Material(
        title=title,
        slug=title.lower(),
        type="document",
        directory_id=directory.id if directory else None,
        parent_material_id=parent.id if parent else None,
        description="Before",
        tags=[Tag(name=f"tag-{title.lower()}")],
        metadata_={"year": 2026},
        current_version=1,
    )
    db.add(document)
    await db.flush()
    if file:
        db.add(
            MaterialVersion(material_id=document.id, version_number=1, file_key=f"cas/{title}-1")
        )
        await db.flush()
    return document


async def _tree(db: AsyncSession) -> dict[str, list[Any]]:
    await db.flush()
    options = {"include_deleted": True, "populate_existing": True}
    directories = await db.scalars(select(Directory).execution_options(**options))
    materials = list(await db.scalars(select(Material).execution_options(**options)))
    versions = await db.scalars(select(MaterialVersion).execution_options(**options))
    for material in materials:
        await db.refresh(material, ["tags"])
    return {
        "directories": sorted(
            (str(d.id), d.name, d.slug, d.description, str(d.parent_id), d.deleted_at is None)
            for d in directories
        ),
        "materials": sorted(
            (
                str(m.id),
                m.title,
                m.slug,
                m.type,
                m.description,
                str(m.metadata_),
                sorted(tag.name for tag in m.tags),
                str(m.directory_id),
                m.current_version,
                m.deleted_at is None,
            )
            for m in materials
        ),
        "versions": sorted(
            (str(v.material_id), v.version_number, v.file_key, v.deleted_at is None)
            for v in versions
        ),
    }


async def _live(db: AsyncSession, item: Directory | Material) -> bool:
    model = type(item)
    return await db.scalar(select(model.id).where(model.id == item.id)) is not None


async def _revert_is_refused(db: AsyncSession, pr: PullRequest, admin: User, match: str) -> None:
    before = await _tree(db)
    # The request would roll back as a whole; the savepoint does it here.
    with pytest.raises(ConflictError, match=match):
        async with db.begin_nested():
            await revert_pr_service(db, pr.id, admin)
    assert await _tree(db) == before


async def test_move_takes_attachments_along_and_back(db_session: AsyncSession, admin: User) -> None:
    source, target = await _directory(db_session, "Source"), await _directory(db_session, "Target")
    document = await _document(db_session, "Course", source)
    attachment = await _document(db_session, "Annex", source, document)
    # Both names are taken in the target.
    await _document(db_session, "Course2", target)
    other = await _document(db_session, "Other", target)
    other.slug = "course"
    taken = await _document(db_session, "Taken", target)
    taken.slug = "annex"
    before = await _tree(db_session)

    pr = await _apply(
        db_session,
        admin,
        {
            "op": "move_item",
            "target_type": "material",
            "target_id": str(document.id),
            "new_parent_id": str(target.id),
        },
    )
    assert document.directory_id == attachment.directory_id == target.id
    assert (document.slug, attachment.slug) == ("course-2", "annex-2")

    await revert_pr_service(db_session, pr.id, admin)
    after = await _tree(db_session)
    assert [row[7] for row in after["materials"]] == [row[7] for row in before["materials"]]
    assert document.slug == "course"
    assert after["versions"] == before["versions"]


async def test_deleting_the_old_directory_keeps_the_moved_attachments(
    db_session: AsyncSession, admin: User
) -> None:
    source, target = await _directory(db_session, "Source"), await _directory(db_session, "Target")
    document = await _document(db_session, "Course", source)
    attachment = await _document(db_session, "Annex", source, document)
    move = {
        "op": "move_item",
        "target_type": "material",
        "target_id": str(document.id),
        "new_parent_id": str(target.id),
    }
    await _apply(db_session, admin, move)
    await _apply(db_session, admin, {"op": "delete_directory", "directory_id": str(source.id)})

    assert await _live(db_session, document)
    assert await _live(db_session, attachment)

    with pytest.raises(BadRequestError, match="moves with its document"):
        await _apply(db_session, admin, {**move, "target_id": str(attachment.id)})


@pytest.mark.parametrize("target_type", ["material", "directory"])
async def test_revert_of_a_move_is_refused_after_another_move(
    db_session: AsyncSession, admin: User, target_type: str
) -> None:
    source, target = await _directory(db_session, "Source"), await _directory(db_session, "Target")
    third = await _directory(db_session, "Third")
    item: Material | Directory = (
        await _document(db_session, "Course", source)
        if target_type == "material"
        else await _directory(db_session, "Chapter", source)
    )
    before = await _tree(db_session)

    def move(to: Directory) -> Op:
        return {
            "op": "move_item",
            "target_type": target_type,
            "target_id": str(item.id),
            "new_parent_id": str(to.id),
        }

    first = await _apply(db_session, admin, move(target))
    second = await _apply(db_session, admin, move(third))
    await _revert_is_refused(db_session, first, admin, "moved again")

    await revert_pr_service(db_session, second.id, admin)
    await revert_pr_service(db_session, first.id, admin)
    assert await _tree(db_session) == before


async def test_revert_of_a_file_edit_is_refused_after_another_file_edit(
    db_session: AsyncSession, admin: User
) -> None:
    document = await _document(db_session, "Course", await _directory(db_session, "Dir"))
    before = await _tree(db_session)
    edit = {"op": "edit_material", "material_id": str(document.id)}
    first = await _apply(db_session, admin, {**edit, "file_key": "cas/2"})
    second = await _apply(db_session, admin, {**edit, "file_key": "cas/3"})

    await _revert_is_refused(db_session, first, admin, "replaced again")

    await revert_pr_service(db_session, second.id, admin)
    await revert_pr_service(db_session, first.id, admin)
    assert await _tree(db_session) == before


async def test_revert_of_a_material_edit_keeps_later_changes_of_other_fields(
    db_session: AsyncSession, admin: User
) -> None:
    document = await _document(db_session, "Course", await _directory(db_session, "Dir"))
    edit = {"op": "edit_material", "material_id": str(document.id)}
    first = await _apply(
        db_session,
        admin,
        # The description is sent but not changed.
        {**edit, "title": "Renamed", "description": "Before", "tags": ["New"], "file_key": "cas/2"},
    )
    await _apply(db_session, admin, {**edit, "description": "Later", "metadata": {"year": 2027}})

    await revert_pr_service(db_session, first.id, admin)

    await db_session.refresh(document, ["tags"])
    assert (document.title, document.slug, document.current_version) == ("Course", "course", 1)
    assert [tag.name for tag in document.tags] == ["tag-course"]
    assert (document.description, document.metadata_) == ("Later", {"year": 2027})


@pytest.mark.parametrize(
    ("field", "first_value", "second_value"),
    [
        ("title", "Second", "Third"),
        ("type", "annal", "tip"),
        ("description", "Second", "Third"),
        ("tags", ["second"], ["third"]),
        ("metadata", {"year": 2}, {"year": 3}),
    ],
)
async def test_revert_of_a_material_edit_is_refused_when_the_field_changed_again(
    db_session: AsyncSession, admin: User, field: str, first_value: Any, second_value: Any
) -> None:
    document = await _document(db_session, "Course", await _directory(db_session, "Dir"))
    before = await _tree(db_session)
    edit = {"op": "edit_material", "material_id": str(document.id)}
    first = await _apply(db_session, admin, {**edit, field: first_value})
    second = await _apply(db_session, admin, {**edit, field: second_value})

    await _revert_is_refused(db_session, first, admin, f"{field} of")

    await revert_pr_service(db_session, second.id, admin)
    await revert_pr_service(db_session, first.id, admin)
    assert await _tree(db_session) == before


async def test_revert_of_a_rename_takes_a_free_slug(db_session: AsyncSession, admin: User) -> None:
    directory = await _directory(db_session, "Dir")
    document = await _document(db_session, "Course", directory)
    rename = await _apply(
        db_session,
        admin,
        {"op": "edit_material", "material_id": str(document.id), "title": "Renamed"},
    )
    await _apply(
        db_session,
        admin,
        {
            "op": "create_material",
            "directory_id": str(directory.id),
            "title": "Course",
            "type": "document",
        },
    )

    await revert_pr_service(db_session, rename.id, admin)
    assert (document.title, document.slug) == ("Course", "course-2")


async def test_revert_of_a_first_file_removes_it(db_session: AsyncSession, admin: User) -> None:
    link = await _document(db_session, "Link", await _directory(db_session, "Dir"), file=False)
    before = await _tree(db_session)
    pr = await _apply(
        db_session,
        admin,
        {"op": "edit_material", "material_id": str(link.id), "file_key": "cas/first"},
    )
    await revert_pr_service(db_session, pr.id, admin)
    assert await _tree(db_session) == before


async def test_revert_of_a_directory_edit_is_refused_when_the_field_changed_again(
    db_session: AsyncSession, admin: User
) -> None:
    directory = await _directory(db_session, "Dir")
    before = await _tree(db_session)
    edit = {"op": "edit_directory", "directory_id": str(directory.id)}
    first = await _apply(db_session, admin, {**edit, "name": "Second"})
    second = await _apply(db_session, admin, {**edit, "name": "Third"})
    other = await _apply(db_session, admin, {**edit, "description": "Later"})

    await _revert_is_refused(db_session, first, admin, "name of")

    await revert_pr_service(db_session, second.id, admin)
    await revert_pr_service(db_session, first.id, admin)
    assert (directory.name, directory.slug, directory.description) == ("Dir", "dir", "Later")
    await revert_pr_service(db_session, other.id, admin)
    assert await _tree(db_session) == before


async def test_revert_of_a_created_directory_is_refused_while_others_use_it(
    db_session: AsyncSession, admin: User
) -> None:
    created = await _apply(
        db_session,
        admin,
        {"op": "create_directory", "temp_id": "$d", "name": "New"},
        {"op": "create_directory", "temp_id": "$s", "name": "Sub", "parent_id": "$d"},
        {"op": "create_material", "directory_id": "$s", "title": "Own", "type": "document"},
    )
    assert created.applied_result is not None
    added = await _apply(
        db_session,
        admin,
        {
            "op": "create_material",
            "directory_id": created.applied_result[1]["result_id"],
            "title": "Added",
            "type": "document",
        },
    )
    await _revert_is_refused(db_session, created, admin, "still contains")

    await revert_pr_service(db_session, added.id, admin)
    await revert_pr_service(db_session, created.id, admin)
    assert await db_session.scalar(select(Directory.id)) is None
    assert await db_session.scalar(select(Material.id)) is None


async def test_revert_of_a_created_document_is_refused_while_others_use_it(
    db_session: AsyncSession, admin: User
) -> None:
    directory = await _directory(db_session, "Dir")
    created = await _apply(
        db_session,
        admin,
        {
            "op": "create_material",
            "directory_id": str(directory.id),
            "title": "Course",
            "type": "document",
            "file_key": "cas/1",
            "attachments": [
                {"title": "Annex", "type": "document", "file_key": "cas/2", "tags": ["Annex"]}
            ],
        },
    )
    assert created.applied_result is not None
    document_id = created.applied_result[0]["result_id"]
    annex = await db_session.scalar(select(Material).where(Material.title == "Annex"))
    assert annex is not None
    assert annex.directory_id == directory.id
    await db_session.refresh(annex, ["tags"])
    assert [tag.name for tag in annex.tags] == ["annex"]

    attached = await _apply(
        db_session,
        admin,
        {
            "op": "create_material",
            # The directory of the document wins.
            "directory_id": None,
            "parent_material_id": document_id,
            "title": "Later",
            "type": "document",
        },
    )
    later = await db_session.scalar(select(Material).where(Material.title == "Later"))
    assert later is not None and later.directory_id == directory.id
    await _revert_is_refused(db_session, created, admin, "was attached")
    await revert_pr_service(db_session, attached.id, admin)

    replaced = await _apply(
        db_session,
        admin,
        {"op": "edit_material", "material_id": document_id, "file_key": "cas/3"},
    )
    await _revert_is_refused(db_session, created, admin, "replaced the file")
    await revert_pr_service(db_session, replaced.id, admin)

    await revert_pr_service(db_session, created.id, admin)
    assert await db_session.scalar(select(Material.id)) is None


async def test_undelete_of_a_directory_leaves_earlier_deletions_alone(
    db_session: AsyncSession, admin: User
) -> None:
    root = await _directory(db_session, "Root")
    child = await _directory(db_session, "Child", root)
    removed_child = await _directory(db_session, "Removed", root)
    in_removed_child = await _document(db_session, "Inside", removed_child)
    document = await _document(db_session, "Course", child)
    annex = await _document(db_session, "Annex", child, document)
    moderated = await _document(db_session, "Moderated", child)
    moderated_annex = await _document(db_session, "Hidden", child, document)

    for item in (moderated, moderated_annex):
        await _apply(db_session, admin, {"op": "delete_material", "material_id": str(item.id)})
    await _apply(
        db_session, admin, {"op": "delete_directory", "directory_id": str(removed_child.id)}
    )
    before = await _tree(db_session)

    deletion = await _apply(
        db_session, admin, {"op": "delete_directory", "directory_id": str(root.id)}
    )
    for item in (root, child, document, annex):
        assert not await _live(db_session, item)

    await revert_pr_service(db_session, deletion.id, admin)
    assert await _tree(db_session) == before
    for item in (moderated, moderated_annex, removed_child, in_removed_child):
        assert not await _live(db_session, item)


async def test_undelete_of_a_document_with_a_reused_name(
    db_session: AsyncSession, admin: User
) -> None:
    directory = await _directory(db_session, "Dir")
    document = await _document(db_session, "Course", directory)
    annex = await _document(db_session, "Annex", directory, document)
    moderated = await _document(db_session, "Hidden", directory, document)
    await _apply(db_session, admin, {"op": "delete_material", "material_id": str(moderated.id)})
    deletion = await _apply(
        db_session, admin, {"op": "delete_material", "material_id": str(document.id)}
    )
    for title in ("Course", "Annex"):
        await _apply(
            db_session,
            admin,
            {
                "op": "create_material",
                "directory_id": str(directory.id),
                "title": title,
                "type": "document",
            },
        )

    db_session.info[PostCommitKey.JOBS] = []
    db_session.info.pop(PostCommitKey.JOB_KEYS, None)
    await revert_pr_service(db_session, deletion.id, admin)

    rows = {row[0]: row for row in (await _tree(db_session))["materials"]}
    assert (rows[str(document.id)][2], rows[str(document.id)][-1]) == ("course-2", True)
    assert (rows[str(annex.id)][2], rows[str(annex.id)][-1]) == ("annex-2", True)
    assert rows[str(moderated.id)][-1] is False
    live_versions = set(await db_session.scalars(select(MaterialVersion.material_id)))
    assert live_versions == {document.id, annex.id}
    # Attachments are searchable again too.
    jobs = db_session.info[PostCommitKey.JOBS]
    assert (JobKind.INDEX_MATERIAL, document.id) in jobs
    assert (JobKind.INDEX_MATERIAL, annex.id) in jobs


async def test_undeleted_attachment_joins_its_moved_document(
    db_session: AsyncSession, admin: User
) -> None:
    source, target = await _directory(db_session, "Source"), await _directory(db_session, "Target")
    document = await _document(db_session, "Course", source)
    annex = await _document(db_session, "Annex", source, document)
    deletion = await _apply(
        db_session, admin, {"op": "delete_material", "material_id": str(annex.id)}
    )
    await _apply(
        db_session,
        admin,
        {
            "op": "move_item",
            "target_type": "material",
            "target_id": str(document.id),
            "new_parent_id": str(target.id),
        },
        {"op": "delete_directory", "directory_id": str(source.id)},
    )
    await revert_pr_service(db_session, deletion.id, admin)
    assert await _live(db_session, annex)
    assert annex.directory_id == target.id


async def test_account_deletion_cancels_open_contributions(db_session: AsyncSession) -> None:
    author = User(email="author@example.com", display_name="Author", role=UserRole.STUDENT)
    db_session.add(author)
    await db_session.flush()
    pending, approved = (
        PullRequest(
            status=status,
            title="Contribution",
            payload=[{"op": "create_directory", "name": "New"}],
            summary_types=[],
            author_id=author.id,
            approved_at=datetime.now(UTC),
        )
        for status in (PRStatus.OPEN, PRStatus.APPROVED)
    )
    db_session.add_all([pending, approved])
    await db_session.flush()
    db_session.add(PRFileClaim(file_key=f"cas/{uuid.uuid4().hex}", pr_id=pending.id))
    await db_session.flush()

    with patch("app.core.database.redis.redis_client", AsyncMock()):
        await hard_delete_user(db_session, author)

    await db_session.refresh(pending)
    await db_session.refresh(approved)
    assert (pending.status, approved.status) == (PRStatus.CANCELLED, PRStatus.APPROVED)
    assert await db_session.scalar(select(PRFileClaim.file_key)) is None


@pytest.mark.parametrize("at_root", [False, True])
async def test_a_document_and_a_folder_never_share_an_address(
    db_session: AsyncSession, admin: User, at_root: bool
) -> None:
    parent = None if at_root else await _directory(db_session, "Dir")
    parent_id = str(parent.id) if parent else None
    document = {"op": "create_material", "directory_id": parent_id, "type": "document"}
    folder = {"op": "create_directory", "parent_id": parent_id, "type": "folder"}

    await _apply(db_session, admin, {**folder, "name": "Course"})
    await _apply(db_session, admin, {**document, "title": "Course"})
    await _apply(db_session, admin, {**document, "title": "Exam"})
    await _apply(db_session, admin, {**folder, "name": "Exam"})

    documents = await db_session.execute(select(Material.title, Material.slug))
    folders = await db_session.execute(select(Directory.name, Directory.slug))
    assert dict(documents.tuples().all()) == {"Course": "course-2", "Exam": "exam"}
    slugs = dict(folders.tuples().all())
    assert (slugs["Course"], slugs["Exam"]) == ("course", "exam-2")


async def test_a_folder_does_not_return_over_a_document(
    db_session: AsyncSession, admin: User
) -> None:
    parent = await _directory(db_session, "Dir")
    folder = await _directory(db_session, "Course", parent)
    deletion = await _apply(
        db_session, admin, {"op": "delete_directory", "directory_id": str(folder.id)}
    )
    await _document(db_session, "Course", parent)

    await _revert_is_refused(db_session, deletion, admin, "already in use")


async def test_a_folder_does_not_move_over_a_document(
    db_session: AsyncSession, admin: User
) -> None:
    target = await _directory(db_session, "Target")
    await _document(db_session, "Course", target)
    folder = await _directory(db_session, "Course")

    with pytest.raises(ConflictError, match="already in use"):
        await _apply(
            db_session,
            admin,
            {
                "op": "move_item",
                "target_type": "directory",
                "target_id": str(folder.id),
                "new_parent_id": str(target.id),
            },
        )


async def test_a_deleted_document_returns_next_to_a_folder_of_its_name(
    db_session: AsyncSession, admin: User
) -> None:
    parent = await _directory(db_session, "Dir")
    document = await _document(db_session, "Course", parent)
    deletion = await _apply(
        db_session, admin, {"op": "delete_material", "material_id": str(document.id)}
    )
    await _directory(db_session, "Course", parent)

    await revert_pr_service(db_session, deletion.id, admin)
    await db_session.refresh(document)
    assert document.slug == "course-2"
