"""Tests for presigned multipart upload hardening and error responses."""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError
from app.models.user import User, UserRole
from app.routers.upload.presigned import _validated_multipart_manifest
from app.schemas.material import PresignedMultipartCompleteRequest


def _auth_headers(user: User) -> dict[str, str]:
    from app.core.security.security import create_access_token

    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


async def _create_user(db: AsyncSession, role: UserRole = UserRole.STUDENT) -> User:
    import uuid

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


def test_multipart_completion_schema_rejects_empty_or_invalid_parts() -> None:
    upload_id = str(uuid.uuid4())
    invalid_manifests = [
        [],
        [{"PartNumber": 0, "ETag": "etag"}],
        [{"PartNumber": 1, "ETag": ""}],
    ]

    for parts in invalid_manifests:
        with pytest.raises(ValidationError):
            PresignedMultipartCompleteRequest(upload_id=upload_id, parts=parts)


def test_multipart_manifest_requires_unique_contiguous_expected_parts() -> None:
    upload_id = str(uuid.uuid4())
    intent = {"size": 16 * 1024 * 1024, "part_size": 8 * 1024 * 1024, "num_parts": 2}
    duplicate = PresignedMultipartCompleteRequest(
        upload_id=upload_id,
        parts=[
            {"PartNumber": 1, "ETag": "first"},
            {"PartNumber": 1, "ETag": "duplicate"},
        ],
    )

    with pytest.raises(BadRequestError, match="each expected part exactly once"):
        _validated_multipart_manifest(duplicate, intent)

    unordered = PresignedMultipartCompleteRequest(
        upload_id=upload_id,
        parts=[
            {"PartNumber": 2, "ETag": "second"},
            {"PartNumber": 1, "ETag": "first"},
        ],
    )
    assert _validated_multipart_manifest(unordered, intent) == [
        {"PartNumber": 1, "ETag": "first"},
        {"PartNumber": 2, "ETag": "second"},
    ]


# ── Durable presigned completion and capacity reservations ──────────────────


