"""Nightly purge of download records, notifications and finished uploads."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.download_audit import DownloadAudit
from app.models.material import Material, MaterialVersion
from app.models.notification import Notification
from app.models.pull_request import PRFileClaim, PullRequest
from app.models.upload import Upload
from app.models.user import User, UserRole
from app.workers.retention import HISTORY_RETENTION, purge_expired_history

OLD = datetime.now(UTC) - HISTORY_RETENTION - timedelta(days=1)
RECENT = datetime.now(UTC) - HISTORY_RETENTION + timedelta(days=1)


def _upload(name: str, **values: object) -> Upload:
    defaults: dict[str, object] = {"status": "applied", "updated_at": OLD}
    return Upload(upload_id=name, filename=name, **(defaults | values))


async def test_purge_deletes_only_expired_rows_nothing_relies_on(db_session: AsyncSession) -> None:
    user = User(email="a@example.com", role=UserRole.STUDENT, onboarded=True)
    material = Material(title="Doc", slug="doc", type="document")
    db_session.add_all([user, material])
    await db_session.flush()
    pr = PullRequest(type="batch", title="Open", payload=[], author_id=user.id)
    db_session.add(pr)
    await db_session.flush()
    legacy_id = str(uuid.uuid4())
    for created_at in (OLD, RECENT):
        db_session.add_all(
            [
                DownloadAudit(user_id=user.id, material_id=material.id, created_at=created_at),
                Notification(user_id=user.id, type="t", title="n", created_at=created_at),
            ]
        )
    db_session.add_all(
        [
            _upload("expired", final_key="cas/a"),
            _upload("expired-failed", status="failed"),
            _upload("recent", updated_at=RECENT),
            _upload("processing", status="processing"),
            _upload("owner", status="clean", final_key="cas/b", cas_ref_count=1),
            _upload("claimed", status="clean", final_key="uploads/u/claimed/f.md"),
            _upload(legacy_id, final_key=f"uploads/u/{legacy_id}/f.md"),
            PRFileClaim(file_key="uploads/u/claimed/f.md", pr_id=pr.id),
            MaterialVersion(
                material_id=material.id,
                version_number=1,
                file_key=f"materials/anonymous/{legacy_id}/f.md",
            ),
        ]
    )
    await db_session.commit()

    await purge_expired_history({})

    kept = set(await db_session.scalars(select(Upload.upload_id)))
    assert kept == {"recent", "processing", "owner", "claimed", legacy_id}
    for model in (DownloadAudit, Notification):
        dates = (await db_session.scalars(select(model.created_at))).all()
        assert len(dates) == 1
