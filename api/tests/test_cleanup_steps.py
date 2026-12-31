"""Nightly cleanup: isolated steps, narrow row selection, protected quarantine files."""

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database.database as database
import app.workers.cleanup_uploads as cleanup
from app.core.storage.liveness import storage_key_is_live
from app.models.dead_letter import DeadLetterJob
from app.models.outbox import OutboxJob
from app.models.upload import Upload

_OLD = datetime.now(UTC) - timedelta(days=5)


@pytest.fixture
def storage(db_session: AsyncSession) -> Iterator[dict[str, Any]]:
    """Fake bucket: ``objects`` holds the keys, all of them five days old."""
    state: dict[str, Any] = {
        "objects": [],
        "delete_many": AsyncMock(),
        "delete": AsyncMock(),
        "exists": AsyncMock(return_value=False),
    }

    async def list_objects(prefix: str) -> dict[str, datetime]:
        return {key: _OLD for key in state["objects"] if key.startswith(prefix)}

    async def no_multipart_uploads() -> AsyncIterator[dict[str, Any]]:
        for upload in ():
            yield upload

    with (
        patch.object(cleanup, "async_session_factory", database.async_session_factory),
        patch.object(cleanup, "_list_objects", list_objects),
        patch.object(cleanup, "list_multipart_uploads", no_multipart_uploads),
        patch.object(cleanup, "dispatch_post_commit_actions", AsyncMock()),
        patch.object(cleanup, "delete_object", state["delete"]),
        patch.object(cleanup, "object_exists", state["exists"]),
        patch("app.workers.storage_ops.delete_storage_objects", state["delete_many"]),
    ):
        yield state


def _upload(**values: Any) -> Upload:
    upload_id = str(uuid.uuid4())
    return Upload(
        **{
            "upload_id": upload_id,
            "user_id": uuid.uuid4(),
            "quarantine_key": f"quarantine/u/{upload_id}/f.pdf",
            "filename": "f.pdf",
            "updated_at": _OLD,
            **values,
        }
    )


async def test_failed_step_does_not_skip_the_others_but_fails_the_run(
    storage: dict[str, Any], fake_redis_setup: Any
) -> None:
    storage["objects"] = ["cas/orphan", "quarantine/u/i/f.pdf"]
    with (
        patch.object(cleanup, "_expire_pending_uploads", AsyncMock(side_effect=OSError("boom"))),
        pytest.raises(RuntimeError, match="expire pending uploads"),
    ):
        await cleanup.cleanup_uploads({"redis": fake_redis_setup})

    storage["delete"].assert_awaited_once_with("cas/orphan")
    storage["delete_many"].assert_awaited_once()


async def test_nothing_unprotected_is_deleted_when_protection_is_unknown(
    storage: dict[str, Any], fake_redis_setup: Any
) -> None:
    storage["objects"] = ["quarantine/u/i/f.pdf", "uploads/u/i/f.md"]
    with (
        patch.object(cleanup, "_collect_protected_keys", AsyncMock(side_effect=OSError("boom"))),
        pytest.raises(RuntimeError, match="collect protected keys"),
    ):
        await cleanup.cleanup_uploads({"redis": fake_redis_setup})
    storage["delete_many"].assert_not_awaited()


async def test_unused_cas_ownership_ends_and_shared_objects_are_kept(
    storage: dict[str, Any], db_session: AsyncSession, fake_redis_setup: Any
) -> None:
    owner = _upload(status="clean", final_key="cas/owned", content_sha256="a" * 64, cas_ref_count=1)
    released = _upload(
        status="clean", final_key="cas/released", content_sha256="b" * 64, cas_ref_count=0
    )
    db_session.add_all([owner, released])
    await db_session.commit()

    for _night in range(2):
        await cleanup.cleanup_uploads({"redis": fake_redis_setup})

    await db_session.refresh(owner)
    assert owner.cas_ref_count == 0
    assert (await db_session.scalars(select(OutboxJob))).all() == []
    # Finished uploads without a CAS object are not processed again every night.
    storage["delete_many"].assert_not_awaited()