@pytest.mark.asyncio
async def test_multipart_init_rejects_when_atomic_storage_reservation_is_full(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_redis: AsyncMock,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()

    reject_reservation = AsyncMock(return_value=0)
    mock_redis.register_script = MagicMock(return_value=reject_reservation)

    with (
        patch("app.routers.upload.presigned.settings.enable_presigned_multipart", True),
        patch("app.core.storage.capacity.settings.max_storage_gb", 1),
        patch(
            "app.core.storage.capacity.get_storage_usage",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("app.routers.upload.presigned.check_pending_cap", new_callable=AsyncMock),
        patch(
            "app.routers.upload.presigned.create_multipart_upload", new_callable=AsyncMock
        ) as create_multipart,
    ):
        response = await client.post(
            "/api/upload/presigned-multipart/init",
            json={
                "filename": "document.pdf",
                "size": 8 * 1024 * 1024,
                "mime_type": "application/pdf",
            },
            headers=_auth_headers(user),
        )

    assert response.status_code == 400
    assert "Global storage limit reached" in response.json()["detail"]
    reject_reservation.assert_awaited_once()
    create_multipart.assert_not_awaited()


@pytest.mark.asyncio
async def test_multipart_complete_checkpoint_makes_downstream_failure_retryable(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    upload_id = str(uuid.uuid4())
    quarantine_key = f"quarantine/{user.id}/{upload_id}/document.pdf"
    intent_key = f"upload:intent:{upload_id}"
    await fake_redis_setup.set(
        intent_key,
        json.dumps(
            {
                "user_id": str(user.id),
                "upload_id": upload_id,
                "quarantine_key": quarantine_key,
                "s3_multipart_id": "multipart-1",
                "filename": "document.pdf",
                "mime_type": "application/pdf",
                "size": 8 * 1024 * 1024,
            }
        ),
    )
    request_body = {
        "upload_id": upload_id,
        "parts": [{"PartNumber": 1, "ETag": "etag-1"}],
    }

    read_header = AsyncMock(side_effect=[OSError("range read failed"), b"%PDF-1.7"])
    with (
        patch(
            "app.routers.upload.presigned.complete_multipart_verified",
            new_callable=AsyncMock,
        ) as complete_multipart,
        patch("app.core.storage.facade.read_object_bytes", read_header),
        patch(
            "app.routers.upload.presigned.get_object_info",
            new_callable=AsyncMock,
            return_value={"size": 8 * 1024 * 1024},
        ),
        patch("app.routers.upload.presigned.reserve_storage_limit", new_callable=AsyncMock),
        patch("app.routers.upload.presigned.enqueue_processing", new_callable=AsyncMock),
    ):
        with pytest.raises(OSError, match="range read failed"):
            await client.post(
                "/api/upload/presigned-multipart/complete",
                json=request_body,
                headers=_auth_headers(user),
            )

        checkpoint = json.loads(await fake_redis_setup.get(intent_key))
        assert checkpoint["multipart_completed"] is True

        response = await client.post(
            "/api/upload/presigned-multipart/complete",
            json=request_body,
            headers=_auth_headers(user),
        )

    assert response.status_code == 202
    complete_multipart.assert_awaited_once()
    tombstone = json.loads(await fake_redis_setup.get(intent_key))
    assert tombstone["enqueued"] is True
    assert tombstone["actual_size"] == 8 * 1024 * 1024


@pytest.mark.asyncio
async def test_multipart_complete_rejects_object_size_different_from_intent(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
) -> None:
    user = await _create_user(db_session)
    await db_session.commit()
    upload_id = str(uuid.uuid4())
    declared_size = 8 * 1024 * 1024
    quarantine_key = f"quarantine/{user.id}/{upload_id}/document.pdf"
    await fake_redis_setup.set(
        f"upload:intent:{upload_id}",
        json.dumps(
            {
                "user_id": str(user.id),
                "upload_id": upload_id,
                "quarantine_key": quarantine_key,
                "s3_multipart_id": "multipart-1",
                "filename": "document.pdf",
                "mime_type": "application/pdf",
                "size": declared_size,
                "part_size": declared_size,
                "num_parts": 1,
            }
        ),
    )

    with (
        patch("app.routers.upload.presigned.complete_multipart_verified", new_callable=AsyncMock),
        patch(
            "app.routers.upload.presigned.abort_multipart_upload",
            new_callable=AsyncMock,
        ),
        patch(
            "app.routers.upload.presigned.delete_object",
            new_callable=AsyncMock,
        ) as delete_object,
        patch(
            "app.core.storage.facade.read_object_bytes",
            new_callable=AsyncMock,
            return_value=b"%PDF-1.7",
        ),
        patch(
            "app.routers.upload.presigned.get_object_info",
            new_callable=AsyncMock,
            return_value={"size": declared_size - 1},
        ),
        patch("app.routers.upload.presigned.enqueue_processing", new_callable=AsyncMock) as enqueue,
    ):
        response = await client.post(
            "/api/upload/presigned-multipart/complete",
            json={"upload_id": upload_id, "parts": [{"PartNumber": 1, "ETag": "etag-1"}]},
            headers=_auth_headers(user),
        )

    assert response.status_code == 400
    delete_object.assert_awaited_once_with(quarantine_key)
    assert response.json()["error_code"] == "ERR_INTENT_MISMATCH"
    enqueue.assert_not_awaited()


# ── 3C: error handler always includes error_code ─────────────────────────────


@pytest.mark.asyncio
async def test_error_response_always_has_error_code(client: AsyncClient, db_session: AsyncSession):
    """AppError responses must always include error_code (even if None)."""
    response = await client.get("/api/upload/does-not-exist-endpoint-xyz")
    # 404 from FastAPI itself won't trigger our handler, so hit a known AppError path
    # Upload config always returns 200, so let's use a bad auth path
    response = await client.get("/api/upload/status/quarantine/x/y/z")
    assert response.status_code == 401
    data = response.json()
    assert "error_code" in data
    assert "error_message" in data


@pytest.mark.asyncio
async def test_error_response_includes_code_when_set(client: AsyncClient, db_session: AsyncSession):
    """When an error has a code, error_code is non-null."""
    from app.core.common.upload_errors import UploadErrorCode
    from app.models.user import UserRole

    user = await _create_user(db_session, role=UserRole.STUDENT)
    await db_session.commit()

    with patch("app.routers.upload.presigned.settings.enable_presigned_multipart", True):
        response = await client.post(
            "/api/upload/presigned-multipart/init",
            json={
                "filename": "malware.exe",
                "size": 8 * 1024 * 1024,
                "mime_type": "application/octet-stream",
            },
            headers=_auth_headers(user),
        )

    assert response.status_code == 400
    data = response.json()
    assert data["error_code"] == UploadErrorCode.TYPE_NOT_ALLOWED
    assert data["error_message"] == "File extension '.exe' is not supported."
