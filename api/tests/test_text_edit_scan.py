"""Malware-scan policy on the text-edit staging route.

The route must never expose a clean Upload row or object without the verdict
the upload pipeline requires: YARA gate, then MalwareBazaar SHA-256 lookup
when an API key is configured, under the configured fail-open/fail-closed
policy. These tests drive the real route and service with a spy scanner.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import BadRequestError, ServiceUnavailableError
from app.core.database.post_commit import PostCommitKey
from app.main import app
from app.models.material import Material, MaterialVersion
from app.models.upload import Upload
from app.routers.materials import save_material_text_content
from tests.test_materials import _auth_headers, _create_directory, _create_user


def _spy_scanner(events: list[str] | None = None) -> Any:
    """Scanner double recording its calls; clean verdicts by default."""
    scanner = AsyncMock()

    async def _scan(file_path: Any, filename: str) -> None:
        if events is not None:
            events.append("scan")

    async def _bazaar(sha256: str, filename: str, *, fail_closed: Any = None) -> None:
        if events is not None:
            events.append("bazaar")
        return None

    scanner.scan_file_path = AsyncMock(side_effect=_scan)
    scanner.check_malwarebazaar = AsyncMock(side_effect=_bazaar)
    return scanner


def _request_with(scanner: Any) -> Any:
    """Stub the Request FastAPI injects, carrying ``scanner`` on app.state."""
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(scanner=scanner)))


async def _make_text_material(db_session: AsyncSession) -> tuple[Any, Any]:
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)
    material = Material(
        directory_id=directory.id,
        title="Scan Test",
        slug=f"scan-test-{uuid.uuid4().hex}",
        type="markdown",
        author_id=user.id,
    )
    db_session.add(material)
    await db_session.flush()
    db_session.add(
        MaterialVersion(
            material=material,
            version_number=1,
            file_key="materials/test/scan.md",
            file_name="scan.md",
            file_size=3,
            file_mime_type="text/markdown",
        )
    )
    await db_session.commit()
    db_session.info[PostCommitKey.MANAGED_TRANSACTION] = True
    return user, material


@contextmanager
def _storage_patches(events: list[str] | None = None) -> Iterator[AsyncMock]:
    """Patch storage/quota side effects; yield the upload mock for assertions."""
    upload_mock = AsyncMock()

    async def _upload(*args: Any, **kwargs: Any) -> None:
        if events is not None:
            events.append("upload")

    upload_mock.side_effect = _upload
    with (
        patch("app.services.material_text.read_full_object", new=AsyncMock(return_value=b"old")),
        patch("app.services.material_text.upload_file", new=upload_mock),
        patch("app.services.material_text.check_pending_cap", new=AsyncMock()),
        patch("app.services.material_text.reserve_storage_limit", new=AsyncMock()),
        patch("app.services.material_text.release_storage_reservation", new=AsyncMock()),
        patch("app.services.material_text.delete_object", new=AsyncMock()),
    ):
        yield upload_mock


async def _upload_rows(db_session: AsyncSession, user: Any) -> list[Upload]:
    result = await db_session.execute(select(Upload).where(Upload.user_id == user.id))
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_clean_verdict_scans_before_upload_and_clean_row(db_session: AsyncSession) -> None:
    user, material = await _make_text_material(db_session)
    events: list[str] = []
    scanner = _spy_scanner(events)

    with _storage_patches(events):
        result = await save_material_text_content(
            str(material.id),
            user,
            db_session,
            "new contents",
            MagicMock(),
            request=_request_with(scanner),
        )

    # The scan verdict precedes any object write, and the temp file is gone.
    assert events == ["scan", "upload"]
    scanner.scan_file_path.assert_awaited_once()
    scan_args = scanner.scan_file_path.call_args.args
    assert scan_args[1] == "scan.md"
    assert not scan_args[0].exists()

    rows = await _upload_rows(db_session, user)
    assert len(rows) == 1
    assert rows[0].status == "clean"
    assert rows[0].final_key == result["file_key"]


@pytest.mark.asyncio
async def test_malware_yara_verdict_refused_no_row_no_object(db_session: AsyncSession) -> None:
    user, material = await _make_text_material(db_session)
    scanner = _spy_scanner()
    scanner.scan_file_path = AsyncMock(
        side_effect=BadRequestError("ERR_MALWARE_DETECTED: Eicar-Test-File")
    )

    with _storage_patches() as upload_mock:
        with pytest.raises(BadRequestError, match="ERR_MALWARE_DETECTED"):
            await save_material_text_content(
                str(material.id),
                user,
                db_session,
                "new contents",
                MagicMock(),
                request=_request_with(scanner),
            )
        upload_mock.assert_not_awaited()

    assert await _upload_rows(db_session, user) == []


@pytest.mark.asyncio
async def test_scanner_error_fail_closed_refused_no_row_no_object(
    db_session: AsyncSession,
) -> None:
    user, material = await _make_text_material(db_session)
    scanner = _spy_scanner()
    scanner.scan_file_path = AsyncMock(
        side_effect=ServiceUnavailableError("Malware scan is temporarily unavailable")
    )

    with _storage_patches() as upload_mock:
        with pytest.raises(ServiceUnavailableError):
            await save_material_text_content(
                str(material.id),
                user,
                db_session,
                "new contents",
                MagicMock(),
                request=_request_with(scanner),
            )
        upload_mock.assert_not_awaited()

    assert await _upload_rows(db_session, user) == []


@pytest.mark.asyncio
async def test_missing_scanner_refused_when_scan_enabled(db_session: AsyncSession) -> None:
    """Fail-closed: no scanner available means no clean row, ever."""
    user, material = await _make_text_material(db_session)
    assert settings.malware_scan_enabled

    with _storage_patches() as upload_mock:
        with pytest.raises(ServiceUnavailableError):
            await save_material_text_content(
                str(material.id),
                user,
                db_session,
                "new contents",
                MagicMock(),
                request=_request_with(None),
            )
        upload_mock.assert_not_awaited()

    assert await _upload_rows(db_session, user) == []


@pytest.mark.asyncio
async def test_bazaar_threat_refused_after_yara_passed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, material = await _make_text_material(db_session)
    monkeypatch.setattr(settings, "malwarebazaar_api_key", "test-key")
    events: list[str] = []
    scanner = _spy_scanner(events)

    async def _threat(sha256: str, filename: str, *, fail_closed: Any = None) -> str:
        events.append("bazaar")
        return "Eicar-Test-File"

    scanner.check_malwarebazaar = AsyncMock(side_effect=_threat)

    with _storage_patches(events) as upload_mock:
        with pytest.raises(BadRequestError, match="ERR_MALWARE_DETECTED"):
            await save_material_text_content(
                str(material.id),
                user,
                db_session,
                "new contents",
                MagicMock(),
                request=_request_with(scanner),
            )
        upload_mock.assert_not_awaited()

    # YARA ran first, then the hash lookup; nothing was published.
    assert events == ["scan", "bazaar"]
    assert await _upload_rows(db_session, user) == []


@pytest.mark.asyncio
async def test_bazaar_unavailable_fail_open_continues(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-open policy: an unreachable Bazaar lookup does not block the edit."""
    user, material = await _make_text_material(db_session)
    monkeypatch.setattr(settings, "malwarebazaar_api_key", "test-key")
    monkeypatch.setattr(settings, "malwarebazaar_fail_closed", False)
    scanner = _spy_scanner()
    # The real scanner returns None on unreachable service in fail-open mode.
    scanner.check_malwarebazaar = AsyncMock(return_value=None)

    with _storage_patches():
        await save_material_text_content(
            str(material.id),
            user,
            db_session,
            "new contents",
            MagicMock(),
            request=_request_with(scanner),
        )

    scanner.check_malwarebazaar.assert_awaited_once()
    rows = await _upload_rows(db_session, user)
    assert len(rows) == 1
    assert rows[0].status == "clean"


