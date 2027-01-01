"""Tests for the batch pull request system."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.storage import concurrency as storage_concurrency
from app.models.directory import Directory
from app.models.material import Material
from app.models.upload import Upload
from app.models.user import User, UserRole
from app.services.pr import pr_directory_topics, topo_sort_operations

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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
    name: str = "TestDir",
    parent_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
) -> Directory:
    d = Directory(
        id=uuid.uuid4(),
        name=name,
        slug=name.lower().replace(" ", "-"),
        type="folder",
        parent_id=parent_id,
        created_by=user_id,
    )
    db.add(d)
    await db.flush()
    return d


async def _create_material(
    db: AsyncSession,
    directory_id: uuid.UUID,
    title: str = "TestMat",
    author_id: uuid.UUID | None = None,
) -> Material:
    m = Material(
        id=uuid.uuid4(),
        directory_id=directory_id,
        title=title,
        slug=title.lower().replace(" ", "-"),
        type="document",
        author_id=author_id,
        tags=[],
    )
    db.add(m)
    await db.flush()
    return m


def _auth_headers(user: User) -> dict[str, str]:
    from app.core.security.security import create_access_token

    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def mock_pr_deps(mock_redis):
    """Mock external dependencies for PR creation (MinIO check and Redis scan cache)."""
    with patch("app.services.pr.create.object_exists", new_callable=AsyncMock) as m_exists:
        m_exists.return_value = True

        # Mock redis.get to return something for scan checks (meaning scanned clean)
        # We use a side effect that only returns "clean" for scanned keys
        async def mock_get(key: str) -> str | None:
            if "scanned" in key:
                return '{"file_key": "dummy", "size": 1024, "mime_type": "application/pdf"}'
            return None

        mock_redis.get.side_effect = mock_get

        yield m_exists, mock_redis


# ---------------------------------------------------------------------------
# Unit tests for topo_sort_operations
# ---------------------------------------------------------------------------


class TestTopoSort:
    def test_no_dependencies(self) -> None:
        ops = [
            {"op": "edit_material", "material_id": str(uuid.uuid4())},
            {"op": "edit_material", "material_id": str(uuid.uuid4())},
        ]
        result = topo_sort_operations(ops)
        assert result == ops

    def test_directory_before_material(self) -> None:
        ops = [
            {
                "op": "create_material",
                "temp_id": "$mat-1",
                "directory_id": "$dir-1",
                "title": "File",
                "type": "document",
            },
            {
                "op": "create_directory",
                "temp_id": "$dir-1",
                "name": "Folder",
            },
        ]
        result = topo_sort_operations(ops)
        # directory should come first
        assert result[0]["temp_id"] == "$dir-1"
        assert result[1]["temp_id"] == "$mat-1"

    def test_chain_dependency(self) -> None:
        ops = [
            {
                "op": "create_material",
                "directory_id": "$dir-2",
                "title": "File",
                "type": "document",
            },
            {
                "op": "create_directory",
                "temp_id": "$dir-2",
                "parent_id": "$dir-1",
                "name": "Sub",
            },
            {
                "op": "create_directory",
                "temp_id": "$dir-1",
                "name": "Root",
            },
        ]
        result = topo_sort_operations(ops)
        names = [r.get("name") or r.get("title") for r in result]
        assert names == ["Root", "Sub", "File"]

    def test_cyclic_raises(self) -> None:
        from app.core.common.exceptions import BadRequestError

        ops = [
            {
                "op": "create_directory",
                "temp_id": "$a",
                "parent_id": "$b",
                "name": "A",
            },
            {
                "op": "create_directory",
                "temp_id": "$b",
                "parent_id": "$a",
                "name": "B",
            },
        ]
        with pytest.raises(BadRequestError, match="Cyclic dependency"):
            topo_sort_operations(ops)


# ---------------------------------------------------------------------------
# Integration tests for PR creation
# ---------------------------------------------------------------------------


class TestCreateBatchPR:
    async def test_single_create_directory_op(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _create_user(db_session)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Test PR Title",
                "description": "Desc",
                "operations": [
                    {
                        "op": "create_directory",
                        "name": "NewDir",
                        "description": "A folder",
                    }
                ],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["title"] == "Test PR Title"
        assert len(data["payload"]) == 1
        assert data["payload"][0]["op"] == "create_directory"
        assert data["payload"][0]["name"] == "NewDir"

    async def test_multi_op_batch(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session)
        d = await _create_directory(db_session, "ExistingDir")
        m = await _create_material(db_session, d.id, "ExistingMat", user.id)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Multi-edit batch long",
                "operations": [
                    {"op": "edit_material", "material_id": str(m.id), "title": "Renamed"},
                    {"op": "create_directory", "name": "NewSub", "parent_id": str(d.id)},
                ],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert len(data["payload"]) == 2
        assert set(data["summary_types"]) == {"create_directory", "edit_material"}

    async def test_temp_id_batch_with_auto_approve(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Bureau users get auto-approved; this tests temp_id resolution end-to-end."""
        user = await _create_user(db_session, UserRole.BUREAU)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Folder + file batch long",
                "operations": [
                    {
                        "op": "create_directory",
                        "temp_id": "$dir-1",
                        "name": "BatchFolder",
                    },
                    {
                        "op": "create_material",
                        "temp_id": "$mat-1",
                        "directory_id": "$dir-1",
                        "title": "BatchFile",
                        "type": "document",
                    },
                ],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["status"] == "approved"

        # Verify items were actually created in DB
        result_dir = await db_session.execute(
            select(Directory).where(Directory.name == "BatchFolder")
        )
        folder = result_dir.scalar_one()
        assert folder is not None

        result_mat = await db_session.execute(select(Material).where(Material.title == "BatchFile"))
        file = result_mat.scalar_one()
        assert file.directory_id == folder.id

    async def test_duplicate_temp_id_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _create_user(db_session)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Bad PR Title",
                "operations": [
                    {"op": "create_directory", "temp_id": "$dup", "name": "Dir1"},
                    {"op": "create_directory", "temp_id": "$dup", "name": "Dir2"},
                ],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 422

    async def test_empty_operations_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _create_user(db_session)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={"title": "Empty Title", "operations": []},
            headers=_auth_headers(user),
        )
        assert resp.status_code == 422

    async def test_five_pr_limit(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session)
        await db_session.commit()

        # Create 5 PRs
        for i in range(5):
            resp = await client.post(
                "/api/pull-requests",
                json={
                    "title": f"PR {i} long",
                    "operations": [{"op": "create_directory", "name": f"Dir {i}"}],
                },
                headers=_auth_headers(user),
            )
            assert resp.status_code == 201

        # 6th should fail
        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "PR 6 long",
                "operations": [{"op": "create_directory", "name": "Dir 6"}],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 400
        assert "5 contributions pending" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Approve/Reject & Execution
