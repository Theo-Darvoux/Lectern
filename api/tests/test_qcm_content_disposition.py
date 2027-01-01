"""Proof and regression for the QCM Moodle-export Content-Disposition header.

Route: ``GET /api/qcm/export-moodle/{material_id}`` (``app/routers/qcm.py``).

Pre-fix proof, established by running this file against the unfixed route:

- The "already safe" tests (quote, backslash, CR/LF in the material title) PASS
  on the pre-fix code: the route's slug sanitizer ``re.sub(r"[^\\w\\- ]", "", title)``
  strips those characters, so they never reach the header. No HTTP response
  splitting is possible through them, before or after the fix.
- Defect CONFIRMED on the pre-fix code: ``\\w`` matches Unicode word characters,
  so a title containing CJK/Cyrillic/Greek letters survives the sanitizer.
  Starlette encodes header values as latin-1 (``MutableHeaders.append``), and
  constructing the ``Response`` raises ``UnicodeEncodeError`` — the export fails
  with HTTP 500. The post-fix assertions below fail pre-fix with exactly that
  error (or with a missing ``filename*`` parameter).

The fix keeps the existing slug semantics and builds the header like the other
routers: ``ascii_filename_fallback`` for the quoted-string ``filename`` and the
exact UTF-8 name percent-encoded in ``filename*``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest

from app.core.media.mimetypes import QCM_MIME_TYPE
from app.routers import qcm as qcm_router


def _stored_qcm() -> bytes:
    return json.dumps(
        {"version": 1, "chapters": [{"id": "ch1", "title": "C", "questions": []}]}
    ).encode()


async def _export_response(title: str):
    """Call the real export route for a material titled ``title``."""
    material = {
        "title": title,
        "current_version_info": {
            "file_key": "cas/abc123",
            "file_mime_type": QCM_MIME_TYPE,
        },
    }
    with (
        patch.object(qcm_router, "get_material_with_version", new=AsyncMock(return_value=material)),
        patch.object(qcm_router, "read_full_object", new=AsyncMock(return_value=_stored_qcm())),
    ):
        return await qcm_router.export_moodle_xml(
            "material-1", SimpleNamespace(id=uuid.uuid4()), AsyncMock()
        )


def _header(response) -> str:
    return response.headers["content-disposition"]


def _quoted_filename(value: str) -> str:
    """Extract the quoted-string ``filename`` parameter value."""
    return value.split('filename="', 1)[1].split('"', 1)[0]


# ── Already safe pre-fix: quote / backslash / CR-LF never reach the header ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "expected_name"),
    [
        ('evil"title', "eviltitle.xml"),
        ("evil\\title", "eviltitle.xml"),
        ("evil\r\ntitle", "eviltitle.xml"),
        ('evil"\r\nX-Injected: 1', "evilX-Injected-1.xml"),
        ("evil;title", "eviltitle.xml"),
    ],
)
async def test_hostile_ascii_never_reaches_the_header(title: str, expected_name: str) -> None:
    """Refutation of response splitting: the slug sanitizer strips these."""
    response = await _export_response(title)

    assert _header(response) == (
        f"attachment; filename=\"{expected_name}\"; filename*=UTF-8''{expected_name}"
    )


# ── Defect fixed: non-latin-1 word characters crashed header encoding ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "title",
    ["cjk 中文 title", "cyrillic Привет title", "greek Αθήνα title"],
)
async def test_non_latin1_title_exports_with_ascii_fallback(title: str) -> None:
    """Pre-fix this raised UnicodeEncodeError (HTTP 500) on Response construction."""
    response = await _export_response(title)
    value = _header(response)
    # Starlette encodes header values as latin-1: this must not raise.
    value.encode("latin-1")
    assert "\r" not in value and "\n" not in value
    fallback = _quoted_filename(value)
    assert fallback.endswith(".xml")
    assert all(0x20 <= ord(c) <= 0x7E and c not in '"\\' for c in fallback)
    # The exact UTF-8 name rides in filename*.
    assert "filename*=UTF-8''" in value


@pytest.mark.asyncio
async def test_ascii_title_keeps_its_exact_name() -> None:
    response = await _export_response("My Quiz 2024")
    value = _header(response)
    assert 'filename="My-Quiz-2024.xml"' in value
    assert f"filename*=UTF-8''{quote('My-Quiz-2024.xml', safe='')}" in value


@pytest.mark.asyncio
async def test_accented_title_uses_ascii_fallback_and_utf8_name() -> None:
    """é is latin-1 encodable, so pre-fix this did not crash — but the raw
    non-ASCII byte sat in the header. The shared rule replaces it in the
    fallback and carries the exact name in filename*."""
    response = await _export_response("Réseau")
    value = _header(response)
    value.encode("latin-1")
    assert 'filename="R_seau.xml"' in value
    assert f"filename*=UTF-8''{quote('Réseau.xml', safe='')}" in value
