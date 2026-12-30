"""What the application needs from a search engine. Write methods return once the task has succeeded."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

# The API's authoritative scan and the engine's pagination ceiling must agree, or a
# bounded count silently turns into a partial one. Set explicitly to avoid drift.
SEARCH_MAX_TOTAL_HITS = 1_000


@dataclass(frozen=True)
class SearchQuery:
    index_name: str
    query: str
    offset: int
    limit: int
    filters: list[str]


class SearchIndex(Protocol):
    async def configure(self) -> None:
        """Create the indexes, apply their settings and provision the search-only access."""
        ...

    async def add_documents(
        self, index_name: str, documents: list[dict[str, Any]], *, operation: str | None = None
    ) -> None:
        """Add or replace documents by id. `operation` names the write in the failure message."""
        ...

    async def delete_document(self, index_name: str, document_id: str) -> None: ...

    async def delete_documents(self, index_name: str, document_ids: list[str]) -> None: ...

    async def get_documents(self, index_name: str, *, offset: int, limit: int) -> Sequence[Any]:
        """Return one page of stored documents."""
        ...

    async def multi_search(self, queries: list[SearchQuery]) -> list[list[dict[str, Any]]]:
        """Return the ranked hits of each query, in query order, with `_rankingScore`.

        Raises RuntimeError before `configure` has succeeded.
        """
        ...

    async def health(self) -> bool:
        """Return whether the engine reports itself available."""
        ...

    async def close(self) -> None: ...
