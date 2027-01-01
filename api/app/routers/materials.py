from __future__ import annotations

import uuid
import zlib
from types import SimpleNamespace
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError, NotFoundError
from app.core.common.upload_queues import processing_queue_name
from app.core.database.database import get_db
from app.core.database.redis import RedisClient, get_redis, redis_client
from app.core.storage.facade import (
    generate_presigned_get,
    generate_presigned_get_cached,
    stream_object,
)
from app.dependencies.auth import CurrentUser, ReadUser, require_moderator
from app.dependencies.database import CommittedDb
from app.dependencies.rate_limit import (
    rate_limit_downloads,
    rate_limit_uploads,
    rate_limit_views,
)
from app.models.upload import Upload
from app.models.user import User, UserRole
from app.schemas.material import (
    MaterialDetailResponse,
    MaterialVersionResponse,
    project_material_detail,
    project_material_version,
)
from app.services.audit import record_download
from app.services.material import (
    get_material_attachments,
    get_material_file_info,
    get_material_thumbnail_info,
    get_material_version,
    get_material_versions,
    get_material_with_version,
    increment_download_count,
    record_view,
    resolve_thumbnail,
    set_favourite,
    toggle_like,
)
from app.services.material_text import (
    GZIP_MAGIC,
    TEXT_EDIT_MAX_BYTES,
    is_text_mime,
    save_text_content,
)

# MIME types that can be read as UTF-8 text but must NOT be edited via the text endpoint
# (they have their own security-checked upload paths).
_TEXT_READABLE_EXACT = frozenset({"image/svg+xml"})
# Viewers read at most this much text; larger files are cut and flagged with
# the ``X-Content-Truncated`` header so the client can offer the original.
_TEXT_VIEW_MAX_BYTES = 10 * 1024 * 1024
_TEXT_READ_CHUNK_BYTES = 64 * 1024

router = APIRouter(prefix="/api/materials", tags=["materials"])


async def _presigned_url(
    key: str,
    redis: Redis | None,
    *,
    force_download: bool = True,
    filename: str | None = None,
    content_type: str | None = None,
) -> str:
    """Return a presigned URL, using the Redis-cached variant when Redis is available."""
    if redis is not None:
        return await generate_presigned_get_cached(
            key,
            redis=redis,
            force_download=force_download,
            filename=filename,
            content_type=content_type,
        )
    return await generate_presigned_get(
        key,
        force_download=force_download,
        filename=filename,
        content_type=content_type,
    )


async def _current_file(
    db: AsyncSession,
    material_id: str,
    missing: str,
    *,
    requested_file_key: str | None = None,
    user_id: uuid.UUID | None = None,
) -> Any:
    """The current version, or an owned clean upload explicitly requested for preview.

    File endpoints only need the version row; the full material detail (counts,
    likes, thumbnail signing) is not worth its half-dozen queries here.
    """
    try:
        version = await get_material_file_info(db, material_id)
    except NotFoundError:
        raise NotFoundError(missing) from None
    if not version.file_key:
        raise NotFoundError(missing)
    if requested_file_key is None or requested_file_key == version.file_key:
        return version
    if user_id is None:
        raise NotFoundError(missing)

    upload = await db.scalar(
        select(Upload).where(
            Upload.user_id == user_id,
            Upload.final_key == requested_file_key,
            Upload.status == "clean",
        )
    )
    if upload is None or upload.final_key is None:
        raise NotFoundError(missing)
    return SimpleNamespace(
        file_key=upload.final_key,
        file_name=upload.filename,
        file_mime_type=upload.mime_type,
        file_size=upload.size_bytes,
    )


