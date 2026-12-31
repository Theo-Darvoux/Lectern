import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.directory import Directory
from app.models.material import Material
from app.models.user import User, UserRole


async def _create_user(db: AsyncSession, role: UserRole = UserRole.STUDENT) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        display_name="Tester",
        role=role,
        onboarded=True,
        gdpr_consent=True,
    )
    db.add(user)
    await db.flush()
    return user


async def _create_directory(
    db: AsyncSession,
    user: User,
    parent_id: uuid.UUID | None = None,
    name: str = "Dir",
    slug: str = "dir",
) -> Directory:
    directory = Directory(
        id=uuid.uuid4(),
        parent_id=parent_id,
        name=name,
        slug=slug,
        type="folder",
        created_by=user.id,
    )
    db.add(directory)
    await db.flush()
    return directory


async def _create_material(db: AsyncSession, directory, user) -> Material:
    material = Material(
        id=uuid.uuid4(),
        directory_id=directory.id,
        title="Mat",
        slug="mat",
        type="pdf",
        author_id=user.id,
    )
    db.add(material)
    await db.flush()
    return material


def _auth_headers(user: User) -> dict[str, str]:
    from app.core.security.security import create_access_token

    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


async def test_resolve_paths_batches_multiple_directory_paths(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _create_user(db_session)
    root = await _create_directory(db_session, user, name="Root", slug="root-batch")
    child = await _create_directory(
        db_session, user, parent_id=root.id, name="Child", slug="child-batch"
    )
    sibling = await _create_directory(
        db_session, user, parent_id=root.id, name="Sibling", slug="sibling-batch"
    )
    await db_session.commit()

    response = await client.post(
        "/api/directories/resolve-paths",
        json={"directory_ids": [str(child.id), str(sibling.id)], "material_ids": []},
        headers=_auth_headers(user),
    )
    assert response.status_code == 200
    paths = response.json()["directories"]
    assert [item["id"] for item in paths[str(child.id)]] == [str(root.id), str(child.id)]
    assert [item["id"] for item in paths[str(sibling.id)]] == [str(root.id), str(sibling.id)]


async def test_resolve_paths_rejects_unbounded_identifier_fanout(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    ids = [str(uuid.uuid4()) for _ in range(251)]

    response = await client.post(
        "/api/directories/resolve-paths",
        json={"directory_ids": ids, "material_ids": []},
        headers=_auth_headers(user),
    )
    assert response.status_code == 422


async def test_resolve_paths_combined_budget_counts_both_namespaces(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()

    # This shape used to pass a set-union budget because almost every UUID is
    # duplicated across the two namespaces, despite representing 251 units of
    # request work before material->directory expansion.
    directory_ids = [uuid.uuid4() for _ in range(126)]
    material_ids = directory_ids[:125]

    response = await client.post(
        "/api/directories/resolve-paths",
        json={
            "directory_ids": [str(value) for value in directory_ids],
            "material_ids": [str(value) for value in material_ids],
        },
        headers=_auth_headers(user),
    )
    assert response.status_code == 422


@pytest.mark.parametrize("field", ["icon", "color"])
async def test_directory_appearance_is_announced_after_the_commit(
    client: AsyncClient, db_session: AsyncSession, field: str
) -> None:
    staff = await _create_user(db_session, UserRole.MODERATOR)
    directory = await _create_directory(db_session, staff)
    await db_session.commit()

    with patch("app.routers.directories.add_post_commit_sse") as announce:
        response = await client.patch(
            f"/api/directories/{directory.id}/{field}",
            json={field: "book"},
            headers=_auth_headers(staff),
        )

    assert response.status_code == 200
    _session, topic, event = announce.call_args.args
    assert topic == str(directory.id)
    assert event == {"type": f"directory_{field}_updated", field: "book"}


async def test_content_status_reindexes_materials_and_directories(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    staff = await _create_user(db_session, UserRole.MODERATOR)
    directory = await _create_directory(db_session, staff)
    material = await _create_material(db_session, directory, staff)
    await db_session.commit()

    with patch("app.routers.admin_operations.add_post_commit_job") as enqueue:
        response = await client.patch(
            "/api/admin/content/status",
            json={
                "material_ids": [str(material.id)],
                "directory_ids": [str(directory.id)],
                "status": "archived",
            },
            headers=_auth_headers(staff),
        )

    assert response.status_code == 200
    assert [call.args[1] for call in enqueue.call_args_list] == [
        ("index_materials_batch", [str(material.id)]),
        ("index_directories_batch", [str(directory.id)]),
    ]
