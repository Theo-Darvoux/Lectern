"""One health check per service."""

from app.services.health.checks.database import DatabaseCheck
from app.services.health.checks.email import EmailCheck
from app.services.health.checks.redis import RedisCheck
from app.services.health.checks.scanner import ScannerCheck
from app.services.health.checks.search import SearchCheck
from app.services.health.checks.storage import StorageCheck
from app.services.health.checks.workers import WorkersCheck

__all__ = [
    "DatabaseCheck",
    "EmailCheck",
    "RedisCheck",
    "ScannerCheck",
    "SearchCheck",
    "StorageCheck",
    "WorkersCheck",
]
