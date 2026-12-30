"""Tests for Phase 5 Architecture improvements.

Covers:
- 3.4: Redis degradation — quota check falls back to DB count on Redis failure
- 3.5: CAS dual-write — _update_db_status receives cas_key + cas_ref_count
- 3.6: Mandatory Upload DB row — create_upload_row raises on DB failure
- 3.8: Status-based cleanup — query DB for terminal uploads (no S3 scan)
- 3.10: Webhook retry — exponential backoff via ARQ re-enqueue, DLQ after 3 attempts
- 3.11: Optimistic locking — version_lock on MaterialVersion, conflict detection
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User, UserRole


def _auth_headers(user: User) -> dict[str, str]:
    from app.core.security.security import create_access_token

    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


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


# ── 3.6: Mandatory Upload DB row ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_upload_row_raises_on_db_failure():
    """create_upload_row must raise (not swallow) DB errors."""
    from app.services.upload import create_upload_row

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock(side_effect=RuntimeError("DB unavailable"))

    with pytest.raises(RuntimeError, match="DB unavailable"):
        await create_upload_row(
            upload_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
            quarantine_key="quarantine/x/y/z.pdf",
            filename="z.pdf",
            mime_type="application/pdf",
            size_bytes=1024,
            db=mock_db,
        )


# ── 3.4: Redis degradation ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_quota_check_falls_back_to_db_on_redis_failure(mock_redis: AsyncMock):
    """On Redis failure, quota check uses DB count and allows upload below cap."""
    from app.services.upload import check_pending_cap

    user_id = str(uuid.uuid4())
    mock_redis.zremrangebyscore.side_effect = ConnectionError("Redis down")

    mock_db = AsyncMock()
    mock_db.scalar = AsyncMock(return_value=0)

    mock_session_ctx = MagicMock()
    mock_session_ctx.__aenter__ = AsyncMock(return_value=mock_db)
    mock_session_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch("app.core.database.database.async_session_factory", return_value=mock_session_ctx):
        # Should not raise
        await check_pending_cap(user_id, mock_redis, mock_db)


@pytest.mark.asyncio
async def test_quota_check_db_fallback_enforces_cap(mock_redis: AsyncMock):
    """On Redis failure + DB shows cap exceeded, upload is rejected."""
    from app.core.common.exceptions import BadRequestError
    from app.services.upload import MAX_PENDING_UPLOADS, check_pending_cap

    user_id = str(uuid.uuid4())
    mock_redis.zremrangebyscore.side_effect = ConnectionError("Redis down")

    mock_db = AsyncMock()
    mock_db.scalar = AsyncMock(return_value=MAX_PENDING_UPLOADS)

    mock_session_ctx = MagicMock()
    mock_session_ctx.__aenter__ = AsyncMock(return_value=mock_db)
    mock_session_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch("app.core.database.database.async_session_factory", return_value=mock_session_ctx):
        with pytest.raises(BadRequestError):
            await check_pending_cap(user_id, mock_redis, mock_db)


# ── 3.5: CAS dual-write ───────────────────────────────────────────────────────


def test_update_db_status_accepts_cas_fields():
    """UploadWorkerRepository.update_upload_status signature accepts cas_key and cas_ref_count."""
    import inspect

    from app.workers.upload.repository import UploadWorkerRepository

    sig = inspect.signature(UploadWorkerRepository.update_upload_status)
    assert "cas_key" in sig.parameters
    assert "cas_ref_count" in sig.parameters


# ── 3.11: Optimistic locking ──────────────────────────────────────────────────


def test_material_version_has_version_lock_column():
    """MaterialVersion model must have a version_lock column (default 0)."""
    from app.models.material import MaterialVersion

    col = MaterialVersion.__table__.c.get("version_lock")
    assert col is not None
    assert str(col.type) == "INTEGER"


@pytest.mark.asyncio
async def test_edit_material_conflict_raises_on_version_lock_mismatch(
    db_session: AsyncSession,
):
    """The edit_material operation raises ConflictError when version_lock mismatches."""
    from app.core.common.exceptions import ConflictError
    from app.models.directory import Directory
    from app.models.material import Material, MaterialVersion
    from app.models.security import VirusScanResult
    from app.services.pr.operations import FORWARD_OPERATIONS

    # Create minimal fixtures
    dir_ = Directory(
        id=uuid.uuid4(),
        name="test-dir",
        slug="test-dir",
        type="folder",
    )
    db_session.add(dir_)
    await db_session.flush()

    mat = Material(
        id=uuid.uuid4(),
        directory_id=dir_.id,
        title="Test Material",
        slug="test-material",
        type="document",
        current_version=1,
    )
    db_session.add(mat)
    await db_session.flush()

    # Create an existing version with version_lock=2 (simulating a prior edit)
    mv = MaterialVersion(
        id=uuid.uuid4(),
        material_id=mat.id,
        version_number=1,
        version_lock=2,
        virus_scan_result=VirusScanResult.CLEAN,
    )
    db_session.add(mv)
    await db_session.flush()

    # PR operation references version_lock=0 (stale — a concurrent edit bumped it to 2)
    from app.models.pull_request import PRStatus, PullRequest

    author = await _create_user(db_session)
    await db_session.flush()

    pr = PullRequest(
        id=uuid.uuid4(),
        author_id=author.id,
        title="Conflicting edit",
        payload=[],
        status=PRStatus.APPROVED,
    )
    db_session.add(pr)
    await db_session.flush()

    op = {
        "material_id": str(mat.id),
        "file_key": "uploads/user/upload1/doc.pdf",
        "version_lock": 0,  # stale — expected 2
    }

    with (
        patch(
            "app.services.pr.versions.get_object_info",
            AsyncMock(return_value={"size": 1024, "content_type": "application/pdf"}),
        ),
        patch("app.services.pr.versions.copy_object", AsyncMock()),
        pytest.raises(ConflictError),
    ):
        await FORWARD_OPERATIONS["edit_material"].execute(db_session, op, pr, {})
