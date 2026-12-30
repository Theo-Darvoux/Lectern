"""Confirm an outbox job once it has finished, or record why it failed."""

import logging
from typing import Any

from app.core.database.post_commit import (
    acknowledge_outbox_completion,
    record_outbox_execution_failure,
)

logger = logging.getLogger(__name__)


def completion_session_factory(ctx: dict, outbox_id: str | None) -> Any:  # type: ignore[type-arg]
    """Return the session factory of a completion-tracked job, ``None`` for any other job."""
    if outbox_id is None:
        return None
    session_factory = ctx.get("db_sessionmaker")
    if session_factory is None:
        raise RuntimeError("Completion-tracked job has no DB session factory")
    return session_factory


async def acknowledge_completion(session_factory: object, outbox_id: str) -> None:
    acknowledged = await acknowledge_outbox_completion(session_factory, outbox_id)
    if not acknowledged:
        raise RuntimeError(f"Unable to acknowledge outbox row {outbox_id}")


async def record_completion_failure(
    session_factory: object, outbox_id: str, exc: BaseException
) -> None:
    """Best effort: the caller raises ``exc`` itself."""
    try:
        await record_outbox_execution_failure(session_factory, outbox_id, exc)
    except Exception:
        logger.exception("Failed to persist worker failure for outbox %s", outbox_id)
