import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.material import Material, MaterialVersion
from app.models.upload import Upload
from app.models.user import User
from tests.test_materials import _auth_headers, _create_directory, _create_user


class _FakeBody:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._payload)
        chunk, self._payload = self._payload[:size], self._payload[size:]
        return chunk


def _fake_stream_object(payloads: dict[str, bytes], seen: list[str]):  # noqa: ANN201
    @asynccontextmanager
    async def _stream(file_key: str) -> AsyncIterator[_FakeBody]:
        seen.append(file_key)
        yield _FakeBody(payloads[file_key])

    return _stream


async def _live_text_material(db: AsyncSession, user: User) -> Material:
    directory = await _create_directory(db, user)
    material = Material(
        directory_id=directory.id,
        title="Live document",
        slug=f"live-{uuid.uuid4().hex}",
        type="markdown",
        author_id=user.id,
    )
    db.add(material)
    await db.flush()
    db.add(
        MaterialVersion(
            material=material,
            version_number=1,
            file_key="uploads/live/document.md",
            file_name="live.md",
            file_size=10,
            file_mime_type="text/markdown",
        )
    )
    await db.flush()
    return material


def _clean_upload(user: User, file_key: str, *, status: str = "clean") -> Upload:
    return Upload(
        upload_id=str(uuid.uuid4()),
        user_id=user.id,
        final_key=file_key,
        status=status,
        filename="draft.md",
        mime_type="text/markdown",
        size_bytes=11,
    )


def _signed_url(key: str, **_kwargs: object) -> str:
    return f"https://signed.example/{key}"


@pytest.mark.asyncio
async def test_text_content_reads_the_owned_draft_key_instead_of_the_live_version(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _create_user(db_session)
    material = await _live_text_material(db_session, user)
    draft_key = f"uploads/{user.id}/{uuid.uuid4()}/draft.md"
    db_session.add(_clean_upload(user, draft_key))
    await db_session.commit()
    payloads = {
        "uploads/live/document.md": b"live body",
        draft_key: b"draft body",
    }
    seen: list[str] = []

    with patch(
        "app.services.material_text.stream_object",
        new=_fake_stream_object(payloads, seen),
    ):
        response = await client.get(
            f"/api/materials/{material.id}/text-content?file_key={quote(draft_key, safe='')}",
            headers=_auth_headers(user),
        )

    assert response.status_code == 200
    assert response.text == "draft body"
    assert seen == [draft_key]


@pytest.mark.asyncio
async def test_inline_and_media_urls_use_the_owned_draft_key(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _create_user(db_session)
    material = await _live_text_material(db_session, user)
    draft_key = f"uploads/{user.id}/{uuid.uuid4()}/draft.md"
    db_session.add(_clean_upload(user, draft_key))
    await db_session.commit()
    query = quote(draft_key, safe="")

    with (
        patch(
            "app.routers.materials.generate_presigned_get",
            new=AsyncMock(side_effect=_signed_url),
        ),
        patch(
            "app.routers.materials.generate_presigned_get_cached",
            new=AsyncMock(side_effect=_signed_url),
        ),
    ):
        inline = await client.get(
            f"/api/materials/{material.id}/inline?file_key={query}",
            headers=_auth_headers(user),
        )
        media = await client.get(
            f"/api/materials/{material.id}/file?file_key={query}",
            headers=_auth_headers(user),
            follow_redirects=False,
        )

    expected_url = f"https://signed.example/{draft_key}"
    assert inline.status_code == 200
    assert inline.json()["url"] == expected_url
    assert media.status_code == 302
    assert media.headers["location"] == expected_url


@pytest.mark.asyncio
@pytest.mark.parametrize("ownership", ["foreign", "pending"])
async def test_file_key_preview_rejects_foreign_or_unscanned_uploads(
    client: AsyncClient,
    db_session: AsyncSession,
    ownership: str,
) -> None:
    user = await _create_user(db_session)
    material = await _live_text_material(db_session, user)
    owner = await _create_user(db_session) if ownership == "foreign" else user
    draft_key = f"uploads/{owner.id}/{uuid.uuid4()}/draft.md"
    db_session.add(
        _clean_upload(owner, draft_key, status="pending" if ownership == "pending" else "clean")
    )
    await db_session.commit()

    with patch(
        "app.routers.materials.generate_presigned_get_cached",
        new=AsyncMock(side_effect=_signed_url),
    ) as presign:
        response = await client.get(
            f"/api/materials/{material.id}/inline?file_key={quote(draft_key, safe='')}",
            headers=_auth_headers(user),
        )

    assert response.status_code == 404
    presign.assert_not_awaited()