# ---------------------------------------------------------------------------


class TestApproveReject:
    async def test_approve_executes_batch(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        student = await _create_user(db_session, UserRole.STUDENT)
        mod = await _create_user(db_session, UserRole.BUREAU)
        d = await _create_directory(db_session, "Target")
        await db_session.commit()

        # Create PR
        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Batch PR Long",
                "operations": [
                    {
                        "op": "create_material",
                        "directory_id": str(d.id),
                        "title": "NewMat",
                        "type": "document",
                    },
                    {
                        "op": "edit_directory",
                        "directory_id": str(d.id),
                        "description": "Updated",
                    },
                ],
            },
            headers=_auth_headers(student),
        )
        assert resp.status_code == 201, resp.text
        pr_id = resp.json()["id"]

        # Approve it
        resp = await client.post(
            f"/api/pull-requests/{pr_id}/approve",
            headers=_auth_headers(mod),
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

        # Verify side effects
        await db_session.refresh(d)
        assert d.description == "Updated"

        res = await db_session.execute(select(Material).where(Material.title == "NewMat"))
        assert res.scalar_one().directory_id == d.id

    @patch("app.services.pr.create.object_exists", new_callable=AsyncMock)
    @patch("app.core.storage.facade.delete_object", new_callable=AsyncMock)
    async def test_reject_cleans_up_files(
        self,
        mock_delete: AsyncMock,
        mock_exists: AsyncMock,
        client: AsyncClient,
        db_session: AsyncSession,
    ) -> None:
        mock_exists.return_value = True
        student = await _create_user(db_session, UserRole.STUDENT)
        mod = await _create_user(db_session, UserRole.BUREAU)
        d = await _create_directory(db_session, "Dir", user_id=student.id)
        await db_session.commit()

        file_key = f"uploads/{student.id}/{uuid.uuid4()}/test.pdf"

        # The PR endpoint verifies that file_key exists in Upload table with status 'clean'
        upload_id_str = file_key.split("/")[2]
        upload_row = Upload(
            upload_id=upload_id_str,
            user_id=student.id,
            quarantine_key=f"quarantine/{student.id}/{upload_id_str}/test.pdf",
            final_key=file_key,
            status="clean",
            filename="test.pdf",
        )
        db_session.add(upload_row)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "With file long",
                "operations": [
                    {
                        "op": "create_material",
                        "directory_id": str(d.id),
                        "title": "FileItem",
                        "type": "document",
                        "file_key": file_key,
                    },
                ],
            },
            headers=_auth_headers(student),
        )
        assert resp.status_code == 201, resp.text
        pr_id = resp.json()["id"]

        resp = await client.post(
            f"/api/pull-requests/{pr_id}/reject",
            json={"reason": "This file does not meet quality standards for the platform."},
            headers=_auth_headers(mod),
        )
        assert resp.status_code == 200

        jobs = db_session.info.get("post_commit_jobs", [])
        assert any(j[0] == "delete_storage_objects" and j[1] == [file_key] for j in jobs)


