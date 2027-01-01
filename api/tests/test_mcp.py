"""Hosted MCP transport, authentication and pull-request contract tests."""

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp_types._v2026_07_28 import CallToolResult as ModernCallToolResult
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import redis as redis_core
from app.core.security.security import create_access_token
from app.mcp.server import (
    MCP_MAX_REQUEST_BODY_BYTES,
    MCP_MOUNT_PATH,
    build_mcp_app,
    create_mcp_server,
)
from app.mcp.validation import StrictToolArgumentsMiddleware
from app.models.directory import Directory
from app.models.material import MaterialVersion
from app.models.pull_request import PRStatus, PullRequest
from app.models.user import User, UserRole
from tests.test_material_text_content import fake_stream_object
from tests.test_pull_requests import _create_directory, _create_material, _create_user

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("client")]

_PROTOCOL_VERSION = "2025-11-25"
_OPERATION_NAMES = {
    "create_material",
    "edit_material",
    "delete_material",
    "create_directory",
    "edit_directory",
    "delete_directory",
    "move_item",
}


class _RateLimitRedis:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.commands: list[tuple[str, str]] = []

    async def get(self, _key: str) -> None:
        return None

    def pipeline(self, **_kwargs: object) -> "_RateLimitRedis":
        return self

    async def __aenter__(self) -> "_RateLimitRedis":
        self.commands = []
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def incr(self, key: str) -> "_RateLimitRedis":
        self.commands.append(("incr", key))
        return self

    async def expire(self, key: str, _ttl: int, nx: bool = False) -> "_RateLimitRedis":
        self.commands.append(("expire", key))
        return self

    async def execute(self) -> list[object]:
        results: list[object] = []
        for command, key in self.commands:
            if command == "incr":
                self.counts[key] = self.counts.get(key, 0) + 1
                results.append(self.counts[key])
            else:
                results.append(True)
        return results


def _token(user: User, *, session_id: str | None = None) -> str:
    token, _ = create_access_token(
        str(user.id),
        user.role.value,
        user.email,
        session_id=session_id,
        auth_generation=user.auth_generation or 0,
    )
    return token


async def _rpc(
    client: AsyncClient,
    method: str,
    *,
    token: str,
    params: dict | None = None,
    session: str | None = None,
    request_id: int | None = 1,
    headers: dict[str, str] | None = None,
):  # noqa: ANN202
    request_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        **(headers or {}),
    }
    request_headers["MCP-Protocol-Version"] = _PROTOCOL_VERSION
    if session:
        request_headers["Mcp-Session-Id"] = session
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return await client.post("/api/mcp/", headers=request_headers, json=message)


async def _initialize(client: AsyncClient, user: User) -> tuple[str, str]:
    token = _token(user)
    response = await _rpc(
        client,
        "initialize",
        token=token,
        params={
            "protocolVersion": _PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1"},
        },
    )
    assert response.status_code == 200, response.text
    session = response.headers.get("mcp-session-id", "")
    initialized = await _rpc(
        client,
        "notifications/initialized",
        token=token,
        session=session,
        request_id=None,
    )
    assert initialized.status_code == 202, initialized.text
    return token, session


