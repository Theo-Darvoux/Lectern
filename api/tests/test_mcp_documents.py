"""Functional tests for the document, upload and download MCP tools."""

import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.media.mimetypes import QCM_MIME_TYPE
from app.models.cas_staging_claim import CasStagingClaim
from app.models.download_audit import DownloadAudit
from app.models.upload import Upload
from app.models.user import UserRole
from app.services.upload.keys import UPLOAD_INTENT_PREFIX
from tests.test_materials import (
    _create_directory,
    _create_material,
    _create_user,
    _create_version,
)
from tests.test_mcp import _call_tool, _initialize, _mcp_client
from tests.test_qcm import _minimal_qcm, _moodle_xml

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("client")]


async def test_version_and_attachment_tools(db_session: AsyncSession, monkeypatch) -> None:
    member = await _create_user(db_session)
    guest = await _create_user(db_session, UserRole.GUEST)
    monkeypatch.setattr("app.config.settings.guest_access_enabled", True)
    directory = await _create_directory(db_session, member)
    parent = await _create_material(
        db_session, directory, member, title="Parent", slug="parent"
    )
    await _create_version(db_session, parent, 1, file_key="materials/parent/v1.pdf")
    await _create_version(
        db_session, parent, 2, file_key="materials/parent/v2.pdf", file_size=4096
    )
    parent.current_version = 2
    attachment = await _create_material(
        db_session,
        directory,
        member,
        title="Attachment",
        slug="attachment",
        parent_material_id=parent.id,
    )
    await _create_version(
        db_session, attachment, 1, file_key="materials/attachment/a.pdf", file_size=512
    )
    attachment.current_version = 1
    await db_session.commit()

    with patch(
        "app.mcp.document_tools.read_text_content",
        new_callable=AsyncMock,
        return_value=("old text", False),
    ) as read_text:
        async with _mcp_client() as client:
            token, session = await _initialize(client, member)
            first_page = await _call_tool(
                client,
                token,
                session,
                "list_material_versions",
                {"material_id": str(parent.id), "limit": 1},
            )
            assert first_page["isError"] is False, first_page
            page = first_page["structuredContent"]
            assert page["total"] == 2
            assert page["items"][0]["version_number"] == 2
            assert page["items"][0]["is_current"] is True

            second_page = await _call_tool(
                client,
                token,
                session,
                "list_material_versions",
                {"material_id": str(parent.id), "page": 2, "limit": 1},
                request_id=3,
            )
            assert second_page["structuredContent"]["items"][0]["is_current"] is False

            version = await _call_tool(
                client,
                token,
                session,
                "get_material_version",
                {"material_id": str(parent.id), "version_number": 1},
                request_id=4,
            )
            assert version["structuredContent"]["file_size"] == 2048

            version_text = await _call_tool(
                client,
                token,
                session,
                "get_material_version_text",
                {"material_id": str(parent.id), "version_number": 1},
                request_id=5,
            )
            assert version_text["structuredContent"] == {
                "version_number": 1,
                "content": "old text",
                "truncated": False,
            }

            attachments = await _call_tool(
                client,
                token,
                session,
                "list_material_attachments",
                {"material_id": str(parent.id)},
                request_id=6,
            )
            assert attachments["structuredContent"]["total"] == 1
            assert attachments["structuredContent"]["items"][0]["id"] == str(attachment.id)

            guest_token, guest_session = await _initialize(client, guest)
            guest_versions = await _call_tool(
                client,
                guest_token,
                guest_session,
                "list_material_versions",
                {"material_id": str(parent.id)},
                request_id=7,
            )
            assert "file_key" not in guest_versions["structuredContent"]["items"][0]
            assert "version_lock" not in guest_versions["structuredContent"]["items"][0]

    read_text.assert_awaited_once()


