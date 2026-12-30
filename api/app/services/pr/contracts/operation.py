"""What an operation of a pull request must provide."""

import typing
import uuid
from abc import ABC, abstractmethod

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pull_request import PullRequest


class Operation(ABC):
    """One change that a pull request or its revert applies."""

    @abstractmethod
    async def execute(
        self,
        db: AsyncSession,
        op: dict[str, typing.Any],
        pr: PullRequest,
        id_map: dict[str, uuid.UUID],
    ) -> uuid.UUID:
        """Apply `op` and return the id of the item. `id_map` maps temp ids to real ids."""

    @abstractmethod
    def changes_directory_tree(self, op: dict[str, typing.Any]) -> bool:
        """Whether `op` mutates the shared hierarchy/slug namespace, so needs its lock."""


class ForwardOperation(Operation):
    """An operation that a contributor submits, and that can be reverted."""

    requires_pre_state: typing.ClassVar[bool] = False
    """True if a revert is impossible without the snapshot of `capture_pre_state`."""

    @abstractmethod
    async def capture_pre_state(
        self, db: AsyncSession, op: dict[str, typing.Any], id_map: dict[str, uuid.UUID]
    ) -> dict[str, typing.Any] | None:
        """Snapshot and row-lock the target before mutation; None if there is nothing to keep."""

    @abstractmethod
    def reverse(self, enriched: dict[str, typing.Any]) -> dict[str, typing.Any]:
        """Build the reverse operation from this operation's `applied_result` entry."""