@router.get("/{material_id}", response_model=MaterialDetailResponse)
async def get_material(
    material_id: str,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MaterialDetailResponse:
    data = await get_material_with_version(db, material_id, current_user_id=user.id)
    return project_material_detail(data, public=user.role == UserRole.GUEST)


@router.get("/{material_id}/download-url")
async def get_material_download_url(
    material_id: str,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    _: Annotated[None, Depends(rate_limit_downloads)],
    redis: Annotated[Redis | None, Depends(get_redis)] = None,
) -> dict[str, Any]:
    version = await _current_file(db, material_id, "No file available for download")

    file_mime = version.file_mime_type or ""
    file_name = version.file_name or ""
    is_pdf = file_mime == "application/pdf" or file_name.lower().endswith(".pdf")

    url = await _presigned_url(
        version.file_key,
        redis,
        force_download=not is_pdf,
        filename=version.file_name,
        content_type=version.file_mime_type,
    )

    await increment_download_count(db, material_id)
    await record_download(
        db,
        user.id,
        uuid.UUID(material_id),
        version.version_number,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return {"url": url, "filename": version.file_name}


@router.get("/{material_id}/inline")
async def inline_material(
    material_id: str,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    file_key: str | None = None,
    redis: Annotated[Redis | None, Depends(get_redis)] = None,
) -> dict[str, Any]:
    version = await _current_file(
        db,
        material_id,
        "No file available for preview",
        requested_file_key=file_key,
        user_id=user.id,
    )

    # Images, PDFs, and Videos are safe to render inline; all other types are forced
    # to download so the browser never executes or parses unknown content.
    file_mime = version.file_mime_type or ""
    inline_safe = (
        file_mime.startswith("image/")
        or file_mime.startswith("video/")
        or file_mime == "application/pdf"
    )
    url = await _presigned_url(
        version.file_key,
        redis,
        force_download=not inline_safe,
        filename=version.file_name,
        content_type=version.file_mime_type,
    )
    return {"url": url, "filename": version.file_name}


@router.get("/{material_id}/thumbnail")
async def thumbnail_material(
    material_id: str,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis | None, Depends(get_redis)] = None,
) -> dict[str, Any]:
    """Return a signed URL for a material's card preview.

    Returns {"url": ..., "thumbnail_type": "webp" | "fallback"}.
    - "webp": a generated WebP thumbnail.
    - "fallback": no generated thumbnail; the original image, video or PDF, which
      the browser renders itself.
    Raises 404 for types without either (text, Office, audio, archives…).
    """
    try:
        mid = uuid.UUID(material_id)
    except ValueError:
        raise NotFoundError("Material not found") from None
    version = await get_material_thumbnail_info(db, mid, redis)
    if not version:
        raise NotFoundError("Material version not found")
    resolved = await resolve_thumbnail(version, redis)
    if resolved is None:
        raise NotFoundError("Thumbnail not available for this file type")
    url, thumbnail_type = resolved
    return {"url": url, "thumbnail_type": thumbnail_type}


@router.post("/{material_id}/recalculate-thumbnail")
async def recalculate_material_thumbnail(
    material_id: str,
    user: Annotated[User, Depends(require_moderator())],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Force recreate the thumbnail for a material.

    Moderator or admin privileges required. Dispatches the recalculation job and
    waits briefly for it. ``status`` is the job result ("ok", "skipped" or
    "failed"), or "queued" when the job is still running. The worker invalidates
    the thumbnail caches itself.
    """
    import time
    from typing import cast

    import app.core.database.redis as redis_core

    version = await _current_file(db, material_id, "No file available for thumbnail generation")
    target_version_id = version.id

    if redis_core.arq_pool is None:
        raise BadRequestError("Background processing is temporarily unavailable. Please try again.")

    queue_name = processing_queue_name(version.file_mime_type or "", version.file_size or 0)
    enqueue_job = cast(Any, redis_core.arq_pool.enqueue_job)
    job = await enqueue_job(
        "recalculate_thumbnail",
        _queue_name=queue_name,
        material_id=str(material_id),
        version_id=str(target_version_id) if target_version_id else None,
    )

    status = "queued"
    if job is not None:
        try:
            res = await job.result(timeout=15.0, poll_delay=0.2)
            if res in ("ok", "skipped", "failed"):
                status = res
        except Exception:
            status = "queued"

    return {
        "status": status,
        "material_id": str(material_id),
        "version_id": str(target_version_id) if target_version_id else None,
        "timestamp": int(time.time() * 1000),
    }


@router.get("/{material_id}/file")
async def stream_material_file(
    material_id: str,
    user: ReadUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    file_key: str | None = None,
    redis: Annotated[RedisClient | None, Depends(get_redis)] = None,
) -> Any:
    """Redirect a read-authenticated client to an immutable presigned object URL.

    This is the in-page media stream (video/audio players). Playback is not a
    download: it is neither recorded nor charged to the download quota. Explicit
    downloads go through ``/download-url``.
    """
    if redis is None:
        redis = redis_client

    version = await _current_file(
        db,
        material_id,
        "No file available",
        requested_file_key=file_key,
        user_id=user.id,
    )

    # S3/MinIO handles Range requests (206), which native media players require.
    file_mime = version.file_mime_type or ""
    inline_safe = (
        file_mime.startswith("image/")
        or file_mime.startswith("video/")
        or file_mime.startswith("audio/")
        or file_mime == "application/pdf"
    )
    url = await _presigned_url(
        version.file_key,
        redis,
        force_download=not inline_safe,
        filename=version.file_name,
        content_type=file_mime or None,
    )
    return RedirectResponse(url=url, status_code=302)


@router.get("/{material_id}/versions", response_model=list[MaterialVersionResponse])
async def list_versions(
    material_id: str,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[MaterialVersionResponse]:
    versions = await get_material_versions(db, material_id)
    public = user.role == UserRole.GUEST
    return [project_material_version(version, public=public) for version in versions]


@router.get(
    "/{material_id}/versions/{version_number}",
    response_model=MaterialVersionResponse,
)
async def get_version(
    material_id: str,
    version_number: int,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MaterialVersionResponse:
    version = await get_material_version(db, material_id, version_number)
    return project_material_version(version, public=user.role == UserRole.GUEST)


@router.get("/{material_id}/versions/{version_number}/download-url")
async def get_version_download_url(
    material_id: str,
    version_number: int,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    _: Annotated[None, Depends(rate_limit_downloads)],
    redis: Annotated[Redis | None, Depends(get_redis)] = None,
) -> dict[str, Any]:
    version = await get_material_version(db, material_id, version_number)
    if not version.file_key:
        raise NotFoundError("No file available for download")

    file_mime = version.file_mime_type or ""
    file_name = version.file_name or ""
    is_pdf = file_mime == "application/pdf" or file_name.lower().endswith(".pdf")

    url = await _presigned_url(
        version.file_key,
        redis,
        force_download=not is_pdf,
        filename=version.file_name,
        content_type=version.file_mime_type,
    )

    await record_download(
        db,
        user.id,
        uuid.UUID(material_id),
        version_number,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return {"url": url, "filename": version.file_name}


@router.get("/{material_id}/attachments", response_model=list[MaterialDetailResponse])
async def list_attachments(
    material_id: str,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[MaterialDetailResponse]:
    attachments = await get_material_attachments(db, material_id, current_user_id=user.id)
    public = user.role == UserRole.GUEST
    return [project_material_detail(a, public=public) for a in attachments]


@router.post("/{material_id}/view")
async def view_material(
    material_id: str,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    _: Annotated[None, Depends(rate_limit_views)],
) -> dict[str, str]:
    await record_view(db, str(user.id), material_id)
    return {"status": "ok"}


@router.post("/{material_id}/like")
async def like_material(
    material_id: str,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    try:
        uid = uuid.UUID(material_id)
    except ValueError:
        raise BadRequestError(f"Invalid material ID: {material_id}")
    liked = await toggle_like(db, user.id, uid)
    await db.commit()
    return {"liked": liked}


@router.put("/{material_id}/favourite")
async def favourite_material(
    material_id: uuid.UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    await set_favourite(db, user.id, material_id, favourited=True)
    await db.commit()
    return {"favourited": True}


@router.delete("/{material_id}/favourite")
async def unfavourite_material(
    material_id: uuid.UUID,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, bool]:
    await set_favourite(db, user.id, material_id, favourited=False)
    await db.commit()
    return {"favourited": False}


# ---------------------------------------------------------------------------
# Text-content endpoints (for inline text editing)
# ---------------------------------------------------------------------------


@router.get("/{material_id}/text-content", response_class=PlainTextResponse)
async def get_material_text_content(
    material_id: str,
    request: Request,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    file_key: str | None = None,
) -> Response:
    """Return the UTF-8 text of the material's current version.

    Works for both plain-text files and gzip-compressed text files (.gz).
    Only available for text-based MIME types. At most ``_TEXT_VIEW_MAX_BYTES``
    of (decompressed) text is returned; a longer file is cut and the response
    carries ``X-Content-Truncated: 1``. The ETag is the version's file key, so
    reopening an unchanged file is a 304.
    """
    version = await _current_file(
        db,
        material_id,
        "No file available",
        requested_file_key=file_key,
        user_id=user.id,
    )

    mime = (version.file_mime_type or "").lower()
    filename = (version.file_name or "").lower()

    # Allow gzip-wrapped text files (e.g. original.md.gz)
    is_gzip_wrapped = mime == "application/gzip" or filename.endswith(".gz")

    if not is_gzip_wrapped and not is_text_mime(mime) and mime not in _TEXT_READABLE_EXACT:
        raise BadRequestError("This file is not a text-based document and cannot be edited as text")

    etag = f'"{version.file_key}:{_TEXT_VIEW_MAX_BYTES}"'
    cache_headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=cache_headers)

    raw_bytes, truncated = await _read_text_prefix(
        version.file_key, gzip_hint=is_gzip_wrapped, limit=_TEXT_VIEW_MAX_BYTES
    )

    # Detect and strip UTF-8 BOM if present
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raw_bytes = raw_bytes[3:]

    text = _decode_text(raw_bytes, truncated=truncated)
    headers = dict(cache_headers)
    if truncated:
        headers["X-Content-Truncated"] = "1"
    return PlainTextResponse(content=text, media_type="text/plain; charset=utf-8", headers=headers)


async def _read_text_prefix(file_key: str, *, gzip_hint: bool, limit: int) -> tuple[bytes, bool]:
    """Read at most ``limit`` bytes of text, decompressing gzip on the fly.

    Returns the bytes and whether the file was longer. Only the needed prefix
    is pulled from storage, and gzip output is bounded per input chunk, so a
    huge file or a gzip bomb never lands in memory. Magic bytes are
    authoritative: a disguised gzip stream is decoded, never served raw.
    """
    out = bytearray()
    decoder: Any = None
    async with stream_object(file_key) as body:
        first = True
        while True:
            chunk: bytes = await body.read(_TEXT_READ_CHUNK_BYTES)
            if first:
                first = False
                if gzip_hint or chunk.startswith(GZIP_MAGIC):
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            if not chunk:
                return bytes(out), False
            if decoder is None:
                out += chunk
                if len(out) > limit:
                    return bytes(out[:limit]), True
                continue
            data = chunk
            try:
                while data:
                    piece = decoder.decompress(data, limit + 1 - len(out))
                    out += piece
                    if len(out) > limit:
                        return bytes(out[:limit]), True
                    tail = decoder.unconsumed_tail
                    if not piece and tail == data:
                        break
                    data = tail
            except zlib.error as exc:
                raise BadRequestError("Failed to decompress gzip-wrapped text") from exc


def _decode_text(raw_bytes: bytes, *, truncated: bool) -> str:
    """Decode UTF-8, tolerating a multi-byte character split by truncation."""
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.start >= len(raw_bytes) - 3:
            try:
                return raw_bytes[: exc.start].decode("utf-8")
            except UnicodeDecodeError:
                pass
        return raw_bytes.decode("latin-1")


@router.post("/{material_id}/text-content")
async def save_material_text_content(
    material_id: str,
    user: CurrentUser,
    db: CommittedDb,
    body: Annotated[str, Body(media_type="text/plain", max_length=TEXT_EDIT_MAX_BYTES)],
    redis: Annotated[Redis | None, Depends(get_redis)] = None,
    _: Annotated[None, Depends(rate_limit_uploads)] = None,
    *,
    request: Request,
) -> dict[str, Any]:
    """Accept raw UTF-8 text, gzip-compress it server-side, store to object storage.

    The body goes through the configured malware policy (YARA + MalwareBazaar)
    before any clean Upload row is created; a refusal leaves no row or object.
    Creates a clean Upload row so the returned file_key passes PR validation.
    Returns ``{ file_key, file_name, file_size, file_mime_type }`` ready
    to be included in an ``edit_material`` PR operation.
    """
    redis_inst = redis if redis is not None else redis_client
    version = await _current_file(db, material_id, "No version found for this material")

    return await save_text_content(
        version,
        body,
        user_id=user.id,
        user_role=user.role,
        redis=redis_inst,
        db=db,
        scanner=getattr(request.app.state, "scanner", None),
    )
