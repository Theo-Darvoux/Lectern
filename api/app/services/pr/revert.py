"""Build and apply the revert of an applied pull request."""

import typing
import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.common.exceptions import BadRequestError
from app.models.pull_request import PRStatus, PullRequest
from app.services.pr.hierarchy import acquire_directory_tree_lock, build_browse_path
from app.services.pr.operations import FORWARD_OPERATIONS, REVERSE_OPERATIONS


def _build_reverse_ops(applied_result: list[dict[str, typing.Any]]) -> list[dict[str, typing.Any]]:
    """Build the list of reverse operations from an applied_result, in reverse order."""
    reverse_ops: list[dict[str, typing.Any]] = []

    for enriched in reversed(applied_result):
        operation = FORWARD_OPERATIONS.get(str(enriched.get("op", "")))
        if operation:
            reverse_ops.append(operation.reverse(enriched))

    return reverse_ops


async def revert_pr(
    db: AsyncSession,
    original_pr: PullRequest,
    admin_user_id: uuid.UUID,
) -> PullRequest:
    """
    Create and immediately apply a revert PR that undoes all operations
    from the original PR. The original is marked as reverted.
    """
    if original_pr.applied_result is None:
        raise BadRequestError(
            "PR has no applied_result — cannot revert (legacy PR without pre-state snapshot)"
        )

    for enriched in original_pr.applied_result:
        op_type = str(enriched.get("op", ""))
        operation = FORWARD_OPERATIONS.get(op_type)
        if operation and operation.requires_pre_state and not enriched.get("pre_state"):
            raise BadRequestError(
                f"Operation '{op_type}' in PR is missing pre_state snapshot — "
                "cannot revert (legacy PR approved before revert support was added)"
            )

    reverse_ops = _build_reverse_ops(original_pr.applied_result)

    revert = PullRequest(
        id=uuid.uuid4(),
        type="revert",
        status=PRStatus.APPROVED,
        title=f"Revert: {original_pr.title}",
        description=f'Automatic revert of PR "{original_pr.title}" (id: {original_pr.id})',
        payload=reverse_ops,
        summary_types=list({op["op"] for op in reverse_ops}),
        author_id=admin_user_id,
        reviewed_by=admin_user_id,
        reverts_pr_id=original_pr.id,
        approved_at=datetime.now(UTC),
    )
    db.add(revert)
    await db.flush()

    id_map: dict[str, uuid.UUID] = {}
    result_ops: list[dict[str, typing.Any]] = []

    # Reverts can also contain a non-hierarchy row-locking edit followed by a
    # hierarchy/namespace mutation.  Acquire the advisory lock before the first
    # reverse executor whenever any reverse operation needs it, preserving the
    # same advisory-lock -> row-lock ordering as normal PR application.
    if any(
        (reverse := REVERSE_OPERATIONS.get(str(op.get("op") or "")))
        and reverse.changes_directory_tree(op)
        for op in reverse_ops
    ):
        await acquire_directory_tree_lock(db)

    for op in reverse_ops:
        op_type = str(op["op"])
        reverse = REVERSE_OPERATIONS.get(op_type)
        if not reverse:
            raise BadRequestError(f"No revert executor for op type: {op_type}")

        result_id = await reverse.execute(db, op, revert, id_map)

        enriched_rev: dict[str, typing.Any] = dict(op)
        enriched_rev["result_id"] = str(result_id)
        bp = await build_browse_path(db, op_type, result_id)
        if bp:
            enriched_rev["result_browse_path"] = bp
        result_ops.append(enriched_rev)

    revert.applied_result = result_ops
    flag_modified(revert, "applied_result")

    original_pr.reverted_by_pr_id = revert.id

    return revert
