"""Contract of a per-format metadata sanitizer."""

from abc import ABC, abstractmethod
from pathlib import Path


class FileSanitizer(ABC):
    fail_closed: bool
    """A failure must reject the file, and success must produce a new output file."""

    @abstractmethod
    def handles(self, mime_type: str) -> bool:
        """Whether this sanitizer takes files of this MIME type."""

    @abstractmethod
    async def strip(self, file_path: Path, mime_type: str) -> Path:
        """Return the sanitized file. Best-effort sanitizers return file_path on failure."""