async def _call_tool(
    client: AsyncClient,
    token: str,
    session: str,
    name: str,
    arguments: dict,
    *,
    request_id: int = 2,
) -> dict:
    response = await _rpc(
        client,
        "tools/call",
        token=token,
        session=session,
        request_id=request_id,
        params={"name": name, "arguments": arguments},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


@asynccontextmanager
async def _mcp_client() -> AsyncIterator[AsyncClient]:
    # ASGITransport does not run FastAPI's lifespan. Each test gets an independent
    # server/manager because the SDK deliberately allows only one run per instance.
    server = create_mcp_server()
    host = FastAPI()
    host.mount(MCP_MOUNT_PATH, build_mcp_app(server))
    async with server.session_manager.run():
        async with AsyncClient(
            transport=ASGITransport(app=host),
            base_url="http://localhost",
        ) as client:
            yield client


def _all_operations() -> list[dict]:
    return [
        {"op": "create_directory", "temp_id": "$dir", "name": "MCP folder"},
        {
            "op": "create_material",
            "temp_id": "$mat",
            "directory_id": "$dir",
            "title": "MCP material",
            "type": "document",
        },
        {"op": "edit_material", "material_id": "$mat", "title": "MCP renamed"},
        {"op": "delete_material", "material_id": str(uuid.uuid4())},
        {"op": "edit_directory", "directory_id": "$dir", "description": "Edited"},
        {"op": "delete_directory", "directory_id": str(uuid.uuid4())},
        {
            "op": "move_item",
            "target_type": "material",
            "target_id": "$mat",
            "new_parent_id": None,
        },
    ]


async def test_catalog_contains_all_operations_and_no_review_transitions(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    async with _mcp_client() as client:
        token, session = await _initialize(client, user)
        tools_response = await _rpc(
            client, "tools/list", token=token, session=session, params={}, request_id=2
        )
        templates_response = await _rpc(
            client,
            "resources/templates/list",
            token=token,
            session=session,
            params={},
            request_id=3,
        )

    tools = tools_response.json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert names == {
        "search",
        "browse",
        "get_material",
        "get_material_text",
        "create_pull_request",
        "list_pull_requests",
        "get_pull_request",
        "get_pull_request_diff",
        "get_pull_request_preview",
        "cancel_pull_request",
        "init_multipart_upload",
        "resume_multipart_upload",
        "complete_multipart_upload",
        "abort_multipart_upload",
        "get_upload_status",
        "stage_qcm",
        "import_moodle_xml",
        "export_moodle_xml",
        "get_qcm_limits",
        "get_material_download_url",
        "get_material_version_download_url",
        "get_directory_download_urls",
        "list_material_versions",
        "get_material_version",
        "get_material_version_text",
        "list_material_attachments",
    }
    assert not names & {"approve_pull_request", "reject_pull_request", "revert_pull_request"}
    create = next(tool for tool in tools if tool["name"] == "create_pull_request")
    schema_text = json.dumps(create["inputSchema"])
    assert all(operation in schema_text for operation in _OPERATION_NAMES)
    assert create["inputSchema"]["additionalProperties"] is False
    assert create["inputSchema"]["$defs"]["CreateMaterialOp"]["additionalProperties"] is False
    templates = templates_response.json()["result"]["resourceTemplates"]
    assert {template["uriTemplate"] for template in templates} == {
        "intellect://materials/{material_id}",
        "intellect://materials/{material_id}/text",
    }


async def test_staff_submission_supports_every_operation_without_auto_approval(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session, UserRole.BUREAU)
    user.auto_approve = True
    await db_session.commit()
    async with _mcp_client() as client:
        token, session = await _initialize(client, user)
        result = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
                "title": "MCP all operations proposal",
                "operations": _all_operations(),
                "is_anonymous": True,
            },
        )

    assert result["isError"] is False, result
    proposal = result["structuredContent"]
    assert proposal["status"] == "open"
    assert proposal["reviewed_by"] is None
    assert len(proposal["payload"]) == 7
    # Moderators may see anonymous authorship; member redaction is tested below.
    assert proposal["author_id"] == str(user.id)
    assert await db_session.scalar(select(func.count()).select_from(PullRequest)) == 1
    assert await db_session.scalar(select(func.count()).select_from(Directory)) == 0


async def test_member_anonymity_tracking_and_author_only_cancellation(
    db_session: AsyncSession,
) -> None:
    author = await _create_user(db_session)
    other = await _create_user(db_session)
    await db_session.commit()
    async with _mcp_client() as client:
        author_token, author_session = await _initialize(client, author)
        created = await _call_tool(
            client,
            author_token,
            author_session,
            "create_pull_request",
            {
                "title": "Anonymous member proposal",
                "operations": [{"op": "create_directory", "name": "Anonymous folder"}],
                "is_anonymous": True,
            },
        )
        proposal = created["structuredContent"]
        assert proposal["author_id"] is None
        assert proposal["author"] is None
        assert proposal["is_own"] is True
        pr_id = proposal["id"]

        listed = await _call_tool(
            client, author_token, author_session, "list_pull_requests", {}, request_id=3
        )
        assert listed["structuredContent"]["items"][0]["author_id"] is None
        fetched = await _call_tool(
            client,
            author_token,
            author_session,
            "get_pull_request",
            {"pr_id": pr_id},
            request_id=4,
        )
        assert fetched["structuredContent"]["author_id"] is None

        other_token, other_session = await _initialize(client, other)
        refused = await _call_tool(
            client,
            other_token,
            other_session,
            "cancel_pull_request",
            {"pr_id": pr_id},
        )
        assert refused["isError"] is True
        assert "Only the author" in refused["content"][0]["text"]

        cancelled = await _call_tool(
            client,
            author_token,
            author_session,
            "cancel_pull_request",
            {"pr_id": pr_id},
            request_id=5,
        )
        assert cancelled["structuredContent"] == {"status": "ok"}

    pr = await db_session.scalar(select(PullRequest).where(PullRequest.id == uuid.UUID(pr_id)))
    assert pr is not None
    assert pr.status == PRStatus.CANCELLED