async def test_only_database_rows_keep_a_cas_object(
    storage: dict[str, Any], db_session: AsyncSession, fake_redis_setup: Any
) -> None:
    from app.models.cas_staging_claim import CasStagingClaim
    from app.models.material import MaterialVersion
    from app.models.pull_request import PRFileClaim, PullRequest
    from tests.test_materials import _create_directory, _create_material, _create_user

    now = datetime.now(UTC)
    user = await _create_user(db_session)
    material = await _create_material(db_session, await _create_directory(db_session, user), user)
    pr = PullRequest(title="open", author_id=user.id, payload=[])
    db_session.add(pr)
    await db_session.flush()
    db_session.add_all(
        [
            _upload(status="clean", final_key="cas/upload-owner", updated_at=now, cas_ref_count=1),
            _upload(status="failed", final_key="cas/upload-recent", updated_at=now),
            _upload(status="failed", final_key="cas/upload-old", cas_ref_count=0),
            CasStagingClaim(
                user_id=user.id,
                file_key="cas/claim",
                sha256="a" * 64,
                expires_at=now + timedelta(hours=1),
            ),
            PRFileClaim(file_key="cas/open-pr", pr_id=pr.id),
            MaterialVersion(material_id=material.id, version_number=11, file_key="cas/version"),
            MaterialVersion(
                material_id=material.id,
                version_number=12,
                file_key="cas/version-expired",
                deleted_at=now - timedelta(days=30),
            ),
        ]
    )
    await db_session.commit()
    # A reference count left behind by an older version means nothing any more.
    await fake_redis_setup.set("upload:cas:leaked", '{"ref_count": 1}')
    kept = {
        "cas/upload-owner",
        "cas/upload-recent",
        "cas/claim",
        "cas/open-pr",
        "cas/version",
    }
    dropped = {"cas/upload-old", "cas/version-expired", "cas/leaked"}
    storage["objects"] = sorted(kept | dropped)

    await cleanup.cleanup_uploads({"redis": fake_redis_setup})

    assert {call.args[0] for call in storage["delete"].await_args_list} == dropped


async def test_expired_rows_keep_their_object_until_they_are_deleted(
    db_session: AsyncSession,
) -> None:
    """A transaction may be consuming the claim or restoring the version right now."""
    from app.models.cas_staging_claim import CasStagingClaim
    from app.models.material import MaterialVersion
    from tests.test_materials import _create_directory, _create_material, _create_user

    user = await _create_user(db_session)
    material = await _create_material(db_session, await _create_directory(db_session, user), user)
    claim = CasStagingClaim(user_id=user.id, file_key="cas/claim", sha256="a" * 64, expires_at=_OLD)
    version = MaterialVersion(
        material_id=material.id,
        version_number=11,
        file_key="cas/version",
        deleted_at=_OLD - timedelta(days=30),
    )
    db_session.add_all([claim, version])
    await db_session.commit()
    for row, key in ((claim, "cas/claim"), (version, "cas/version")):
        assert await storage_key_is_live(db_session, key)
        await db_session.delete(row)
        await db_session.commit()
        assert not await storage_key_is_live(db_session, key)


async def test_quarantine_is_kept_while_an_upload_can_still_use_it(
    storage: dict[str, Any], db_session: AsyncSession, fake_redis_setup: Any
) -> None:
    now = datetime.now(UTC)

    def dead_letter(key: str, created: datetime, resolved: datetime | None = None) -> DeadLetterJob:
        return DeadLetterJob(
            job_name="process_upload",
            upload_id="upload",
            payload={"quarantine_key": key},
            created_at=created,
            resolved_at=resolved,
        )

    waiting = _upload(status="processing")
    kept = {"quarantine/unresolved", "quarantine/rerun-just-asked", str(waiting.quarantine_key)}
    dropped = {"quarantine/too-old", "quarantine/resolved", "quarantine/unknown"}
    db_session.add_all(
        [
            waiting,
            dead_letter("quarantine/unresolved", now - timedelta(days=6)),
            dead_letter("quarantine/rerun-just-asked", now - timedelta(days=2), now),
            dead_letter("quarantine/too-old", now - timedelta(days=8)),
            dead_letter("quarantine/resolved", now - timedelta(days=2), now - timedelta(days=1)),
        ]
    )
    await db_session.commit()
    storage["objects"] = sorted(kept | dropped)

    await cleanup.cleanup_uploads({"redis": fake_redis_setup})

    assert set(storage["delete_many"].await_args.args[1]) == dropped


async def test_deleted_staging_object_releases_its_reservation(
    storage: dict[str, Any], fake_redis_setup: Any
) -> None:
    storage["objects"] = ["uploads/user/upload-1/notes.md"]
    ctx = {"redis": fake_redis_setup}
    await cleanup.cleanup_uploads(ctx)
    storage["delete_many"].assert_awaited_once_with(
        ctx, ["uploads/user/upload-1/notes.md"], ["upload-1"]
    )