async def test_download_urls_keep_budget_and_audit(db_session: AsyncSession) -> None:
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)
    material = await _create_material(db_session, directory, user)
    await _create_version(db_session, material, 1)
    material.current_version = 1
    await db_session.commit()

    with (
        patch(
            "app.routers.materials._presigned_url",
            new_callable=AsyncMock,
            return_value="https://storage.example/signed-file",
        ),
        patch(
            "app.mcp.document_tools.rate_limit_downloads", new_callable=AsyncMock
        ) as budget,
    ):
        async with _mcp_client() as client:
            token, session = await _initialize(client, user)
            current = await _call_tool(
                client,
                token,
                session,
                "get_material_download_url",
                {"material_id": str(material.id)},
            )
            versioned = await _call_tool(
                client,
                token,
                session,
                "get_material_version_download_url",
                {"material_id": str(material.id), "version_number": 1},
                request_id=3,
            )

    assert current["structuredContent"] == {
        "url": "https://storage.example/signed-file",
        "filename": "file.pdf",
    }
    assert versioned["structuredContent"]["url"] == "https://storage.example/signed-file"
    assert budget.await_count == 2
    assert await db_session.scalar(select(func.count()).select_from(DownloadAudit)) == 2
    await db_session.refresh(material)
    # The current-file route increments the counter; the version-pinned route
    # preserves the existing HTTP contract and only writes its audit row.
    assert material.download_count == 1


async def test_directory_download_urls(db_session: AsyncSession, mock_redis) -> None:
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)
    material = await _create_material(db_session, directory, user)
    await _create_version(db_session, material, 1)
    material.current_version = 1
    await db_session.commit()

    with (
        patch("app.mcp.document_tools.redis_core.redis_client", mock_redis),
        patch("app.mcp.document_tools.rate_limit_downloads", new_callable=AsyncMock) as budget,
        patch(
            "app.mcp.document_tools.generate_presigned_get_cached",
            new_callable=AsyncMock,
            return_value="https://storage.example/directory-file",
        ) as sign,
    ):
        async with _mcp_client() as client:
            token, session = await _initialize(client, user)
            result = await _call_tool(
                client,
                token,
                session,
                "get_directory_download_urls",
                {"directory_id": str(directory.id)},
            )

    assert result["isError"] is False, result
    assert result["structuredContent"] == {
        "directory": "Test Dir",
        "files": [
            {
                "path": "file.pdf",
                "filename": "file.pdf",
                "url": "https://storage.example/directory-file",
            }
        ],
        "total": 1,
    }
    assert budget.await_count == 1
    sign.assert_awaited_once()


async def test_qcm_stage_import_and_export(db_session: AsyncSession, mock_redis) -> None:
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)
    material = await _create_material(
        db_session, directory, user, title="Quiz", slug="quiz"
    )
    material.type = "qcm"
    version = await _create_version(
        db_session, material, 1, file_key="materials/quiz/qcm.json"
    )
    version.file_name = "quiz.qcm"
    version.file_mime_type = QCM_MIME_TYPE
    material.current_version = 1
    await db_session.commit()

    xml = _moodle_xml([{"name": "Imported", "text": "2+2?"}]).decode()
    with (
        patch("app.mcp.document_tools.rate_limit_uploads", new_callable=AsyncMock),
        patch("app.mcp.document_tools.rate_limit_downloads", new_callable=AsyncMock),
        patch("app.routers.qcm.redis_client", mock_redis),
        patch("app.routers.qcm.storage_upload_file", new_callable=AsyncMock),
        patch("app.routers.qcm.reserve_storage_limit", new_callable=AsyncMock),
        patch("app.routers.qcm.release_storage_reservation", new_callable=AsyncMock),
        patch("app.routers.qcm.acquire_storage_lifecycle_xact_lock", new_callable=AsyncMock),
        patch(
            "app.mcp.document_tools.read_object_bytes",
            new_callable=AsyncMock,
            return_value=json.dumps(_minimal_qcm()).encode(),
        ),
    ):
        async with _mcp_client() as client:
            token, session = await _initialize(client, user)
            limits = await _call_tool(client, token, session, "get_qcm_limits", {})
            assert limits["structuredContent"]["max_questions_per_qcm"] == 100

            staged = await _call_tool(
                client,
                token,
                session,
                "stage_qcm",
                {"data": _minimal_qcm()},
                request_id=3,
            )
            assert staged["isError"] is False, staged
            assert staged["structuredContent"]["file_key"].startswith("cas/")
            assert len(staged["structuredContent"]["sha256"]) == 64

            imported = await _call_tool(
                client,
                token,
                session,
                "import_moodle_xml",
                {"xml": xml},
                request_id=4,
            )
            assert imported["isError"] is False, imported
            assert imported["structuredContent"]["file_key"].startswith("cas/")
            assert imported["structuredContent"]["skipped_questions"] == 0

            exported = await _call_tool(
                client,
                token,
                session,
                "export_moodle_xml",
                {"material_id": str(material.id)},
                request_id=5,
            )
            assert exported["isError"] is False, exported
            assert exported["structuredContent"]["filename"] == "Quiz.xml"
            assert "<quiz>" in exported["structuredContent"]["content"]

    assert await db_session.scalar(select(func.count()).select_from(CasStagingClaim)) == 2