async def test_guest_onboarding_and_pending_restrictions(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "guest_access_enabled", True)
    guest = await _create_user(db_session, UserRole.GUEST)
    unonboarded = await _create_user(db_session)
    unonboarded.onboarded = False
    pending = await _create_user(db_session, UserRole.PENDING)
    await db_session.commit()

    async with _mcp_client() as client:
        guest_token, guest_session = await _initialize(client, guest)
        guest_write = await _call_tool(
            client,
            guest_token,
            guest_session,
            "create_pull_request",
            {
                "title": "Guest must not write",
                "operations": [{"op": "create_directory", "name": "Forbidden"}],
            },
        )
        assert guest_write["isError"] is True
        assert "Guests have read-only access" in guest_write["content"][0]["text"]
        guest_read = await _call_tool(
            client, guest_token, guest_session, "list_pull_requests", {}, request_id=3
        )
        assert guest_read["isError"] is True
        assert "Guests cannot access" in guest_read["content"][0]["text"]

        new_token, new_session = await _initialize(client, unonboarded)
        onboarding = await _call_tool(
            client,
            new_token,
            new_session,
            "create_pull_request",
            {
                "title": "Onboarding must finish",
                "operations": [{"op": "create_directory", "name": "Forbidden"}],
            },
        )
        assert onboarding["isError"] is True
        assert "Onboarding required" in onboarding["content"][0]["text"]

        pending_response = await _rpc(
            client,
            "initialize",
            token=_token(pending),
            params={
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        )
        assert pending_response.status_code == 401


async def test_file_ownership_and_version_lock_are_not_bypassed(
    db_session: AsyncSession,
) -> None:
    author = await _create_user(db_session)
    other = await _create_user(db_session)
    directory = await _create_directory(db_session)
    material = await _create_material(db_session, directory.id, author_id=author.id)
    db_session.add(
        MaterialVersion(
            material=material,
            version_number=1,
            file_key="materials/test/document.txt",
            file_name="document.txt",
            file_mime_type="text/plain",
            file_size=1,
            version_lock=3,
        )
    )
    await db_session.commit()

    async with _mcp_client() as client:
        token, session = await _initialize(client, author)
        unlocked = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
                "title": "Missing version lock",
                "operations": [
                    {
                        "op": "edit_material",
                        "material_id": str(material.id),
                        "file_key": f"uploads/{author.id}/{uuid.uuid4()}/document.txt",
                        "file_name": "document.txt",
                        "file_mime_type": "text/plain",
                        "file_size": 1,
                    }
                ],
            },
        )
        assert unlocked["isError"] is True
        assert "version_lock is required" in unlocked["content"][0]["text"]

        foreign = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
                "title": "Foreign staged file",
                "operations": [
                    {
                        "op": "edit_material",
                        "material_id": str(material.id),
                        "file_key": f"uploads/{other.id}/{uuid.uuid4()}/document.txt",
                        "file_name": "document.txt",
                        "file_mime_type": "text/plain",
                        "file_size": 1,
                        "version_lock": 3,
                    }
                ],
            },
            request_id=3,
        )
        assert foreign["isError"] is True
        assert "does not belong to your account" in foreign["content"][0]["text"]


