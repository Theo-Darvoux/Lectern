import gzip
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.material import Material, MaterialVersion
from tests.test_materials import _auth_headers, _create_directory, _create_user


class _FakeBody:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._payload)
        chunk, self._payload = self._payload[:size], self._payload[size:]
        return chunk


def fake_stream_object(payload: bytes):  # noqa: ANN201
    @asynccontextmanager
    async def _stream(_file_key: str) -> AsyncIterator[_FakeBody]:
        yield _FakeBody(payload)

    return _stream


@pytest.mark.asyncio
async def test_get_material_text_content_implicit_gzip(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """
    Test that text content is correctly decompressed even if the DB
    metadata doesn't explicitly flag it as gzip, but the bytes start with 1f 8b.
    """
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)

    # Create a material that looks like Markdown
    material = Material(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        directory_id=directory.id,
        title="Droit Chap 6",
        slug="droit-chap-6",
        type="markdown",
        author_id=user.id,
    )
    db_session.add(material)

    # Version with text/markdown but content will be gzipped
    version = MaterialVersion(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        material_id=material.id,
        version_number=1,
        file_key="materials/test/droit.md",
        file_name="droit.md",
        file_size=100,
        file_mime_type="text/markdown",
    )
    db_session.add(version)
    await db_session.commit()

    original_text = "# Chapitre 6: Droit\n\nContenu du cours..."
    gzipped_bytes = gzip.compress(original_text.encode("utf-8"))

    with patch("app.services.material_text.stream_object", new=fake_stream_object(gzipped_bytes)):
        response = await client.get(
            f"/api/materials/{material.id}/text-content", headers=_auth_headers(user)
        )

        assert response.status_code == 200
        assert response.text == original_text
        assert "text/plain" in response.headers["Content-Type"]


@pytest.mark.asyncio
async def test_get_material_text_content_plain_text(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Test that normal plain text still works."""
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)

    material = Material(
        id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        directory_id=directory.id,
        title="Plain Notes",
        slug="plain-notes",
        type="markdown",
        author_id=user.id,
    )
    db_session.add(material)

    version = MaterialVersion(
        id=uuid.UUID("00000000-0000-0000-0000-000000000004"),
        material_id=material.id,
        version_number=1,
        file_key="materials/test/plain.md",
        file_name="plain.md",
        file_size=100,
        file_mime_type="text/markdown",
    )
    db_session.add(version)
    await db_session.commit()

    original_text = "Just some plain text."

    with patch(
        "app.services.material_text.stream_object",
        new=fake_stream_object(original_text.encode("utf-8")),
    ):
        response = await client.get(
            f"/api/materials/{material.id}/text-content", headers=_auth_headers(user)
        )

        assert response.status_code == 200
        assert response.text == original_text


@pytest.mark.asyncio
async def test_get_material_text_content_truncates_and_revalidates(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """A long file is cut to the viewer limit and flagged; an unchanged one is a 304."""
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)
    material = Material(
        directory_id=directory.id,
        title="Huge Log",
        slug="huge-log",
        type="document",
        author_id=user.id,
    )
    db_session.add(material)
    db_session.add(
        MaterialVersion(
            material=material,
            version_number=1,
            file_key="materials/test/huge.txt",
            file_name="huge.txt",
            file_size=0,
            file_mime_type="text/plain",
        )
    )
    await db_session.commit()

    payload = "é" * (6 * 1024 * 1024)  # 12 MiB of 2-byte characters
    with (
        patch("app.routers.materials.TEXT_VIEW_MAX_BYTES", 1001),
        patch("app.services.material_text.stream_object", new=fake_stream_object(payload.encode())),
    ):
        response = await client.get(
            f"/api/materials/{material.id}/text-content", headers=_auth_headers(user)
        )
        assert response.status_code == 200
        assert response.headers["X-Content-Truncated"] == "1"
        # The cut lands mid-character: the partial byte is dropped, not mis-decoded.
        assert response.text == "é" * 500

        etag = response.headers["ETag"]
        cached = await client.get(
            f"/api/materials/{material.id}/text-content",
            headers={**_auth_headers(user), "If-None-Match": etag},
        )
        assert cached.status_code == 304


@pytest.mark.asyncio
async def test_generic_mime_html_is_text_and_exposes_truncation_header(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _create_user(db_session)
    directory = await _create_directory(db_session, user)
    material = Material(
        directory_id=directory.id,
        title="HTML cheatsheet",
        slug="html-cheatsheet",
        type="document",
        author_id=user.id,
    )
    db_session.add(material)
    db_session.add(
        MaterialVersion(
            material=material,
            version_number=1,
            file_key="materials/test/cheatsheet.html",
            file_name="cheatsheet.html",
            file_size=100,
            file_mime_type="application/octet-stream",
        )
    )
    await db_session.commit()

    payload = "<!doctype html><script>window.__preview = true</script>"
    with patch(
        "app.services.material_text.stream_object",
        new=fake_stream_object(payload.encode()),
    ):
        response = await client.get(
            f"/api/materials/{material.id}/text-content",
            headers={**_auth_headers(user), "Origin": settings.frontend_url},
        )

    assert response.status_code == 200
    assert response.text == payload
    assert response.headers["X-Content-Truncated"] == "0"
    exposed_headers = response.headers["Access-Control-Expose-Headers"]
    assert "X-Content-Truncated" in exposed_headers
    assert "Content-Encoding" in exposed_headers
