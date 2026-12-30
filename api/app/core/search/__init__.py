"""Search engine entry point: callers use `get_search_index` and the contract types."""

from app.core.search.contracts.search_index import (
    SEARCH_MAX_TOTAL_HITS,
    SearchIndex,
    SearchQuery,
)
from app.core.search.meilisearch import MeiliSearchIndex

__all__ = ["SEARCH_MAX_TOTAL_HITS", "SearchIndex", "SearchQuery", "get_search_index"]

_search_index: SearchIndex = MeiliSearchIndex()


def get_search_index() -> SearchIndex:
    return _search_index