async def test_http_auth_host_origin_and_stateless_boundaries(
    db_session: AsyncSession,
) -> None:
    first = await _create_user(db_session)
    second = await _create_user(db_session)
    await db_session.commit()
    first_token = _token(first)
    second_token = _token(second)

    async with _mcp_client() as client:
        missing = await client.post(
            "/api/mcp/",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert missing.status_code == 401
        invalid = await _rpc(client, "initialize", token="not-a-jwt", params={})
        assert invalid.status_code == 401
        bad_host = await _rpc(
            client,
            "initialize",
            token=first_token,
            params={},
            headers={"Host": "attacker.example"},
        )
        assert bad_host.status_code == 421
        bad_origin = await _rpc(
            client,
            "initialize",
            token=first_token,
            params={},
            headers={"Origin": "https://attacker.example"},
        )
        assert bad_origin.status_code == 403

        initialized = await _rpc(
            client,
            "initialize",
            token=first_token,
            params={
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        )
        assert initialized.status_code == 200
        assert "mcp-session-id" not in initialized.headers
        for request_id, token in enumerate((first_token, second_token), start=2):
            independent = await _rpc(
                client,
                "tools/list",
                token=token,
                params={},
                request_id=request_id,
            )
            assert independent.status_code == 200, independent.text


async def test_read_tools_and_resources_preserve_visibility_and_text(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "guest_access_enabled", True)
    member = await _create_user(db_session)
    guest = await _create_user(db_session, UserRole.GUEST)
    directory = await _create_directory(db_session, "ReadDir")
    material = await _create_material(db_session, directory.id, "ReadMat", member.id)
    db_session.add(
        MaterialVersion(
            material=material,
            version_number=1,
            file_key="materials/test/readme.txt",
            file_name="readme.txt",
            file_mime_type="text/plain",
            file_size=14,
            version_lock=2,
        )
    )
    await db_session.commit()

    perform_search = AsyncMock(return_value={"items": [], "total": 0, "page": 1, "limit": 10})
    rate_limit = AsyncMock(return_value=None)
    with (
        patch("app.mcp.tools.perform_search", perform_search),
        patch("app.mcp.tools.rate_limit_search", rate_limit),
        patch(
            "app.services.material_text.stream_object",
            fake_stream_object(b"hello from MCP"),
        ),
    ):
        async with _mcp_client() as client:
            member_token, member_session = await _initialize(client, member)
            browsed = await _call_tool(
                client,
                member_token,
                member_session,
                "browse",
                {"path": "readdir/readmat"},
            )
            assert browsed["structuredContent"]["type"] == "material"
            assert browsed["structuredContent"]["material"]["current_version_info"]["file_key"]

            detail = await _call_tool(
                client,
                member_token,
                member_session,
                "get_material",
                {"material_id": str(material.id)},
                request_id=3,
            )
            assert detail["structuredContent"]["current_version_info"]["version_lock"] == 2
            text = await _call_tool(
                client,
                member_token,
                member_session,
                "get_material_text",
                {"material_id": str(material.id)},
                request_id=4,
            )
            assert text["structuredContent"] == {
                "content": "hello from MCP",
                "truncated": False,
            }
            found = await _call_tool(
                client,
                member_token,
                member_session,
                "search",
                {"query": "ReadMat"},
                request_id=5,
            )
            assert found["structuredContent"]["total"] == 0

            metadata_resource = await _rpc(
                client,
                "resources/read",
                token=member_token,
                session=member_session,
                params={"uri": f"intellect://materials/{material.id}"},
                request_id=6,
            )
            assert metadata_resource.status_code == 200
            assert "ReadMat" in metadata_resource.text
            text_resource = await _rpc(
                client,
                "resources/read",
                token=member_token,
                session=member_session,
                params={"uri": f"intellect://materials/{material.id}/text"},
                request_id=7,
            )
            assert text_resource.status_code == 200
            assert "hello from MCP" in text_resource.text

            guest_token, guest_session = await _initialize(client, guest)
            guest_detail = await _call_tool(
                client,
                guest_token,
                guest_session,
                "get_material",
                {"material_id": str(material.id)},
            )
            assert "file_key" not in guest_detail["structuredContent"]["current_version_info"]
            guest_browse = await _call_tool(
                client,
                guest_token,
                guest_session,
                "browse",
                {"path": "readdir/readmat"},
                request_id=3,
            )
            guest_version = guest_browse["structuredContent"]["material"]["current_version_info"]
            assert "file_key" not in guest_version
            guest_text = await _call_tool(
                client,
                guest_token,
                guest_session,
                "get_material_text",
                {"material_id": str(material.id)},
                request_id=4,
            )
            assert guest_text["structuredContent"]["content"] == "hello from MCP"
            invalid_path = await _call_tool(
                client,
                guest_token,
                guest_session,
                "browse",
                {"path": "../secret"},
                request_id=5,
            )
            assert invalid_path["isError"] is True
            assert "invalid segment" in invalid_path["content"][0]["text"]

    perform_search.assert_awaited_once()
    assert perform_search.await_args.kwargs["current_user_id"] == member.id
    rate_limit.assert_awaited_once()


async def test_unknown_arguments_are_rejected_but_metadata_stays_open(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    async with _mcp_client() as client:
        token, session = await _initialize(client, user)
        unknown_top_level = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
                "title": "Unknown top-level field",
                "operations": [{"op": "create_directory", "name": "No write"}],
                "author_id": str(uuid.uuid4()),
            },
        )
        unknown_operation = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
                "title": "Unknown operation field",
                "operations": [
                    {
                        "op": "create_directory",
                        "name": "No write either",
                        "content": "aWdub3JlZA==",
                    }
                ],
            },
            request_id=3,
        )
        unknown_read = await _call_tool(
            client,
            token,
            session,
            "get_material",
            {"material_id": str(uuid.uuid4()), "file_key": "cas/not-allowed"},
            request_id=4,
        )
        for result in (unknown_top_level, unknown_operation, unknown_read):
            assert result["isError"] is True, result
            assert "Invalid arguments" in result["content"][0]["text"]
            assert "resultType" not in result
        assert await db_session.scalar(select(func.count()).select_from(PullRequest)) == 0

        valid = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
                "title": "Metadata remains open",
                "operations": [
                    {
                        "op": "create_directory",
                        "name": "Metadata folder",
                        "metadata": {"custom": "value"},
                    }
                ],
            },
            request_id=5,
        )
        assert valid["isError"] is False, valid
        assert valid["structuredContent"]["payload"][0]["metadata"] == {"custom": "value"}


