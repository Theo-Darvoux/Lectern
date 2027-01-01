"""Proof and regressions for Content-Disposition construction in two routers.

- EuroOffice file route (app/routers/eurooffice.py): the ASCII fallback already
  replaced quotes and removed CR/LF, but kept backslashes and other ASCII
  controls, which can break the quoted-string ``filename`` parameter.
- Directory ZIP download (app/routers/directories.py): ``safe_name`` only
  replaced ``/``, so quotes, CR/LF, backslashes and controls reached the header.

The hostile-case tests below assert the post-fix behaviour and were run against
the pre-fix code to prove each defect (they failed there). The "already safe"
tests pass on both pre- and post-fix code and document what was never broken.

Reachability, verified empirically against the real validators:
- ``CreateDirectoryOp`` accepts ``"`` in a directory name (NameStr allowlist
  includes printable ASCII; ``_validate_directory_name`` does not reject it),
  so a quote reaches the ZIP download header through the real creation path.
- ``CreateDirectoryOp`` rejects CR/LF (NameStr allowlist) and backslash
  (``_validate_directory_name``); DEL/C1 are stripped by ``clean_text``. No
  control character survives directory creation, so no validator rule change
  was needed.
- Upload ``_sanitize_filename`` keeps ``"`` but strips controls and replaces
  backslash; the PR ``_validate_file_name`` rejects backslash and controls.
  The EuroOffice backslash/control gap therefore only concerns legacy or
  directly-written DB rows — the route test proves the construction defect.
"""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import jwt
import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.config import settings
from app.models.directory import Directory
from app.models.material import Material, MaterialVersion
from app.models.user import User, UserRole
from app.routers import eurooffice
from app.routers.eurooffice import _create_file_grant
from app.schemas.pull_request import CreateDirectoryOp

_ALGORITHM = "HS256"


# ---------------------------------------------------------------------------
# EuroOffice file route
# ---------------------------------------------------------------------------


def _eurooffice_request(material_id: uuid.UUID, grant: str) -> Request:
    expected_url = (
        f"{settings.eurooffice_internal_api_base_url}/api/eurooffice/file/{material_id}"
        f"?grant={quote(grant, safe='')}"
    )
    bearer = jwt.encode(
        {"payload": {"url": expected_url}},
        settings.eurooffice_jwt_secret,
        algorithm=_ALGORITHM,
    )
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": f"/api/eurooffice/file/{material_id}",
            "query_string": f"grant={quote(grant, safe='')}".encode(),
            "headers": [(b"authorization", f"Bearer {bearer}".encode())],
        }
    )


async def _serve_eurooffice(monkeypatch: pytest.MonkeyPatch, file_name: str) -> str:
    """Call the real EuroOffice file route and return its Content-Disposition."""
    material_id = uuid.uuid4()
    grant = _create_file_grant(str(material_id), 1)
    monkeypatch.setattr(
        eurooffice,
        "get_material_file_info",
        AsyncMock(
            return_value=SimpleNamespace(
                version_number=1,
                file_key="cas/object",
                file_name=file_name,
                file_mime_type="application/pdf",
            )
        ),
    )
    body = AsyncMock()
    body.read = AsyncMock(side_effect=[b"data", b""])
    body.close = AsyncMock()

    @asynccontextmanager
    async def _stream(*_args, **_kwargs):
        yield body

    monkeypatch.setattr(eurooffice, "stream_object", _stream)

    response = await eurooffice.serve_file_to_eurooffice(
        _eurooffice_request(material_id, grant), material_id, AsyncMock()
    )
    assert response.status_code == 200
    return response.headers["Content-Disposition"]


@pytest.mark.asyncio
async def test_eurooffice_trailing_backslash_cannot_escape_the_quoted_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-fix: ``filename="report\"; ...`` — the backslash escapes the closing
    quote and the quoted-string swallows the rest of the header."""
    disposition = await _serve_eurooffice(monkeypatch, "report\\")
    assert disposition == ("attachment; filename=\"report_\"; filename*=UTF-8''report%5C")


@pytest.mark.asyncio
async def test_eurooffice_control_characters_never_reach_the_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-fix: ASCII controls passed through ``encode("ascii", "replace")`` raw."""
    disposition = await _serve_eurooffice(monkeypatch, "a\x01b.pdf")
    assert "\x01" not in disposition
    assert disposition == ("attachment; filename=\"a_b.pdf\"; filename*=UTF-8''a%01b.pdf")


@pytest.mark.asyncio
async def test_eurooffice_quote_was_already_neutralized(monkeypatch: pytest.MonkeyPatch) -> None:
    """Already safe pre-fix: quotes became ``_``; must stay identical post-fix."""
    disposition = await _serve_eurooffice(monkeypatch, 'a"b.pdf')
    assert disposition == ("attachment; filename=\"a_b.pdf\"; filename*=UTF-8''a%22b.pdf")


@pytest.mark.asyncio
async def test_eurooffice_crlf_never_reached_the_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """Already safe pre-fix (CR/LF removed); post-fix they become ``_`` — either
    way no raw CR/LF may appear and filename* keeps the exact name."""
    disposition = await _serve_eurooffice(monkeypatch, "a\r\nb.pdf")
    assert "\r" not in disposition
    assert "\n" not in disposition
    assert f"filename*=UTF-8''{quote('a\r\nb.pdf', safe='')}" in disposition


