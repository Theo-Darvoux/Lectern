"""Contract for how a stored object reaches the end user."""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class Delivery(Protocol):
    """How signed object URLs are produced for end users."""

    def file_url(
        self,
        file_key: str,
        *,
        ttl: int,
        force_download: bool,
        filename: str | None,
        content_type: str | None,
    ) -> str | None:
        """Signed single-file URL, or ``None`` to fall back to presigned S3."""
        ...