async def test_modern_protocol_supports_stateless_tool_calls(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    token = _token(user)
    version = "2026-07-28"
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "pytest-modern", "version": "1"},
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "MCP-Protocol-Version": version,
    }

    async with _mcp_client() as client:
        listed = await client.post(
            "/api/mcp/",
            headers={**headers, "MCP-Method": "tools/list"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {"_meta": meta},
            },
        )
        assert listed.status_code == 200, listed.text
        assert len(listed.json()["result"]["tools"]) == 26

        called = await client.post(
            "/api/mcp/",
            headers={
                **headers,
                "MCP-Method": "tools/call",
                "MCP-Name": "create_pull_request",
            },
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "create_pull_request",
                    "arguments": {
                        "title": "Modern stateless proposal",
                        "operations": [{"op": "create_directory", "name": "Modern folder"}],
                    },
                    "_meta": meta,
                },
            },
        )

    assert called.status_code == 200, called.text
    assert "mcp-session-id" not in called.headers
    result = called.json()["result"]
    assert result["isError"] is False, result
    assert result["structuredContent"]["status"] == "open"
    assert await db_session.scalar(select(func.count()).select_from(PullRequest)) == 1


async def test_mcp_rejects_forged_operation_topics(db_session: AsyncSession) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    async with _mcp_client() as client:
        token, session = await _initialize(client, user)
        result = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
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
    assert result["isError"] is True
    assert await db_session.scalar(select(func.count()).select_from(PullRequest)) == 0


async def test_mcp_metadata_is_sanitized_and_budgeted_after_sdk_conversion(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    nested = {"bad\u200bkey": "value\u200b", **{f"k{index}": index for index in range(200)}}
    async with _mcp_client() as client:
        token, session = await _initialize(client, user)
        oversized = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
                "title": "Oversized metadata",
                "operations": [
                    {
                        "op": "create_directory",
                        "name": "Metadata",
                        "metadata": {"outer": nested},
                    }
                ],
            },
        )
        assert oversized["isError"] is True
        assert await db_session.scalar(select(func.count()).select_from(PullRequest)) == 0

        cleaned = await _call_tool(
            client,
            token,
            session,
            "create_pull_request",
            {
                "title": "Cleaned metadata",
                "operations": [
                    {
                        "op": "create_directory",
                        "name": "Metadata",
                        "metadata": {"outer": {"bad\u200bkey": "value\u200b"}},
                    }
                ],
            },
            request_id=3,
        )
    assert cleaned["isError"] is False, cleaned
    assert cleaned["structuredContent"]["payload"][0]["metadata"] == {"outer": {"badkey": "value"}}


