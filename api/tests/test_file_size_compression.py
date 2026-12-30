import json
import uuid
from contextlib import nullcontext
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.workers.process_upload_post_scan import process_upload_post_scan


@pytest.mark.asyncio
async def test_post_scan_preserves_immutable_cas_metadata_in_db_and_cache():
    """Derived processing must not replace authoritative CAS hash/size metadata."""
    # Setup mocks
    mock_redis = AsyncMock()
    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_upload = MagicMock(status="clean", size_bytes=10000, content_sha256="cas-sha")
    mock_db.scalar = AsyncMock(return_value=mock_upload)
    mock_db.execute = AsyncMock(return_value=MagicMock())

    ctx = {"redis": mock_redis, "db_sessionmaker": MagicMock(return_value=mock_db), "job_try": 1}

    # Mock ProcessingFile with a specific size
    sanitized_size = 5000
    mock_pf = MagicMock()
    mock_pf.size = sanitized_size
    mock_pf.path = "/tmp/fake.pdf"
    mock_pf.sha256 = AsyncMock(return_value="sha256")
    mock_pf.cleanup = MagicMock()

    # Mock download result
    dr = MagicMock()
    dr.pf = mock_pf
    dr.original_sha256 = "sha256"
    dr.initial_size = 10000
    dr.actual_mime = "application/pdf"
    dr.mime_category = "document"
    dr.cas_key = "cas_key"

    # Mock existing Redis status
    initial_payload = {"status": "clean", "result": {"size": 10000, "processing_status": "pending"}}
    mock_redis.get = AsyncMock(return_value=json.dumps(initial_payload))
    mock_redis.rpush = AsyncMock(return_value=1)
    mock_redis.publish = AsyncMock()

    with (
        patch(
            "app.workers.process_upload_post_scan.run_download_and_validate",
            AsyncMock(return_value=dr),
        ),
        patch(
            "app.workers.process_upload_post_scan.run_thumbnail_stage", AsyncMock(return_value=None)
        ),
        patch("app.workers.process_upload_post_scan.delete_object", AsyncMock()),
        patch("app.workers.process_upload_post_scan.trigger_pending_auto_merges", AsyncMock()),
        patch(
            "app.workers.process_upload_post_scan.UploadWorkerRepository", autospec=True
        ) as mock_repo,
        patch("app.workers.upload.auto_merge.notify_user", AsyncMock()),
        # The lock runs a Redis script, which this mock cannot execute.
        patch(
            "app.workers.upload.lifecycle_lock.redis_lock",
            lambda *_args, **_kwargs: nullcontext(),
        ),
    ):
        repo_instance = mock_repo.return_value
        repo_instance.update_processing_status = AsyncMock()
        repo_instance.get_auth_config = AsyncMock(return_value={})
        repo_instance.maybe_dispatch_webhook = AsyncMock()

        await process_upload_post_scan(
            ctx,
            upload_id="upload_id",
            user_id="user_id",
            quarantine_key="quarantine_key",
            original_filename="file.pdf",
            mime_type="application/pdf",
            original_sha256="sha256",
            cas_key="cas_key",
            cas_s3_key="cas/s3_key",
            initial_size=10000,
        )

        # Verify the conditionally locked DB row was updated.
        assert mock_upload.size_bytes == 10000
        assert mock_upload.content_sha256 == "cas-sha"
        assert mock_upload.processing_status == "complete"

        # Verify Redis cache update
        status_payloads = [
            json.loads(call.args[1])
            for call in mock_redis.set.call_args_list
            if str(call.args[0]).startswith("upload:status:")
        ]
        assert status_payloads
        assert status_payloads[-1]["result"]["size"] == 10000
        assert status_payloads[-1]["result"]["processing_status"] == "complete"


@pytest.mark.asyncio
async def test_exec_create_material_fetches_db_size():
    """Directly test the create_material operation uses Upload table size."""
    from app.services.pr.operations import FORWARD_OPERATIONS

    mock_db = AsyncMock()
    mock_db.info = {}
    # AsyncSession.get_bind() is synchronous. Model that contract explicitly so
    # hierarchy-lock code can inspect the test dialect without awaiting a mock.
    mock_db.get_bind = MagicMock(return_value=MagicMock(dialect=MagicMock(name="sqlite")))

    directory_id = uuid.uuid4()
    payload = {
        "op": "create_material",
        "title": "Test",
        "type": "document",
        "directory_id": str(directory_id),
        "file_key": "cas/abc",
        "file_size": 10000,  # Old size
    }

    sanitized_size = 5555

    # The same result shape supports the tag query and the Upload metadata query.
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.one_or_none.return_value = (sanitized_size, "a" * 64, "application/pdf")
    mock_db.execute = AsyncMock(return_value=result)

    with (
        patch(
            "app.services.pr.operations.materials.Material", return_value=MagicMock(id=uuid.uuid4())
        ) as mock_mat,
        patch("app.services.pr.versions.MaterialVersion") as mock_ver,
        patch(
            "app.services.pr.operations.materials.unique_material_slug",
            AsyncMock(return_value="slug"),
        ),
        patch("app.services.pr.operations.materials.Tag", MagicMock()),
        patch("app.services.pr.operations.materials.select", MagicMock()),
        patch("app.services.pr.versions.select", MagicMock()),
    ):
        await FORWARD_OPERATIONS["create_material"].execute(
            mock_db, payload, MagicMock(), id_map={}
        )

        # Verify MaterialVersion was created with the authoritative upload size.
        _, kwargs = mock_ver.call_args
        assert kwargs["file_size"] == sanitized_size


@pytest.mark.asyncio
async def test_apply_pr_prepares_files_before_hierarchy_lock():
    """External file preparation must precede the transaction-scoped tree lock."""
    from app.services.pr import apply as pr_apply
    from app.services.pr import versions as pr_versions
    from app.services.pr.operations import FORWARD_OPERATIONS

    events: list[str] = []
    result_id = uuid.uuid4()
    author_id = uuid.uuid4()

    async def fake_prepare(
        db: Any,
        operations: list[dict[str, Any]],
        prepared_author_id: uuid.UUID | None,
        *,
        is_anonymous: bool = False,
    ) -> None:
        assert operations
        assert prepared_author_id == author_id
        events.append("prepare")
        db.info[pr_versions._PR_PREPARED_VERSION_FILES_KEY] = {}
        db.info[pr_versions._PR_PREPARED_VERSION_FILES_ACTIVE_KEY] = True

    async def fake_lock(_db: Any) -> None:
        events.append("lock")

    async def fake_executor(
        _db: Any, _payload: dict[str, Any], _pr: Any, _id_map: dict[str, uuid.UUID]
    ) -> uuid.UUID:
        events.append("execute")
        return result_id

    db = AsyncMock()
    db.info = {}
    contribution = MagicMock(
        applied_result=None,
        payload=[
            {
                "op": "create_material",
                "title": "Prepared before lock",
                "type": "document",
                "file_key": "cas/example",
            }
        ],
        author_id=author_id,
    )

    with (
        patch.object(pr_apply, "_prepare_pr_version_files", fake_prepare),
        patch.object(pr_apply, "acquire_directory_tree_lock", fake_lock),
        patch.object(FORWARD_OPERATIONS["create_material"], "execute", fake_executor),
        patch.object(pr_apply, "build_browse_path", AsyncMock(return_value=None)),
        patch.object(pr_apply, "flag_modified"),
    ):
        await pr_apply.apply_pr(db, contribution)

    assert events == ["prepare", "lock", "execute"]
