import logging

from app.core.common.upload_keys import UPLOAD_QUOTA_PREFIX
from app.core.database.post_commit import (
    acknowledge_outbox_completion,
    record_outbox_execution_failure,
)
from app.core.storage.facade import delete_object
from app.workers.retry import retry_unless_exhausted

logger = logging.getLogger(__name__)

# Seconds before the second and third attempts of the jobs the outbox does not follow to
# completion. Their last failure is only logged: quota entries and reservations expire on
# their own.
_RETRY_DELAYS = (10, 60)


def _job_try(ctx: dict) -> int:  # type: ignore[type-arg]
    return int(ctx.get("job_try", 1))


def _completion_session_factory(ctx: dict, outbox_id: str | None):  # type: ignore[type-arg]
    if outbox_id is None:
        return None
    session_factory = ctx.get("db_sessionmaker")
    if session_factory is None:
        raise RuntimeError("Completion-tracked storage job has no DB session factory")
    return session_factory


async def _acknowledge_completion(session_factory: object, outbox_id: str) -> None:
    acknowledged = await acknowledge_outbox_completion(session_factory, outbox_id)
    if not acknowledged:
        raise RuntimeError(f"Unable to acknowledge storage outbox row {outbox_id}")


async def _record_completion_failure(
    session_factory: object, outbox_id: str, exc: BaseException
) -> None:
    try:
        await record_outbox_execution_failure(session_factory, outbox_id, exc)
    except Exception:
        logger.exception("Failed to persist storage worker failure for outbox %s", outbox_id)


async def add_cas_references(ctx: dict, references: list[dict]) -> None:  # type: ignore[type-arg]
    """Do nothing: outbox rows from older versions still name this job.

    CAS objects are no longer counted. Remove it once those rows are delivered.
    """


async def release_cas_references(
    ctx: dict,  # type: ignore[type-arg]
    references: list[dict],
    *,
    outbox_id: str | None = None,
) -> None:
    """Acknowledge outbox rows from older versions, like :func:`add_cas_references`."""
    if outbox_id is not None:
        await _acknowledge_completion(_completion_session_factory(ctx, outbox_id), outbox_id)


async def delete_storage_objects(
    ctx: dict,  # type: ignore[type-arg]
    keys: list[str],
    reservation_ids: list[str] | None = None,
    promoted_legacy: bool = False,
    *,
    outbox_id: str | None = None,
) -> None:
    """Delete a list of object keys from S3-compatible storage.

    CAS keys are deliberately rejected: other uploads or materials may share the
    object, so only the orphan cleanup deletes it, after checking its owners.
    ``promoted_legacy`` is ignored; outbox rows from older versions still pass it.
    """
    session_factory = _completion_session_factory(ctx, outbox_id)
    try:
        errors: list[Exception] = []
        for key in keys:
            try:
                if key.startswith("cas/"):
                    raise ValueError("CAS objects are shared; only the orphan cleanup deletes them")
                await delete_object(key)
                logger.info("Deleted storage object: %s", key)

            except Exception as exc:
                logger.error("Failed to delete storage object %s: %s", key, exc)
                errors.append(exc)
        if errors:
            raise ExceptionGroup("One or more storage objects could not be deleted", errors)
        if reservation_ids:
            # Keep reservations until every object deletion succeeds.
            await _release_reservations(ctx, [{"reservation_ids": reservation_ids}])

        if outbox_id is not None:
            assert session_factory is not None
            await _acknowledge_completion(session_factory, outbox_id)
    except Exception as exc:
        if outbox_id is not None and session_factory is not None:
            await _record_completion_failure(session_factory, outbox_id, exc)
        raise


async def release_upload_quota(ctx: dict, user_id: str, members: list[str]) -> None:  # type: ignore[type-arg]
    """Remove synthetic upload reservations after their DB owners are deleted."""
    redis = ctx.get("redis")
    if redis is None:
        from app.core.database.redis import redis_client

        redis = redis_client
    if not members:
        return
    try:
        await redis.zrem(f"{UPLOAD_QUOTA_PREFIX}{user_id}", *members)
    except Exception as exc:
        retry_unless_exhausted(_job_try(ctx), _RETRY_DELAYS, exc)
        raise


async def release_storage_reservations(
    ctx: dict,  # type: ignore[type-arg]
    payload: dict | list[dict],
) -> None:
    """Release upload capacity reservations.

    Outbox rows written by older versions also carry ``refresh_legacy_usage``,
    which no longer means anything.
    """
    items = payload if isinstance(payload, list) else [payload]
    try:
        await _release_reservations(ctx, items)
    except Exception as exc:
        retry_unless_exhausted(_job_try(ctx), _RETRY_DELAYS, exc)
        raise


async def _release_reservations(ctx: dict, items: list[dict]) -> None:  # type: ignore[type-arg]
    redis = ctx.get("redis")
    if redis is None:
        from app.core.database.redis import redis_client

        redis = redis_client

    from app.core.storage.capacity import release_storage_reservation

    errors: list[Exception] = []
    for item in items:
        reservation_ids = item.get("reservation_ids") or []
        for reservation_id in reservation_ids:
            try:
                await release_storage_reservation(reservation_id, redis)
            except Exception as exc:
                logger.error("Failed to release storage reservation %s: %s", reservation_id, exc)
                errors.append(exc)
    if errors:
        raise ExceptionGroup("One or more storage reservations could not be released", errors)
