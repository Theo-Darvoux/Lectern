"""Shared typed exception hierarchy for file security, sanitization, and compression."""


class SanitizationError(ValueError):
    """Base exception for file sanitization and metadata stripping errors."""


class UnsafeFileError(SanitizationError):
    """Raised when a file contains active or unsafe content (macros, scripts, active objects)."""


class UnreadableFileError(SanitizationError):
    """Raised when a file is too damaged to parse, without any sign of hostile content."""


class TooManyPagesError(SanitizationError):
    """Raised when a document exceeds a parser's page limit, without any sign of hostile content."""


EXIT_UNREADABLE_FILE = 3
"""Exit status by which the sandboxed parser child reports UnreadableFileError."""

EXIT_OUT_OF_MEMORY = 4
"""Exit status by which the sandboxed parser child reports that it hit its memory limit."""