async def test_small_multipart_control_plane_and_ownership(
    db_session: AsyncSession, mock_redis
) -> None:
    user = await _create_user(db_session)
    other = await _create_user(db_session)
    await db_session.commit()

    async def sign_part(*_args, **kwargs):
        return f"https://upload.example/part-{kwargs.get('part_number', 1)}"

    with (
        patch("app.mcp.document_tools.redis_core.redis_client", mock_redis),
        patch("app.mcp.document_tools.rate_limit_uploads", new_callable=AsyncMock),
        patch("app.routers.upload.presigned.check_pending_cap", new_callable=AsyncMock),
        patch("app.routers.upload.presigned.reserve_storage_limit", new_callable=AsyncMock),
        patch("app.routers.upload.presigned.release_storage_reservation", new_callable=AsyncMock),
        patch(
            "app.routers.upload.presigned.create_multipart_upload",
            new_callable=AsyncMock,
            return_value="s3-upload-1",
        ),
        patch(
            "app.routers.upload.presigned.generate_presigned_upload_part",
            new_callable=AsyncMock,
            side_effect=sign_part,
        ),
        patch(
            "app.routers.upload.presigned.list_uploaded_parts",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.routers.upload.presigned.complete_multipart_verified",
            new_callable=AsyncMock,
        ) as complete_storage,
        patch(
            "app.core.storage.facade.read_object_bytes",
            new_callable=AsyncMock,
            return_value=b"hello",
        ),
        patch(
            "app.routers.upload.presigned.get_object_info",
            new_callable=AsyncMock,
            return_value={"size": 1024},
        ),
        patch(
            "app.routers.upload.presigned.enqueue_processing",
            new_callable=AsyncMock,
        ) as enqueue,
    ):
        async with _mcp_client() as client:
            token, session = await _initialize(client, user)
            initialized = await _call_tool(
                client,
                token,
                session,
                "init_multipart_upload",
                {"filename": "small.txt", "size": 1024, "mime_type": "text/plain"},
            )
            assert initialized["isError"] is False, initialized
            upload = initialized["structuredContent"]
            assert upload["s3_multipart_id"] == "s3-upload-1"
            assert len(upload["parts"]) == 1
            assert upload["parts"][0]["size"] == 1024
            assert upload["parts"][0]["url"].startswith("https://upload.example/")

            status = await _call_tool(
                client,
                token,
                session,
                "get_upload_status",
                {"file_key": upload["quarantine_key"]},
                request_id=3,
            )
            assert status["structuredContent"]["status"] == "pending"

            intent_call = next(
                call
                for call in mock_redis.set.await_args_list
                if str(call.args[0]).startswith(UPLOAD_INTENT_PREFIX)
            )
            intent_key = intent_call.args[0]
            intent_raw = intent_call.args[1]
            mock_redis.get.side_effect = lambda key: (
                intent_raw if key == intent_key else None
            )
            resumed = await _call_tool(
                client,
                token,
                session,
                "resume_multipart_upload",
                {"upload_id": upload["upload_id"]},
                request_id=4,
            )
            assert resumed["isError"] is False, resumed
            assert resumed["structuredContent"]["parts"][0]["url"]

            completed = await _call_tool(
                client,
                token,
                session,
                "complete_multipart_upload",
                {
                    "upload_id": upload["upload_id"],
                    "parts": [{"PartNumber": 1, "ETag": '"etag-1"'}],
                },
                request_id=5,
            )
            assert completed["isError"] is False, completed
            assert completed["structuredContent"]["status"] == "processing"
            assert completed["structuredContent"]["size"] == 1024
            complete_storage.assert_awaited_once()
            enqueue.assert_awaited_once()

            other_token, other_session = await _initialize(client, other)
            forbidden = await _call_tool(
                client,
                other_token,
                other_session,
                "get_upload_status",
                {"file_key": upload["quarantine_key"]},
                request_id=6,
            )
            assert forbidden["isError"] is True
            assert "does not belong" in forbidden["content"][0]["text"]

    row = await db_session.scalar(select(Upload).where(Upload.upload_id == upload["upload_id"]))
    assert row is not None
    assert row.size_bytes == 1024