class TestListFilters:
    """Search, operation filter and sort apply to the whole list, not one page."""

    async def _seed(self, db: AsyncSession) -> tuple[User, User, User]:
        from datetime import UTC, datetime, timedelta

        from app.models.pull_request import PullRequest

        alice = await _create_user(db)
        alice.display_name = "Alice Martin"
        bob = await _create_user(db)
        bob.display_name = "Bob Durand"
        mod = await _create_user(db, UserRole.MODERATOR)
        now = datetime.now(UTC)
        rows = [
            ("Linear algebra notes", alice, False, ["create_material"], 1, now - timedelta(days=3)),
            ("Rename chapter folders", alice, True, ["edit_directory"], 1, now - timedelta(days=2)),
            ("Big reorganisation", bob, False, ["create_directory", "move_item"], 5, now),
        ]
        for title, author, anonymous, types, op_count, created in rows:
            db.add(
                PullRequest(
                    title=title,
                    author_id=author.id,
                    is_anonymous=anonymous,
                    summary_types=types,
                    payload=[{"op": types[0]}] * op_count,
                    created_at=created,
                )
            )
        await db.commit()
        return alice, bob, mod

    async def _titles(self, client: AsyncClient, user: User, query: str) -> list[str]:
        resp = await client.get(f"/api/pull-requests?{query}", headers=_auth_headers(user))
        assert resp.status_code == 200
        return [pr["title"] for pr in resp.json()]

    async def test_search_matches_title_and_author_across_pages(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        _, bob, _ = await self._seed(db_session)

        # limit=1: the match must be found even though it is not on the first page.
        resp = await client.get(
            "/api/pull-requests?search=algebra&limit=1", headers=_auth_headers(bob)
        )
        assert [pr["title"] for pr in resp.json()] == ["Linear algebra notes"]
        assert resp.headers["X-Total-Count"] == "1"
        assert await self._titles(client, bob, "search=durand") == ["Big reorganisation"]

    async def test_author_search_does_not_reveal_anonymous_authors(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        alice, bob, mod = await self._seed(db_session)

        assert await self._titles(client, bob, "search=alice") == ["Linear algebra notes"]
        assert set(await self._titles(client, alice, "search=alice")) == {
            "Linear algebra notes",
            "Rename chapter folders",
        }
        assert set(await self._titles(client, mod, "search=alice")) == {
            "Linear algebra notes",
            "Rename chapter folders",
        }

    async def test_op_type_filter_and_sort(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        _, bob, _ = await self._seed(db_session)

        assert await self._titles(client, bob, "op_type=directory&sort=oldest") == [
            "Rename chapter folders",
            "Big reorganisation",
        ]
        assert await self._titles(client, bob, "op_type=create_material") == [
            "Linear algebra notes"
        ]
        assert (await self._titles(client, bob, "sort=changes"))[0] == "Big reorganisation"
        assert (await self._titles(client, bob, "sort=oldest"))[0] == "Linear algebra notes"
        resp = await client.get("/api/pull-requests?op_type=bogus", headers=_auth_headers(bob))
        assert resp.status_code == 422


class TestListAndGet:
    async def test_list_prs(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session, UserRole.STUDENT)
        await db_session.commit()

        await client.post(
            "/api/pull-requests",
            json={
                "title": "PR 1 long",
                "operations": [{"op": "create_directory", "name": "D1"}],
            },
            headers=_auth_headers(user),
        )
        await client.post(
            "/api/pull-requests",
            json={
                "title": "PR 2 long",
                "operations": [{"op": "create_directory", "name": "D2"}],
            },
            headers=_auth_headers(user),
        )

        resp = await client.get("/api/pull-requests", headers=_auth_headers(user))
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) >= 2

        titles = [p["title"] for p in data]
        assert "PR 1 long" in titles
        assert "PR 2 long" in titles

    async def test_get_pr_by_id(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "FetchMe Long",
                "operations": [{"op": "create_directory", "name": "D"}],
            },
            headers=_auth_headers(user),
        )
        pr_id = resp.json()["id"]

        resp = await client.get(f"/api/pull-requests/{pr_id}", headers=_auth_headers(user))
        assert resp.status_code == 200
        assert resp.json()["title"] == "FetchMe Long"

    async def test_get_nonexistent_pr(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session)
        await db_session.commit()
        resp = await client.get(f"/api/pull-requests/{uuid.uuid4()}", headers=_auth_headers(user))
        assert resp.status_code == 404


class TestComments:
    async def test_add_comment(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "CommentMe Long",
                "operations": [{"op": "create_directory", "name": "D"}],
            },
            headers=_auth_headers(user),
        )
        pr_id = resp.json()["id"]

        resp = await client.post(
            f"/api/pull-requests/{pr_id}/comments",
            json={"body": "Nice PR!"},
            headers=_auth_headers(user),
        )
        assert resp.status_code == 200
        assert resp.json()["body"] == "Nice PR!"

    async def test_list_comments(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Valid PR Title Long",
                "operations": [{"op": "create_directory", "name": "D"}],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201, resp.text
        pr_id = resp.json()["id"]

        await client.post(
            f"/api/pull-requests/{pr_id}/comments",
            json={"body": "C1"},
            headers=_auth_headers(user),
        )

        resp = await client.get(f"/api/pull-requests/{pr_id}/comments", headers=_auth_headers(user))
        assert resp.status_code == 200
        assert len(resp.json()) == 1


class TestDeleteOperations:
    async def test_delete_material_op(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session, UserRole.BUREAU)
        d = await _create_directory(db_session)
        m = await _create_material(db_session, d.id)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Delete Mat Long",
                "operations": [{"op": "delete_material", "material_id": str(m.id)}],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201
        assert resp.json()["status"] == "approved"

        # Check it's gone
        res = await db_session.execute(select(Material).where(Material.id == m.id))
        assert res.scalar_one_or_none() is None

    async def test_delete_directory_op(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session, UserRole.BUREAU)
        d = await _create_directory(db_session, "ToBeDeleted")
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Delete Dir Long",
                "operations": [{"op": "delete_directory", "directory_id": str(d.id)}],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201

        res = await db_session.execute(select(Directory).where(Directory.id == d.id))
        assert res.scalar_one_or_none() is None


class TestMoveOperation:
    async def test_move_material(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session, UserRole.BUREAU)
        d1 = await _create_directory(db_session, "D1")
        d2 = await _create_directory(db_session, "D2")
        m = await _create_material(db_session, d1.id)
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Move Mat Long",
                "operations": [
                    {
                        "op": "move_item",
                        "target_type": "material",
                        "target_id": str(m.id),
                        "new_parent_id": str(d2.id),
                    }
                ],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201

        await db_session.refresh(m)
        assert m.directory_id == d2.id


class TestEditOperations:
    async def test_edit_material(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session, UserRole.BUREAU)
        d = await _create_directory(db_session)
        m = await _create_material(db_session, d.id, title="Old")
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Edit Mat Long",
                "operations": [
                    {
                        "op": "edit_material",
                        "material_id": str(m.id),
                        "title": "New Title",
                        "description": "New Desc",
                    }
                ],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201

        await db_session.refresh(m)
        assert m.title == "New Title"
        assert m.description == "New Desc"

    async def test_edit_directory(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _create_user(db_session, UserRole.BUREAU)
        d = await _create_directory(db_session, name="OldDir")
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Edit Dir Long",
                "operations": [
                    {
                        "op": "edit_directory",
                        "directory_id": str(d.id),
                        "name": "NewDirName",
                    }
                ],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201

        await db_session.refresh(d)
        assert d.name == "NewDirName"


class TestModeratorAutoApprove:
    @pytest.mark.asyncio
    async def test_moderator_auto_approve(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Test that moderators get auto-approved if auto_approve is True."""
        # Create a moderator user with auto_approve enabled (default is True)
        user = await _create_user(db_session, UserRole.MODERATOR)
        user.auto_approve = True
        await db_session.commit()

        resp = await client.post(
            "/api/pull-requests",
            json={
                "title": "Moderator Auto-Approve Test",
                "description": "This should be auto-approved",
                "operations": [
                    {
                        "op": "create_directory",
                        "name": "ModDir",
                    }
                ],
            },
            headers=_auth_headers(user),
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["status"] == "approved"
        assert data["author_id"] == str(user.id)


@pytest.mark.asyncio
async def test_pull_request_counts_by_status_and_author(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    from app.models.pull_request import PRStatus, PullRequest

    author = await _create_user(db_session)
    other = await _create_user(db_session)
    for owner, status in [
        (author, PRStatus.OPEN),
        (author, PRStatus.APPROVED),
        (other, PRStatus.OPEN),
        (other, PRStatus.REJECTED),
    ]:
        db_session.add(PullRequest(title="t", payload=[], author_id=owner.id, status=status))
    await db_session.commit()

    response = await client.get("/api/pull-requests/counts", headers=_auth_headers(author))

    assert response.status_code == 200
    assert response.json() == {"open": 2, "approved": 1, "rejected": 1, "cancelled": 0, "mine": 2}


@pytest.mark.asyncio
async def test_pr_directory_topics_ignore_invalid_legacy_identifiers(
    db_session: AsyncSession,
) -> None:
    valid_id = uuid.uuid4()
    payload = [
        {"parent_id": f"pr_updates:{uuid.uuid4()}"},
        {"directory_id": f"notifications:{uuid.uuid4()}"},
        {"parent_id": "$temporary"},
        {"directory_id": str(valid_id)},
    ]
    assert await pr_directory_topics(db_session, payload) == {str(valid_id)}


@pytest.mark.asyncio
async def test_pr_directory_topics_resolve_real_operation_parents(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session)
    source = await _create_directory(db_session, "Source", user_id=user.id)
    destination = await _create_directory(db_session, "Destination", user_id=user.id)
    parent = await _create_material(db_session, destination.id, "Parent", user.id)
    moving = await _create_material(db_session, source.id, "Moving", user.id)
    payload = [
        {
            "op": "create_material",
            "directory_id": str(source.id),
            "parent_material_id": str(parent.id),
        },
        {
            "op": "move_item",
            "target_type": "material",
            "target_id": str(moving.id),
            "new_parent_id": str(destination.id),
        },
        {"op": "edit_material", "material_id": str(uuid.uuid4())},
        {"op": "delete_material", "material_id": str(uuid.uuid4())},
        {"op": "edit_directory", "directory_id": str(source.id)},
        {"op": "create_material", "directory_id": "$unresolved"},
    ]

    assert await pr_directory_topics(db_session, payload) == {
        str(source.id),
        str(destination.id),
    }

    moving.directory_id = destination.id
    await db_session.flush()
    applied_move = {
        **payload[1],
        "pre_state": {"prev_directory_id": str(source.id)},
    }
    assert await pr_directory_topics(db_session, [applied_move]) == {
        str(source.id),
        str(destination.id),
    }


@pytest.mark.asyncio
async def test_pr_directory_topics_resolve_temp_parents_only_when_known(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session)
    source = await _create_directory(db_session, "Source", user_id=user.id)
    destination = await _create_directory(db_session, "Destination", user_id=user.id)
    indirect = [
        {
            "op": "create_material",
            "temp_id": "$parent",
            "directory_id": str(source.id),
        },
        {
            "op": "create_material",
            "directory_id": str(destination.id),
            "parent_material_id": "$parent",
        },
    ]
    assert await pr_directory_topics(db_session, indirect) == {str(source.id)}

    future_directory_id = uuid.uuid4()
    applied = [
        {
            "op": "create_directory",
            "temp_id": "$dir",
            "parent_id": str(source.id),
            "result_id": str(future_directory_id),
        },
        {
            "op": "create_material",
            "directory_id": "$dir",
            "result_id": str(uuid.uuid4()),
        },
    ]
    assert await pr_directory_topics(db_session, applied) == {
        str(source.id),
        str(future_directory_id),
    }


@pytest.mark.asyncio
async def test_pr_directory_topics_batches_parent_lookup_queries(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, "Batch", user_id=user.id)
    materials = [
        Material(
            id=uuid.uuid4(),
            directory_id=directory.id,
            title=f"Material {index}",
            slug=f"material-{index}",
            type="document",
            author_id=user.id,
            tags=[],
        )
        for index in range(501)
    ]
    db_session.add_all(materials)
    await db_session.commit()
    payload = [
        {"op": "edit_material", "material_id": str(material.id)}
        for material in materials
    ]
    original_execute = db_session.execute
    query_count = 0

    async def counted_execute(*args: object, **kwargs: object):
        nonlocal query_count
        query_count += 1
        return await original_execute(*args, **kwargs)

    monkeypatch.setattr(db_session, "execute", counted_execute)
    topics = await pr_directory_topics(db_session, payload)

    assert topics == {str(directory.id)}
    assert query_count == 2


@pytest.mark.asyncio
async def test_forged_sse_parent_id_is_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    from app.models.pull_request import PullRequest

    user = await _create_user(db_session)
    await db_session.commit()
    response = await client.post(
        "/api/pull-requests",
        headers=_auth_headers(user),
        json={
            "title": "Forged SSE topic",
            "operations": [
                {
                    "op": "create_directory",
                    "name": "Invalid parent",
                    "parent_id": f"pr_updates:{uuid.uuid4()}",
                }
            ],
        },
    )
    assert response.status_code == 422
    assert await db_session.scalar(select(func.count()).select_from(PullRequest)) == 0


@pytest.mark.asyncio
async def test_staff_attachment_and_total_file_limits(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_pr_deps: tuple[AsyncMock, AsyncMock],
) -> None:
    staff = await _create_user(db_session, UserRole.BUREAU)
    staff.auto_approve = False
    await db_session.commit()
    object_exists, _redis = mock_pr_deps

    def attachments(count: int) -> list[dict[str, str]]:
        return [
            {
                "title": f"Attachment {index}",
                "type": "document",
                "file_key": f"uploads/{staff.id}/{uuid.uuid4().hex}/file.pdf",
            }
            for index in range(count)
        ]

    def material(title: str, files: list[dict[str, str]]) -> dict[str, object]:
        return {
            "op": "create_material",
            "title": title,
            "type": "document",
            "attachments": files,
        }

    too_many_attachments = await client.post(
        "/api/pull-requests",
        headers=_auth_headers(staff),
        json={
            "title": "Staff attachment cap",
            "operations": [material("Material", attachments(51))],
        },
    )
    assert too_many_attachments.status_code == 400
    assert "at most 50 attachments" in too_many_attachments.text

    operations = [material(f"Material {index}", attachments(50)) for index in range(4)]
    operations.append(material("Material 4", attachments(1)))
    too_many_files = await client.post(
        "/api/pull-requests",
        headers=_auth_headers(staff),
        json={"title": "Total file cap", "operations": operations},
    )
    assert too_many_files.status_code == 400
    assert "at most 200 files" in too_many_files.text
    assert object_exists.await_count == 0


@pytest.mark.asyncio
async def test_storage_checks_have_bounded_concurrency(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_pr_deps: tuple[AsyncMock, AsyncMock],
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    object_exists, _redis = mock_pr_deps
    active = 0
    max_active = 0

    async def slow_exists(_key: str) -> bool:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.01)
            return True
        finally:
            active -= 1

    object_exists.side_effect = slow_exists
    files = [
        {
            "title": f"Attachment {index}",
            "type": "document",
            "file_key": f"uploads/{user.id}/{uuid.uuid4().hex}/file.pdf",
        }
        for index in range(20)
    ]
    for attachment in files:
        file_key = attachment["file_key"]
        db_session.add(
            Upload(
                upload_id=file_key.split("/")[2],
                user_id=user.id,
                final_key=file_key,
                status="clean",
                filename="file.pdf",
            )
        )
    await db_session.commit()

    response = await client.post(
        "/api/pull-requests",
        headers=_auth_headers(user),
        json={
            "title": "Bounded storage checks",
            "operations": [
                {
                    "op": "create_material",
                    "title": "Material",
                    "type": "document",
                    "attachments": files,
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    assert object_exists.await_count == 20
    assert 2 <= max_active <= 10


@pytest.mark.asyncio
async def test_storage_guard_is_shared_by_concurrent_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "test")
    active = 0
    max_active = 0

    async def caller() -> None:
        nonlocal active, max_active
        async with storage_concurrency.storage_object_exists_guard():
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.01)
            finally:
                active -= 1

    await asyncio.gather(*(caller() for _ in range(25)))
    assert max_active == storage_concurrency.STORAGE_OBJECT_EXISTS_CONCURRENCY


@pytest.mark.asyncio
async def test_storage_guard_uses_distributed_limit_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    active = 0
    max_active = 0

    @asynccontextmanager
    async def fake_semaphore(*args: object, **kwargs: object):
        nonlocal active, max_active
        calls.append((args, kwargs))
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.01)
            yield
        finally:
            active -= 1

    monkeypatch.setattr(storage_concurrency, "redis_semaphore", fake_semaphore)

    async def caller() -> None:
        async with storage_concurrency.storage_object_exists_guard():
            await asyncio.sleep(0)

    await asyncio.gather(*(caller() for _ in range(25)))
    assert len(calls) == 25
    assert max_active == storage_concurrency.STORAGE_OBJECT_EXISTS_CONCURRENCY
    assert all(call[1]["limit"] == 10 for call in calls)


@pytest.mark.asyncio
async def test_storage_check_failure_waits_for_every_call(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_pr_deps: tuple[AsyncMock, AsyncMock],
) -> None:
    user = await _create_user(db_session)
    object_exists, _redis = mock_pr_deps
    files = [
        {
            "title": f"Attachment {index}",
            "type": "document",
            "file_key": f"uploads/{user.id}/{index:03d}/file.pdf",
        }
        for index in range(20)
    ]
    for attachment in files:
        file_key = attachment["file_key"]
        db_session.add(
            Upload(
                upload_id=file_key.split("/")[2],
                user_id=user.id,
                final_key=file_key,
                status="clean",
                filename="file.pdf",
            )
        )
    await db_session.commit()
    keys = {attachment["file_key"] for attachment in files}
    failing_key = sorted(keys)[0]
    started: set[str] = set()
    finished: set[str] = set()

    async def fail_one(key: str) -> bool:
        started.add(key)
        try:
            if key == failing_key:
                await asyncio.sleep(0)
                raise RuntimeError("S3 unavailable")
            await asyncio.sleep(0.02)
            return True
        finally:
            finished.add(key)

    object_exists.side_effect = fail_one
    with pytest.raises(RuntimeError, match="S3 unavailable"):
        await client.post(
            "/api/pull-requests",
            headers=_auth_headers(user),
            json={
                "title": "S3 failure settlement",
                "operations": [
                    {
                        "op": "create_material",
                        "title": "Material",
                        "type": "document",
                        "attachments": files,
                    }
                ],
            },
        )

    assert started == keys
    assert finished == keys
    assert object_exists.await_count == 20


async def _allow_clean_files(
    db: AsyncSession, user: User, files: list[dict[str, str]]
) -> None:
    for attachment in files:
        file_key = attachment["file_key"]
        db.add(
            Upload(
                upload_id=file_key.split("/")[2],
                user_id=user.id,
                final_key=file_key,
                status="clean",
                filename="file.pdf",
            )
        )
    await db.commit()


def _attachments(user: User, count: int, *, offset: int = 0) -> list[dict[str, str]]:
    return [
        {
            "title": f"Attachment {index}",
            "type": "document",
            "file_key": f"uploads/{user.id}/{index:03d}/file.pdf",
        }
        for index in range(offset, offset + count)
    ]


def _material(title: str, files: list[dict[str, str]]) -> dict[str, object]:
    return {
        "op": "create_material",
        "title": title,
        "type": "document",
        "attachments": files,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.STUDENT, UserRole.MODERATOR, UserRole.BUREAU])
@pytest.mark.parametrize(("count", "expected"), [(50, 201), (51, 400)])
async def test_attachment_limit_boundaries_for_every_role(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_pr_deps: tuple[AsyncMock, AsyncMock],
    role: UserRole,
    count: int,
    expected: int,
) -> None:
    user = await _create_user(db_session, role)
    user.auto_approve = False
    files = _attachments(user, count)
    await _allow_clean_files(db_session, user, files)
    object_exists, _redis = mock_pr_deps

    response = await client.post(
        "/api/pull-requests",
        headers=_auth_headers(user),
        json={
            "title": f"Attachment boundary {count}",
            "operations": [_material("Material", files)],
        },
    )

    assert response.status_code == expected, response.text
    assert object_exists.await_count == (count if expected == 201 else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.STUDENT, UserRole.MODERATOR, UserRole.BUREAU])
@pytest.mark.parametrize(("count", "expected"), [(200, 201), (201, 400)])
async def test_total_file_limit_boundaries_for_every_role(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_pr_deps: tuple[AsyncMock, AsyncMock],
    role: UserRole,
    count: int,
    expected: int,
) -> None:
    user = await _create_user(db_session, role)
    user.auto_approve = False
    files = _attachments(user, count)
    await _allow_clean_files(db_session, user, files)
    operations = [
        _material(f"Material {index}", files[offset : offset + 50])
        for index, offset in enumerate(range(0, count, 50))
    ]
    object_exists, _redis = mock_pr_deps

    response = await client.post(
        "/api/pull-requests",
        headers=_auth_headers(user),
        json={"title": f"File boundary {count}", "operations": operations},
    )

    assert response.status_code == expected, response.text
    assert object_exists.await_count == (count if expected == 201 else 0)


@pytest.mark.asyncio
async def test_total_file_limit_counts_distinct_keys_not_duplicate_references(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_pr_deps: tuple[AsyncMock, AsyncMock],
) -> None:
    user = await _create_user(db_session)
    user.auto_approve = False
    files = _attachments(user, 200)
    await _allow_clean_files(db_session, user, files)
    operations = [
        _material(f"Material {index}", files[offset : offset + 50])
        for index, offset in enumerate(range(0, 200, 50))
    ]
    operations.append(_material("Duplicate reference", [files[0]]))
    object_exists, _redis = mock_pr_deps

    response = await client.post(
        "/api/pull-requests",
        headers=_auth_headers(user),
        json={"title": "201 references to 200 files", "operations": operations},
    )

    assert response.status_code == 201, response.text
    assert object_exists.await_count == 200
