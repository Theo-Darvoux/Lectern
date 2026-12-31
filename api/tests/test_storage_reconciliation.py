"""The admin drift report and the nightly purge must agree on what is an orphan."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.material import Material, MaterialVersion
from app.models.upload import Upload
from app.services import storage_reconciliation

_OLD = datetime.now(UTC) - timedelta(days=10)


def _upload(**values: Any) -> Upload:
    defaults = {"upload_id": uuid.uuid4().hex, "filename": "a.pdf", "status": "clean"}
    return Upload(**{**defaults, "updated_at": _OLD, **values})


async def _drift(db: AsyncSession, *keys: str) -> dict[str, Any]:
    async def objects(prefix: str = "") -> AsyncIterator[dict[str, Any]]:
        for key in keys:
            yield {"Key": key, "Size": 10, "LastModified": _OLD}

    with patch.object(storage_reconciliation, "list_objects", objects):
        return await storage_reconciliation.find_storage_drift(db)


async def _deleted_version(db: AsyncSession, **values: Any) -> None:
    from tests.test_materials import _create_user

    user = await _create_user(db)
    material = Material(title="m", slug="m", type="document", author_id=user.id)
    db.add(material)
    await db.flush()
    db.add(MaterialVersion(material_id=material.id, version_number=1, **values))
    await db.commit()


async def test_file_of_a_revertible_version_is_not_an_orphan(db_session: AsyncSession) -> None:
    await _deleted_version(
        db_session,
        file_key="cas/deleted",
        thumbnail_key="thumbnails/deleted.webp",
        cas_sha256="a" * 64,
        deleted_at=datetime.now(UTC) - timedelta(hours=1),
    )

    drift = await _drift(db_session, "cas/deleted", "thumbnails/deleted.webp")

    assert drift["orphans"]["cas"] == []
    assert drift["orphans"]["thumbnails"] == []


async def test_released_upload_neither_hides_an_orphan_nor_reports_a_missing_file(
    db_session: AsyncSession,
) -> None:
    db_session.add_all(
        [
            _upload(final_key="cas/released", cas_ref_count=0),
            _upload(final_key="cas/purged", cas_ref_count=0),
        ]
    )
    await db_session.commit()

    drift = await _drift(db_session, "cas/released")

    assert [orphan["key"] for orphan in drift["orphans"]["cas"]] == ["cas/released"]
    assert drift["missing"]["cas"] == []
