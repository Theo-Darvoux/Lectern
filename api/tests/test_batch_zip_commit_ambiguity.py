"""Regression: a batch-zip entry whose COMMIT applied but whose acknowledgement was
lost must not be compensated destructively, and an identical retry must reconcile
from the committed row instead of re-uploading into a deleted object."""

import io
import uuid
import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.upload import Upload
from app.models.user import User, UserRole


async def _create_user(db: AsyncSession) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex}@example.com",
        display_name="Batch commit tester",
        role=UserRole.STUDENT,
        onboarded=True,
        gdpr_consent=True,
    )
    db.add(user)
    await db.commit()
    return user


def _auth_headers(user: User) -> dict[str, str]:
    from app.core.security.security import create_access_token

    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_batch_zip_lost_commit_ack_preserves_object_and_retry_reconciles(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_redis: AsyncMock,
    inprocess_zip_extraction: None,
) -> None:
    user = await _create_user(db_session)
    batch_id = str(uuid.uuid4())
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("one.pdf", b"%PDF-1.4\none")
    payload = archive.getvalue()

    ack_lost = False

    def entry_session() -> AsyncSession:
        """Entry session whose first COMMIT applies, then loses its acknowledgement."""
        session = AsyncSession(bind=db_session.bind, expire_on_commit=False)
        real_commit = session.commit

        async def commit_then_lose_acknowledgement() -> None:
            nonlocal ack_lost
            await real_commit()
            if not ack_lost:
                ack_lost = True
                raise ConnectionError("commit acknowledgement lost")

        session.commit = commit_then_lose_acknowledgement  # type: ignore[method-assign]
        return session

    with (
        patch("app.routers.upload.batch_zip.async_session_factory", side_effect=entry_session),
        patch("app.routers.upload.batch_zip.reserve_storage_limit", new_callable=AsyncMock),
        patch("app.routers.upload.batch_zip.check_pending_cap", new_callable=AsyncMock),
        patch("app.routers.upload.batch_zip.queue_processing_after_commit"),
        patch("app.routers.upload.batch_zip.persist_post_commit_jobs", new_callable=AsyncMock),
        patch("app.routers.upload.batch_zip.dispatch_post_commit_actions", new_callable=AsyncMock),
        patch(
            "app.routers.upload.batch_zip.delete_object", new_callable=AsyncMock
        ) as delete_object,
        patch(
            "app.routers.upload.batch_zip.release_storage_reservation", new_callable=AsyncMock
        ) as release_reservation,
        patch("app.routers.upload.batch_zip.get_s3_client") as s3_context,
    ):
        s3 = AsyncMock()
        s3_context.return_value.__aenter__.return_value = s3
        headers = {**_auth_headers(user), "X-Upload-ID": batch_id}

        first = await client.post(
            "/api/upload/batch-zip",
            files={"file": ("batch.zip", payload, "application/zip")},
            headers=headers,
        )

        # The COMMIT actually applied, then its acknowledgement was lost.
        assert ack_lost
        assert first.status_code == 202
        assert first.json()["files"] == []

        # No destructive compensation may run once a commit was attempted.
        delete_object.assert_not_awaited()
        release_reservation.assert_not_awaited()
        quota_releases = [
            call
            for call in mock_redis.zrem.await_args_list
            if any(isinstance(a, str) and a.startswith("quarantine/") for a in call.args)
        ]
        assert quota_releases == []

        # The upload row is durable: the transaction really committed.
        rows = await db_session.scalar(select(func.count()).select_from(Upload))
        assert rows == 1

        # An identical retry reconciles from the committed row: no re-upload, and
        # the entry is returned instead of failing against a deleted object.
        second = await client.post(
            "/api/upload/batch-zip",
            files={"file": ("batch.zip", payload, "application/zip")},
            headers=headers,
        )

        assert second.status_code == 202
        assert len(second.json()["files"]) == 1
        assert s3.upload_file.await_count == 1
        delete_object.assert_not_awaited()
        release_reservation.assert_not_awaited()
