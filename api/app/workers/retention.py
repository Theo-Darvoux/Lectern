"""Nightly deletion of history rows that are past their retention period."""

import logging
import typing
from datetime import UTC, datetime, timedelta

from sqlalchemy import Delete, delete, exists, or_

from app.models.download_audit import DownloadAudit
from app.models.material import MaterialVersion
from app.models.notification import Notification
from app.models.pull_request import PRFileClaim
from app.models.upload import Upload

logger = logging.getLogger(__name__)

# Six months, as the privacy page announces for diagnostic logs.
HISTORY_RETENTION = timedelta(days=180)


def _expired_uploads(cutoff: datetime) -> Delete:
    """Match finished uploads that nothing relies on any more.

    Kept whatever their age: an upload that still owns its object, one attached to an open
    contribution, and one whose file is still under ``materials/``, because the
    ``migrate-cas-v2`` command reads its hash from here.
    """
    in_open_contribution = exists().where(PRFileClaim.file_key == Upload.final_key)
    has_legacy_file = exists().where(
        MaterialVersion.file_key.like("materials/%"),
        MaterialVersion.file_key.contains(Upload.upload_id),
    )
    return delete(Upload).where(
        Upload.updated_at < cutoff,
        Upload.status.not_in(("pending", "processing")),
        Upload.cas_ref_count == 0,
        or_(Upload.final_key.is_(None), ~in_open_contribution),
        ~has_legacy_file,
    )


async def purge_expired_history(ctx: dict[str, typing.Any]) -> None:
    from app.core.database.database import async_session_factory

    cutoff = datetime.now(UTC) - HISTORY_RETENTION
    statements = {
        "download records": delete(DownloadAudit).where(DownloadAudit.created_at < cutoff),
        "notifications": delete(Notification).where(Notification.created_at < cutoff),
        "uploads": _expired_uploads(cutoff),
    }
    for label, statement in statements.items():
        async with async_session_factory() as db:
            result = await db.execute(statement.execution_options(synchronize_session=False))
            await db.commit()
        logger.info("Purged %d expired %s", getattr(result, "rowcount", 0), label)
