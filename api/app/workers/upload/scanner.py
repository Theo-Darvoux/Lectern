from app.core.security.scanner import MalwareScanner


def get_fallback_scanner() -> MalwareScanner:
    """Create a one-shot scanner for contexts without a pooled instance (e.g. tests)."""
    scanner = MalwareScanner()
    scanner.initialize()
    return scanner