# ---------------------------------------------------------------------------
# Directory ZIP download route
# ---------------------------------------------------------------------------


async def _create_user(db: AsyncSession, role: UserRole = UserRole.STUDENT) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        display_name="Tester",
        role=role,
        onboarded=True,
        gdpr_consent=True,
    )
    db.add(user)
    await db.flush()
    return user


async def _create_directory(db: AsyncSession, user: User, name: str) -> Directory:
    directory = Directory(
        id=uuid.uuid4(),
        parent_id=None,
        name=name,
        slug=f"dir-{uuid.uuid4().hex[:8]}",
        type="folder",
        created_by=user.id,
    )
    db.add(directory)
    await db.flush()
    return directory


async def _create_material_with_version(
    db: AsyncSession, directory: Directory, user: User, file_name: str = "report.pdf"
) -> None:
    mat = Material(
        id=uuid.uuid4(),
        directory_id=directory.id,
        title="Material",
        slug=f"mat-{uuid.uuid4().hex[:8]}",
        type="pdf",
        author_id=user.id,
        current_version=1,
    )
    db.add(mat)
    await db.flush()
    version = MaterialVersion(
        id=uuid.uuid4(),
        material_id=mat.id,
        version_number=1,
        file_key=f"uploads/{user.id}/{uuid.uuid4().hex}/{file_name}",
        file_name=file_name,
        file_size=1024,
        file_mime_type="application/pdf",
    )
    db.add(version)
    await db.flush()


def _auth_headers(user: User) -> dict[str, str]:
    from app.core.security.security import create_access_token

    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


def _make_stream_mock(content: bytes):
    body = AsyncMock()
    body.read = AsyncMock(side_effect=[content, b""])
    body.close = AsyncMock()

    @asynccontextmanager
    async def _stream(*_args, **_kwargs):
        yield body

    return _stream


async def _download_disposition(
    client: AsyncClient, db_session: AsyncSession, dir_name: str
) -> str:
    from unittest.mock import patch

    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user, name=dir_name)
    await _create_material_with_version(db_session, directory, user)
    await db_session.commit()

    with patch("app.routers.directories.stream_object", _make_stream_mock(b"PDF content")):
        response = await client.get(
            f"/api/directories/{directory.id}/download",
            headers=_auth_headers(user),
        )
    assert response.status_code == 200
    return response.headers["content-disposition"]


@pytest.mark.asyncio
async def test_directory_zip_quote_in_name_cannot_break_the_quoted_string(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Pre-fix: ``filename="My "Docs".zip"`` — the quote terminates the
    quoted-string early. The name is reachable through the real creation
    validator (see test_directory_creation_validator_below)."""
    disposition = await _download_disposition(client, db_session, 'My "Docs"')
    assert disposition == (
        "attachment; filename=\"My _Docs_.zip\"; filename*=UTF-8''My%20%22Docs%22.zip"
    )


@pytest.mark.asyncio
async def test_directory_zip_crlf_in_name_never_reaches_the_header(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Pre-fix: raw CR/LF from a legacy/DB-direct name reached the header.
    Creation validators block CR/LF, but the response construction must not
    depend on that."""
    disposition = await _download_disposition(client, db_session, "a\r\nb")
    assert "\r" not in disposition
    assert "\n" not in disposition
    assert disposition == ("attachment; filename=\"a__b.zip\"; filename*=UTF-8''a%0D%0Ab.zip")


@pytest.mark.asyncio
async def test_directory_zip_normal_name_unchanged(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    disposition = await _download_disposition(client, db_session, "MyDir")
    assert disposition == ("attachment; filename=\"MyDir.zip\"; filename*=UTF-8''MyDir.zip")


# ---------------------------------------------------------------------------
# Creation validator reachability (documents why no validator change was needed)
# ---------------------------------------------------------------------------


def test_directory_creation_validator_accepts_quotes() -> None:
    """The quote that breaks the pre-fix ZIP header is reachable via the real
    creation path: NameStr allows printable ASCII and _validate_directory_name
    does not reject ``"``."""
    op = CreateDirectoryOp(name='My "Docs"')
    assert op.name == 'My "Docs"'


@pytest.mark.parametrize("bad", ["a\rb", "a\nb", "a\r\nb"])
def test_directory_creation_validator_rejects_crlf(bad: str) -> None:
    """CR/LF never survive NameStr, so no validator hardening was required."""
    with pytest.raises(ValidationError):
        CreateDirectoryOp(name=bad)


def test_directory_creation_validator_rejects_backslash() -> None:
    with pytest.raises(ValidationError):
        CreateDirectoryOp(name="a\\b")


def test_directory_creation_validator_strips_del_and_c1() -> None:
    """clean_text strips DEL/C1 before the allowlist check; the stored name is
    left without control characters. Behaviour intentionally unchanged."""
    assert CreateDirectoryOp(name="a\x7fb").name == "ab"
    assert CreateDirectoryOp(name="a\x85b").name == "ab"