async def test_integrity_check_asks_storage_only_about_unlisted_objects(
    storage: dict[str, Any],
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.models.material import MaterialVersion
    from tests.test_materials import _create_directory, _create_material, _create_user

    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)
    material = await _create_material(db_session, directory, user)
    for number, key in ((11, "cas/present"), (12, "cas/missing")):
        db_session.add(
            MaterialVersion(material_id=material.id, version_number=number, file_key=key)
        )
    await db_session.commit()

    await cleanup._verify_cas_objects({"cas/present"})

    storage["exists"].assert_awaited_once_with("cas/missing")
    assert "referenced by MaterialVersion: cas/missing" in caplog.text


async def test_consumed_claim_outlives_its_expiry_while_its_contribution_is_open(
    db_session: AsyncSession, storage: dict[str, Any]
) -> None:
    """Approving a QCM contribution requires the claim its author consumed."""
    from app.models.cas_staging_claim import CasStagingClaim
    from app.models.pull_request import PRFileClaim, PullRequest
    from tests.test_materials import _create_user

    user = await _create_user(db_session)
    pr = PullRequest(title="QCM", payload=[], author_id=user.id)
    db_session.add(pr)
    await db_session.flush()

    long_ago = datetime.now(UTC) - timedelta(days=30)
    recent = datetime.now(UTC) - timedelta(days=3)
    for key, consumed_at in (
        ("cas/unused", None),
        ("cas/recent", recent),
        ("cas/open", long_ago),
        ("cas/closed", long_ago),
    ):
        db_session.add(
            CasStagingClaim(
                user_id=user.id,
                file_key=key,
                sha256="a" * 64,
                expires_at=_OLD + timedelta(days=3),
                consumed_at=consumed_at,
            )
        )
    db_session.add(PRFileClaim(file_key="cas/open", pr_id=pr.id))
    await db_session.commit()

    await cleanup._expire_cas_staging_claims()

    kept = set(await db_session.scalars(select(CasStagingClaim.file_key)))
    assert kept == {"cas/recent", "cas/open"}


async def test_thumbnail_of_an_open_contribution_is_neither_reported_nor_pruned(
    db_session: AsyncSession,
) -> None:
    from app.services import storage_reconciliation

    db_session.add_all(
        [
            _upload(status="clean", thumbnail_key="thumbnails/held.webp", cas_ref_count=1),
            _upload(status="failed", thumbnail_key="thumbnails/released.webp", cas_ref_count=0),
        ]
    )
    await db_session.commit()
    keys = ["thumbnails/held.webp", "thumbnails/released.webp"]

    async def objects() -> AsyncIterator[dict[str, Any]]:
        for key in keys:
            yield {"Key": key, "Size": 1}

    delete = AsyncMock()
    with (
        patch.object(storage_reconciliation, "list_objects", objects),
        patch.object(storage_reconciliation, "delete_object", delete),
    ):
        drift = await storage_reconciliation.find_storage_drift(db_session)
        await storage_reconciliation.prune_orphaned_keys(db_session, keys)

    assert [orphan["key"] for orphan in drift["orphans"]["thumbnails"]] == [
        "thumbnails/released.webp"
    ]
    delete.assert_awaited_once_with("thumbnails/released.webp")


async def test_contributions_expire_after_the_configured_delay(
    storage: dict[str, Any],
    db_session: AsyncSession,
    fake_redis_setup: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.models.pull_request import PRStatus, PullRequest
    from tests.test_materials import _create_user

    user = await _create_user(db_session)
    now = datetime.now(UTC)
    recent, stale = (
        PullRequest(
            title="open", author_id=user.id, payload=[], updated_at=now - timedelta(days=days)
        )
        for days in (10, 20)
    )
    db_session.add_all([recent, stale])
    await db_session.commit()
    monkeypatch.setattr(cleanup.settings, "pr_expiry_days", 14)

    await cleanup.cleanup_uploads({"redis": fake_redis_setup})

    await db_session.refresh(recent)
    await db_session.refresh(stale)
    assert (recent.status, stale.status) == (PRStatus.OPEN, PRStatus.REJECTED)


async def test_orphan_thumbnails_are_deleted_and_owned_ones_kept(
    storage: dict[str, Any], db_session: AsyncSession, fake_redis_setup: Any
) -> None:
    db_session.add_all(
        [
            _upload(status="pending", thumbnail_key="thumbnails/held.webp", cas_ref_count=1),
            _upload(status="clean", thumbnail_key="thumbnails/released.webp", cas_ref_count=0),
        ]
    )
    await db_session.commit()
    storage["objects"] = [
        "thumbnails/held.webp",
        "thumbnails/released.webp",
        "thumbnails/unknown.webp",
    ]

    await cleanup.cleanup_uploads({"redis": fake_redis_setup})

    deleted = {call.args[0] for call in storage["delete"].await_args_list}
    assert deleted == {"thumbnails/released.webp", "thumbnails/unknown.webp"}
