"""Fail-open / fail-closed MalwareBazaar policy on the text-edit path.

The text path (``app/services/material_text.py`` ``_scan_text_before_clean``)
delegates the outage policy to ``MalwareScanner.check_malwarebazaar``, which
reads ``settings.malwarebazaar_fail_closed`` when the caller does not pass
``fail_closed``. These tests pin that policy with a real scanner whose HTTP
client fails — no real network is involved.

Note: the autouse ``_isolate_test_settings`` conftest fixture forces
``malwarebazaar_fail_closed=True`` during tests, so each test sets the value
explicitly. The default-pin test asserts the Pydantic field default, not the
singleton (which the environment and that fixture can override).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import Settings, settings
from app.core.common.exceptions import BadRequestError, ServiceUnavailableError
from app.core.security.scanner import MalwareScanner
from app.services.material_text import _scan_text_before_clean


def _scanner_with_client(client: MagicMock) -> MalwareScanner:
    """A real scanner whose YARA gate passes and whose HTTP client is mocked."""
    scanner = MalwareScanner()
    scanner.client = client
    return scanner


def _failing_transport_client() -> MagicMock:
    client = MagicMock()
    client.post = AsyncMock(side_effect=httpx.ConnectError("bazaar unreachable"))
    return client


def _http_error_client(status_code: int) -> MagicMock:
    client = MagicMock()
    response = MagicMock()
    response.status_code = status_code
    client.post = AsyncMock(return_value=response)
    return client


def _malware_hit_client() -> MagicMock:
    client = MagicMock()
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "query_status": "ok",
        "data": [{"signature": "Win32.Test.Malware"}],
    }
    client.post = AsyncMock(return_value=response)
    return client


@pytest.fixture
def bazaar_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "malware_scan_enabled", True)
    monkeypatch.setattr(settings, "malwarebazaar_api_key", "test-key")


@pytest.mark.asyncio
async def test_fail_open_admits_text_on_transport_outage(
    bazaar_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default policy (fail_closed=False): an unreachable MalwareBazaar does not
    block the text edit; the local YARA gate remains authoritative."""
    monkeypatch.setattr(settings, "malwarebazaar_fail_closed", False)
    scanner = _scanner_with_client(_failing_transport_client())
    with patch.object(scanner, "scan_file_path", new=AsyncMock()) as yara:
        await _scan_text_before_clean(scanner, b"hello world", "note.txt")
    yara.assert_awaited_once()


@pytest.mark.asyncio
async def test_fail_closed_refuses_text_on_transport_outage(
    bazaar_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "malwarebazaar_fail_closed", True)
    scanner = _scanner_with_client(_failing_transport_client())
    with patch.object(scanner, "scan_file_path", new=AsyncMock()):
        with pytest.raises(ServiceUnavailableError):
            await _scan_text_before_clean(scanner, b"hello world", "note.txt")


@pytest.mark.asyncio
async def test_fail_open_admits_text_on_http_500(
    bazaar_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "malwarebazaar_fail_closed", False)
    scanner = _scanner_with_client(_http_error_client(500))
    with patch.object(scanner, "scan_file_path", new=AsyncMock()):
        await _scan_text_before_clean(scanner, b"hello world", "note.txt")


@pytest.mark.asyncio
async def test_fail_closed_refuses_text_on_http_500(
    bazaar_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "malwarebazaar_fail_closed", True)
    scanner = _scanner_with_client(_http_error_client(500))
    with patch.object(scanner, "scan_file_path", new=AsyncMock()):
        with pytest.raises(ServiceUnavailableError):
            await _scan_text_before_clean(scanner, b"hello world", "note.txt")


@pytest.mark.asyncio
async def test_fail_open_still_blocks_a_known_malware_hit(
    bazaar_configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-open only relaxes outages: a positive MalwareBazaar verdict still
    blocks the text edit."""
    monkeypatch.setattr(settings, "malwarebazaar_fail_closed", False)
    scanner = _scanner_with_client(_malware_hit_client())
    with patch.object(scanner, "scan_file_path", new=AsyncMock()):
        with pytest.raises(BadRequestError, match="ERR_MALWARE_DETECTED"):
            await _scan_text_before_clean(scanner, b"hello world", "note.txt")


def test_malwarebazaar_fail_closed_field_default_is_false() -> None:
    """Pin the code default the documentation must describe (fail-open). The
    deployed value is environment-dependent and deliberately not asserted here."""
    assert Settings.model_fields["malwarebazaar_fail_closed"].default is False
