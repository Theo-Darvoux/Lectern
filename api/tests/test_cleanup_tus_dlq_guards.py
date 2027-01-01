"""Cleanup must not destroy uploads with live TUS sessions or rerunnable dead letters.

Regressions proven against the real cleanup functions and real DB/Redis states:
- a pending upload with a live TUS session was failed on created_at alone;
- a multipart upload referenced by a live TUS session was aborted on Initiated alone;
- a resolved dead letter lost its quarantine object 6h after resolution although
  the rerun may not have started (retention is 7 days).
Positive controls prove that genuinely inactive uploads still expire.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database.database as database
import app.workers.cleanup_uploads as cleanup
from app.models.dead_letter import DeadLetterJob
from app.models.upload import Upload
from app.services.upload import TUS_ACTIVE_SESSIONS, TUS_STATE_PREFIX


def _upload(**values: Any) -> Upload:
    upload_id = values.pop("upload_id", str(uuid.uuid4()))
    quarantine_key = values.pop("quarantine_key", f"quarantine/u/{upload_id}/f.pdf")
    return Upload(
        upload_id=upload_id,
        user_id=uuid.uuid4(),
        quarantine_key=quarantine_key,
        filename="f.pdf",
        **values,
    )


async def _add_live_tus_session(redis, *, upload_id: str, s3_upload_id: str) -> None:
    tus_id = str(uuid.uuid4())
    await redis.hset(
        f"{TUS_STATE_PREFIX}{tus_id}",
        mapping={"upload_id": upload_id, "s3_upload_id": s3_upload_id, "user_id": "u"},
    )
    await redis.sadd(TUS_ACTIVE_SESSIONS, tus_id)


async def test_pending_expiry_skips_live_tus_sessions_but_expires_inactive_ones(
    db_session: AsyncSession, fake_redis_setup
) -> None:
    old = datetime.now(UTC) - timedelta(hours=26)
    active = _upload(status="pending", created_at=old)
    inactive = _upload(status="pending", created_at=old)
    gone_session = _upload(status="pending", created_at=old)
    db_session.add_all([active, inactive, gone_session])
    await db_session.commit()

    # Live session: state key present and member of the active set.
    await _add_live_tus_session(
        fake_redis_setup, upload_id=active.upload_id, s3_upload_id="s3-active"
    )
    # Expired session: member of the active set but its state key is gone.
    await fake_redis_setup.sadd(TUS_ACTIVE_SESSIONS, str(uuid.uuid4()))

    with patch.object(cleanup, "async_session_factory", database.async_session_factory):
        await cleanup._expire_pending_uploads(fake_redis_setup)

    await db_session.refresh(active)
    await db_session.refresh(inactive)
    await db_session.refresh(gone_session)
    assert active.status == "pending"  # a live TUS session is still active
    assert inactive.status == "failed"  # no session: really inactive, expires
    assert gone_session.status == "failed"  # session state expired: inactivity-based


async def test_multipart_abort_skips_live_tus_sessions_and_pending_rows(
    db_session: AsyncSession, fake_redis_setup
) -> None:
    now = datetime.now(UTC)
    old_initiated = now - timedelta(hours=25)

    tus_protected = _upload(status="failed")  # only the TUS guard protects it
    pending_protected = _upload(status="pending")  # only the DB guard protects it
    orphan = _upload(status="failed")  # nothing protects it
    db_session.add_all([tus_protected, pending_protected, orphan])
    await db_session.commit()

    await _add_live_tus_session(
        fake_redis_setup, upload_id=tus_protected.upload_id, s3_upload_id="s3-tus"
    )

    uploads = [
        {"Key": tus_protected.quarantine_key, "UploadId": "s3-tus", "Initiated": old_initiated},
        {
            "Key": pending_protected.quarantine_key,
            "UploadId": "s3-pending",
            "Initiated": old_initiated,
        },
        {"Key": orphan.quarantine_key, "UploadId": "s3-orphan", "Initiated": old_initiated},
        {
            "Key": "quarantine/u/recent/f.pdf",
            "UploadId": "s3-recent",
            "Initiated": now - timedelta(hours=1),
        },
    ]

    async def list_multipart_uploads():
        for mp in uploads:
            yield mp

    abort = AsyncMock()
    with (
        patch.object(cleanup, "async_session_factory", database.async_session_factory),
        patch.object(cleanup, "list_multipart_uploads", list_multipart_uploads),
        patch.object(cleanup, "abort_multipart_upload", abort),
    ):
        await cleanup._abort_stale_multipart_uploads(fake_redis_setup)

    aborted = {call.args[0] for call in abort.await_args_list}
    assert aborted == {orphan.quarantine_key}


async def test_resolved_dead_letter_keeps_bytes_while_upload_row_is_failed(
    db_session: AsyncSession, fake_redis_setup
) -> None:
    now = datetime.now(UTC)
    key_failed = "quarantine/u/failed-upload/f.pdf"
    key_no_row = "quarantine/u/no-row/f.pdf"
    key_too_old = "quarantine/u/too-old/f.pdf"

    db_session.add(_upload(upload_id="failed-upload", status="failed", quarantine_key=key_failed))
    db_session.add_all(
        [
            DeadLetterJob(
                job_name="process_upload",
                upload_id="failed-upload",
                payload={"quarantine_key": key_failed},
                created_at=now - timedelta(hours=8),
                resolved_at=now - timedelta(hours=7),
            ),
            DeadLetterJob(
                job_name="process_upload",
                upload_id="no-row",
                payload={"quarantine_key": key_no_row},
                created_at=now - timedelta(hours=8),
                resolved_at=now - timedelta(hours=7),
            ),
            DeadLetterJob(
                job_name="process_upload",
                upload_id="too-old",
                payload={"quarantine_key": key_too_old},
                created_at=now - timedelta(days=8),
                resolved_at=None,
            ),
        ]
    )
    await db_session.commit()

    with patch.object(cleanup, "async_session_factory", database.async_session_factory):
        protected = await cleanup._collect_protected_keys()

    # Resolved 7h ago but the upload row is still failed: the rerun may not have
    # started, so the bytes stay protected inside the 7-day retention.
    assert key_failed in protected
    # Resolved and no upload row needs the bytes: deletable.
    assert key_no_row not in protected
    # Beyond the retention: deletable even while unresolved.
    assert key_too_old not in protected

    # The quarantine sweeper only deletes unprotected objects older than 2h.
    modified = now - timedelta(hours=3)
    delete_many = AsyncMock()
    with (
        patch.object(cleanup, "async_session_factory", database.async_session_factory),
        patch.object(
            cleanup,
            "_list_objects",
            AsyncMock(
                return_value={key_failed: modified, key_no_row: modified, key_too_old: modified}
            ),
        ),
        patch("app.workers.storage_ops.delete_storage_objects", delete_many),
    ):
        await cleanup._delete_quarantine_objects({"redis": fake_redis_setup}, protected)

    deleted = set(delete_many.await_args.args[1])
    assert key_failed not in deleted
    assert deleted == {key_no_row, key_too_old}
