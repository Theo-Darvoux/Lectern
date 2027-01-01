"""ARQ only reruns a job that raises ``Retry``, so each retried job must ask for it."""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from arq import Retry

from app.workers import storage_ops
from app.workers.retry import retry_unless_exhausted


def test_retry_helper_uses_each_delay_once_then_returns() -> None:
    cause = ConnectionError("down")
    for job_try, delay in ((1, 5), (2, 10)):
        with pytest.raises(Retry) as raised:
            retry_unless_exhausted(job_try, (5, 10), cause)
        assert raised.value.defer_score == delay * 1000
        assert raised.value.__cause__ is cause
    retry_unless_exhausted(3, (5, 10), cause)


def test_retried_jobs_stay_within_the_arq_attempt_limit() -> None:
    from arq.worker import Worker

    from app.workers import process_upload_post_scan
    from app.workers.upload.constants import UPLOAD_RETRY_DELAYS

    limit = Worker.__init__.__kwdefaults__["max_tries"]
    for delays in (
        UPLOAD_RETRY_DELAYS,
        process_upload_post_scan._RETRY_DELAYS,
        storage_ops._RETRY_DELAYS,
    ):
        assert len(delays) + 1 <= limit


async def _release_quota(ctx: dict[str, Any]) -> None:
    await storage_ops.release_upload_quota(ctx, "user", ["member"])


async def _release_reservation(ctx: dict[str, Any]) -> None:
    await storage_ops.release_storage_reservations(ctx, {"reservation_ids": ["upload"]})


@pytest.mark.parametrize("job", [_release_quota, _release_reservation])
async def test_storage_jobs_are_retried_then_fail(job: Any) -> None:
    redis = AsyncMock()
    redis.zrem.side_effect = ConnectionError("redis down")
    failure = AsyncMock(side_effect=ConnectionError("redis down"))
    with patch("app.core.storage.capacity.release_storage_reservation", failure):
        with pytest.raises(Retry):
            await job({"redis": redis, "job_try": 1})
        with pytest.raises((ConnectionError, ExceptionGroup)):
            await job({"redis": redis, "job_try": 3})


async def test_delete_storage_objects_propagates_reservation_release_failure() -> None:
    redis = AsyncMock()
    delete = AsyncMock()
    failure = AsyncMock(side_effect=ConnectionError("redis down"))
    with (
        patch("app.workers.storage_ops.delete_object", delete),
        patch("app.core.storage.capacity.release_storage_reservation", failure),
        pytest.raises(ExceptionGroup, match="storage reservations could not be released"),
    ):
        await storage_ops.delete_storage_objects(
            {"redis": redis, "job_try": 1}, ["uploads/u/i/f.txt"], ["i"]
        )

    delete.assert_awaited_once_with("uploads/u/i/f.txt")
    failure.assert_awaited_once_with("i", redis)