@pytest.mark.asyncio
async def test_bazaar_unavailable_fail_closed_refused(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, material = await _make_text_material(db_session)
    monkeypatch.setattr(settings, "malwarebazaar_api_key", "test-key")
    monkeypatch.setattr(settings, "malwarebazaar_fail_closed", True)
    scanner = _spy_scanner()
    scanner.check_malwarebazaar = AsyncMock(
        side_effect=ServiceUnavailableError("MalwareBazaar returned HTTP 500")
    )

    with _storage_patches() as upload_mock:
        with pytest.raises(ServiceUnavailableError):
            await save_material_text_content(
                str(material.id),
                user,
                db_session,
                "new contents",
                MagicMock(),
                request=_request_with(scanner),
            )
        upload_mock.assert_not_awaited()

    assert await _upload_rows(db_session, user) == []


@pytest.mark.asyncio
async def test_bazaar_transport_error_fail_closed_refused(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raw transport error under fail-closed is converted to a clean 503."""
    user, material = await _make_text_material(db_session)
    monkeypatch.setattr(settings, "malwarebazaar_api_key", "test-key")
    monkeypatch.setattr(settings, "malwarebazaar_fail_closed", True)
    scanner = _spy_scanner()
    scanner.check_malwarebazaar = AsyncMock(side_effect=httpx.ConnectError("boom"))

    with _storage_patches() as upload_mock:
        with pytest.raises(ServiceUnavailableError):
            await save_material_text_content(
                str(material.id),
                user,
                db_session,
                "new contents",
                MagicMock(),
                request=_request_with(scanner),
            )
        upload_mock.assert_not_awaited()

    assert await _upload_rows(db_session, user) == []


@pytest.mark.asyncio
async def test_scan_disabled_by_config_skips_scanner(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Config-disabled scanning matches the pipeline: no scan, and no claim one ran."""
    user, material = await _make_text_material(db_session)
    monkeypatch.setattr(settings, "malware_scan_enabled", False)
    scanner = _spy_scanner()

    with _storage_patches():
        await save_material_text_content(
            str(material.id),
            user,
            db_session,
            "new contents",
            MagicMock(),
            request=_request_with(scanner),
        )

    scanner.scan_file_path.assert_not_awaited()
    scanner.check_malwarebazaar.assert_not_awaited()
    rows = await _upload_rows(db_session, user)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_http_route_injects_app_state_scanner(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through FastAPI, the scanner comes from request.app.state.scanner."""
    user, material = await _make_text_material(db_session)
    events: list[str] = []
    scanner = _spy_scanner(events)
    monkeypatch.setattr(app.state, "scanner", scanner, raising=False)

    with _storage_patches(events):
        response = await client.post(
            f"/api/materials/{material.id}/text-content",
            content=b"new contents",
            headers={**_auth_headers(user), "content-type": "text/plain"},
        )

    assert response.status_code == 200, response.text
    assert events == ["scan", "upload"]
    assert response.json()["file_name"] == "scan.md"


@pytest.mark.asyncio
async def test_http_malware_verdict_returns_400_and_no_clean_row(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, material = await _make_text_material(db_session)
    scanner = _spy_scanner()
    scanner.scan_file_path = AsyncMock(
        side_effect=BadRequestError("ERR_MALWARE_DETECTED: Eicar-Test-File")
    )
    monkeypatch.setattr(app.state, "scanner", scanner, raising=False)

    with _storage_patches() as upload_mock:
        response = await client.post(
            f"/api/materials/{material.id}/text-content",
            content=b"new contents",
            headers={**_auth_headers(user), "content-type": "text/plain"},
        )
        upload_mock.assert_not_awaited()

    assert response.status_code == 400
    assert "ERR_MALWARE_DETECTED" in response.json()["detail"]
    assert await _upload_rows(db_session, user) == []