async def test_abort_multipart_upload_checks_ownership(
    db_session: AsyncSession, mock_redis
) -> None:
    owner = await _create_user(db_session)
    other = await _create_user(db_session)
    upload_id = str(uuid.uuid4())
    quarantine_key = f"quarantine/{owner.id}/{upload_id}/file.txt"
    db_session.add(
        Upload(
            upload_id=upload_id,
            user_id=owner.id,
            quarantine_key=quarantine_key,
            filename="file.txt",
            mime_type="text/plain",
            size_bytes=12,
            status="pending",
        )
    )
    await db_session.commit()
    intent_raw = json.dumps(
        {
            "user_id": str(owner.id),
            "upload_id": upload_id,
            "quarantine_key": quarantine_key,
            "s3_multipart_id": "s3-upload-abort",
            "filename": "file.txt",
            "mime_type": "text/plain",
            "size": 12,
            "part_size": 8 * 1024 * 1024,
            "num_parts": 1,
        }
    )
    intent_key = f"{UPLOAD_INTENT_PREFIX}{upload_id}"
    mock_redis.get.side_effect = lambda key: intent_raw if key == intent_key else None

    with (
        patch("app.mcp.document_tools.redis_core.redis_client", mock_redis),
        patch(
            "app.routers.upload.presigned.cancel_upload_lifecycle",
            new_callable=AsyncMock,
        ) as cancel,
        patch("app.routers.upload.presigned.abort_multipart_upload", new_callable=AsyncMock),
    ):
        async with _mcp_client() as client:
            token, session = await _initialize(client, owner)
            aborted = await _call_tool(
                client,
                token,
                session,
                "abort_multipart_upload",
                {"upload_id": upload_id},
            )
            assert aborted["isError"] is False, aborted
            assert aborted["structuredContent"] == {"status": "ok"}

            other_token, other_session = await _initialize(client, other)
            forbidden = await _call_tool(
                client,
                other_token,
                other_session,
                "abort_multipart_upload",
                {"upload_id": upload_id},
                request_id=3,
            )
            assert forbidden["isError"] is True
            assert "do not own" in forbidden["content"][0]["text"]

    cancel.assert_awaited_once()


async def test_foreign_clean_upload_cannot_be_staged_or_imported(
    db_session: AsyncSession,
) -> None:
    owner = await _create_user(db_session)
    attacker = await _create_user(db_session)
    key = f"cas/{uuid.uuid4().hex}"
    db_session.add(
        Upload(
            upload_id=str(uuid.uuid4()),
            user_id=owner.id,
            quarantine_key=f"quarantine/{owner.id}/foreign.xml",
            final_key=key,
            filename="quiz.xml",
            mime_type="application/xml",
            size_bytes=100,
            status="clean",
        )
    )
    await db_session.commit()

    with (
        patch("app.mcp.document_tools.read_object_bytes", new_callable=AsyncMock) as read,
        patch("app.mcp.document_tools.rate_limit_uploads", new_callable=AsyncMock),
    ):
        async with _mcp_client() as client:
            token, session = await _initialize(client, attacker)
            result = await _call_tool(
                client,
                token,
                session,
                "import_moodle_xml",
                {"file_key": key},
            )
            assert result["isError"] is True
            assert "does not belong" in result["content"][0]["text"]
    read.assert_not_awaited()