async def test_modern_invalid_arguments_include_result_type(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    version = "2026-07-28"
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "pytest-modern", "version": "1"},
    }
    async with _mcp_client() as client:
        response = await client.post(
            "/api/mcp/",
            headers={
                "Authorization": f"Bearer {_token(user)}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "MCP-Protocol-Version": version,
                "MCP-Method": "tools/call",
                "MCP-Name": "get_material",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "get_material",
                    "arguments": {"material_id": str(uuid.uuid4()), "unknown": True},
                    "_meta": meta,
                },
            },
        )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["resultType"] == "complete"
    ModernCallToolResult.model_validate(result)


async def test_modern_subscriptions_listen_is_not_registered(
    db_session: AsyncSession,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    server = create_mcp_server()
    assert "subscriptions/listen" not in server._lowlevel_server._request_handlers
    version = "2026-07-28"
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "pytest-modern", "version": "1"},
    }
    async with _mcp_client() as client:
        response = await client.post(
            "/api/mcp/",
            headers={
                "Authorization": f"Bearer {_token(user)}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": version,
                "MCP-Method": "subscriptions/listen",
            },
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "subscriptions/listen",
                "params": {
                    "notifications": {"toolsListChanged": True},
                    "_meta": meta,
                },
            },
        )
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == -32601


async def test_mcp_transport_rate_limit_is_enforced(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "test")
    redis = _RateLimitRedis()
    monkeypatch.setattr(redis_core, "redis_client", redis)
    user = await _create_user(db_session)
    await db_session.commit()
    version = "2026-07-28"
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "pytest-modern", "version": "1"},
    }
    headers = {
        "Authorization": f"Bearer {_token(user)}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "MCP-Protocol-Version": version,
        "MCP-Method": "tools/list",
    }
    async with _mcp_client() as client:
        responses = [
            await client.post(
                "/api/mcp/",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/list",
                    "params": {"_meta": meta},
                },
            )
            for request_id in range(1, 122)
        ]
    assert [response.status_code for response in responses[:120]] == [200] * 120
    assert responses[120].status_code == 429
    assert responses[120].headers["retry-after"] == "60"
    user_counts = [
        count for key, count in redis.counts.items() if key.startswith("ratelimit:mcp:user:")
    ]
    assert user_counts == [121]


async def test_full_stack_oversized_body_consumes_budget_before_413(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _RateLimitRedis()
    monkeypatch.setattr(redis_core, "redis_client", redis)
    user = await _create_user(db_session)
    await db_session.commit()

    response = await client.post(
        "/api/mcp/",
        headers={
            "Authorization": f"Bearer {_token(user)}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Content-Length": str(MCP_MAX_REQUEST_BODY_BYTES + 1),
        },
        content=b"",
    )

    assert response.status_code == 413, response.text
    user_counts = [
        count for key, count in redis.counts.items() if key.startswith("ratelimit:mcp:user:")
    ]
    assert user_counts == [1]


async def test_mcp_transport_rate_limit_fails_closed_when_redis_fails(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenRedis(_RateLimitRedis):
        async def execute(self) -> list[object]:
            raise RedisConnectionError("Redis unavailable")

    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(redis_core, "redis_client", BrokenRedis())
    user = await _create_user(db_session)
    await db_session.commit()
    async with _mcp_client() as mcp:
        response = await _rpc(mcp, "tools/list", token=_token(user), params={})

    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "5"


async def test_operation_id_json_schema_rejects_every_id_field() -> None:
    server = create_mcp_server()
    strict = StrictToolArgumentsMiddleware()
    strict.bind(server)
    validator = await strict._validator("create_pull_request")
    assert validator is not None
    invalid_operations = [
        {
            "op": "create_material",
            "title": "Material",
            "type": "document",
            "directory_id": "not-a-uuid",
        },
        {"op": "create_directory", "name": "Folder", "parent_id": "pr_updates:forged"},
        {"op": "create_directory", "temp_id": "$bad dot", "name": "Folder"},
        {"op": "edit_material", "material_id": "bad"},
        {"op": "delete_material", "material_id": "bad"},
        {"op": "edit_directory", "directory_id": "bad"},
        {"op": "delete_directory", "directory_id": "bad"},
        {
            "op": "move_item",
            "target_type": "material",
            "target_id": "bad",
            "new_parent_id": None,
        },
        {
            "op": "move_item",
            "target_type": "material",
            "target_id": str(uuid.uuid4()),
            "new_parent_id": "bad",
        },
    ]

    for operation in invalid_operations:
        errors = list(
            validator.iter_errors(
                {"title": "Invalid identifiers", "operations": [operation]}
            )
        )
        assert errors, operation
