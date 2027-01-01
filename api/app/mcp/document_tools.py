"""Document, upload, QCM and download tools for the hosted MCP server.

Binary payloads stay outside the JSON-RPC request: multipart tools return
pre-signed part URLs, and download tools return expiring URLs or bounded text.
Route application logic is reused with its dependencies invoked explicitly,
because direct Python calls do not run FastAPI's ``Depends`` injection.
"""

import json
import re
import uuid
from typing import Annotated, Any

from defusedxml import ElementTree
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.types import ToolAnnotations
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from app.core.database import redis as redis_core
from app.core.media.mimetypes import QCM_MIME_TYPE
from app.core.storage.facade import (
    generate_presigned_get,
    generate_presigned_get_cached,
    read_object_bytes,
)
from app.dependencies.rate_limit import rate_limit_downloads, rate_limit_uploads
from app.mcp.auth import authenticated_db
from app.mcp.runtime import http_request
from app.mcp.tools import _CANCEL, _CREATE, _READ_ONLY, _tool_errors
from app.models.upload import Upload
from app.models.user import User, UserRole
from app.routers.materials import (
    get_material_download_url as material_download_route,
)
from app.routers.materials import (
    get_version_download_url as version_download_route,
)
from app.routers.qcm import (
    MOODLE_XML_MAX_BYTES,
    QCM_MAX_BYTES,
    QCM_MAX_IMAGE_CHARS,
    QCMStageRequest,
)
from app.routers.qcm import (
    stage_qcm as stage_qcm_route,
)
from app.routers.upload.file_status import upload_status as upload_status_route
from app.routers.upload.presigned import (
    presigned_multipart_abort as abort_multipart_route,
)
from app.routers.upload.presigned import (
    presigned_multipart_complete as complete_multipart_route,
)
from app.routers.upload.presigned import (
    presigned_multipart_init as init_multipart_route,
)
from app.routers.upload.presigned import (
    presigned_multipart_resume as resume_multipart_route,
)
from app.schemas.material import (
    PresignedMultipartCompleteRequest,
    S3PartETag,
    UploadInitRequest,
    project_material_detail,
    project_material_version,
)
from app.services.directory import get_directory_download_entries
from app.services.material import (
    get_material_attachments,
    get_material_versions,
    get_material_with_version,
)
from app.services.material import (
    get_material_version as get_material_version_service,
)
from app.services.material_text import read_text_content
from app.services.qcm_moodle import (
    QCM_MAX_ANSWERS_PER_QUESTION,
    QCM_MAX_IMAGES,
    QCM_MAX_QUESTIONS,
    generate_moodle_xml,
)
from app.services.qcm_moodle import (
    parse_moodle_xml as parse_moodle_xml_service,
)

# Leave room for the JSON-RPC envelope and escaping under the transport's 1 MiB
# request ceiling. Larger payloads use the multipart data plane instead.
MCP_INLINE_XML_MAX_BYTES = 600 * 1024
MCP_INLINE_QCM_MAX_BYTES = 700 * 1024
MCP_QCM_EXPORT_MAX_BYTES = 4 * 1024 * 1024

_DOWNLOAD = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)


async def _owned_upload_bytes(
    db: AsyncSession,
    user: User,
    file_key: str,
    max_bytes: int,
    *,
    filename_suffix: str | None = None,
) -> tuple[bytes, Upload]:
    """Read a bounded object only when a clean upload row proves ownership."""
    row = await db.scalar(
        select(Upload)
        .where(
            Upload.user_id == user.id,
            Upload.final_key == file_key,
            Upload.status == "clean",
        )
        .order_by(Upload.updated_at.desc())
        .limit(1)
    )
    if row is None:
        raise ForbiddenError("File does not belong to you or is not clean")
    if filename_suffix and not (row.filename or "").lower().endswith(filename_suffix):
        raise BadRequestError(f"File must be a {filename_suffix} upload")
    if row.size_bytes is not None and row.size_bytes > max_bytes:
        raise BadRequestError(f"File exceeds the {max_bytes}-byte limit")
    raw = await read_object_bytes(file_key, max_bytes + 1)
    if len(raw) > max_bytes:
        raise BadRequestError(f"File exceeds the {max_bytes}-byte limit")
    return raw, row


def _json_object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BadRequestError("Invalid QCM JSON") from exc
    if not isinstance(value, dict):
        raise BadRequestError("QCM JSON must be an object")
    return value


def _parse_xml(raw: bytes) -> dict[str, Any]:
    try:
        return parse_moodle_xml_service(raw)
    except (ElementTree.ParseError, ValueError, LookupError) as exc:
        raise BadRequestError(f"Invalid XML: {exc}") from exc


async def _stage_payload(
    request: Request,
    db: AsyncSession,
    user: User,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Run the existing QCM staging application logic with explicit limits."""
    await rate_limit_uploads(request, user, db, redis_core.redis_client)
    result = await stage_qcm_route(QCMStageRequest(data=payload), user, db, None)
    return jsonable_encoder(result)


@_tool_errors
async def init_multipart_upload(
    filename: Annotated[str, Field(min_length=1, max_length=255)],
    size: Annotated[int, Field(ge=1)],
    ctx: Context,
    mime_type: Annotated[str, Field(max_length=200)] = "application/octet-stream",
) -> dict[str, Any]:
    """Create an upload and return pre-signed URLs for direct binary PUTs."""
    request = http_request(ctx)
    async with authenticated_db(write=True) as (db, user):
        await rate_limit_uploads(request, user, db, redis_core.redis_client)
        result = await init_multipart_route(
            UploadInitRequest(filename=filename, size=size, mime_type=mime_type),
            user,
            redis_core.redis_client,
            db,
            None,
        )
        return jsonable_encoder(result)


@_tool_errors
async def resume_multipart_upload(
    upload_id: Annotated[str, Field(min_length=1, max_length=128)],
    ctx: Context,
) -> dict[str, Any]:
    """Return fresh part URLs and already uploaded ETags for an owned upload."""
    async with authenticated_db(write=True) as (db, user):
        result = await resume_multipart_route(
            upload_id, user, redis_core.redis_client, db
        )
        return jsonable_encoder(result)


@_tool_errors
async def complete_multipart_upload(
    upload_id: Annotated[str, Field(min_length=1, max_length=128)],
    parts: Annotated[list[S3PartETag], Field(min_length=1, max_length=10_000)],
    ctx: Context,
) -> dict[str, Any]:
    """Complete an owned multipart upload after the client has sent every part."""
    async with authenticated_db(write=True) as (db, user):
        result = await complete_multipart_route(
            PresignedMultipartCompleteRequest(upload_id=upload_id, parts=parts),
            user,
            redis_core.redis_client,
            db,
        )
        return jsonable_encoder(result)


@_tool_errors
async def abort_multipart_upload(
    upload_id: Annotated[str, Field(min_length=1, max_length=128)],
    ctx: Context,
) -> dict[str, str]:
    """Cancel an owned multipart upload and release its lifecycle state."""
    async with authenticated_db(write=True) as (db, user):
        await abort_multipart_route(upload_id, user, redis_core.redis_client, db)
        return {"status": "ok"}


@_tool_errors
async def get_upload_status(
    file_key: Annotated[str, Field(min_length=1, max_length=2_000)],
    ctx: Context,
) -> dict[str, Any]:
    """Poll the authoritative status and final CAS key of an owned upload."""
    async with authenticated_db() as (db, user):
        result = await upload_status_route(
            file_key, user, redis_core.redis_client, db
        )
        return jsonable_encoder(result)


@_tool_errors
async def stage_qcm(
    ctx: Context,
    data: Annotated[dict[str, Any] | None, Field(description="QCM JSON object")] = None,
    file_key: Annotated[
        str | None, Field(min_length=1, max_length=2_000, description="Owned clean upload key")
    ] = None,
) -> dict[str, Any]:
    """Validate and stage QCM JSON inline or from an owned clean upload."""
    if (data is None) == (file_key is None):
        raise BadRequestError("Provide exactly one of data or file_key")
    request = http_request(ctx)
    async with authenticated_db(write=True) as (db, user):
        if file_key is not None:
            raw, _row = await _owned_upload_bytes(db, user, file_key, QCM_MAX_BYTES)
            payload = _json_object(raw)
        else:
            assert data is not None
            payload = data
            try:
                encoded = json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise BadRequestError("QCM data must be JSON serializable") from exc
            if len(encoded) > MCP_INLINE_QCM_MAX_BYTES:
                raise BadRequestError(
                    f"Inline QCM exceeds the {MCP_INLINE_QCM_MAX_BYTES}-byte MCP limit; "
                    "upload it and pass file_key instead"
                )
        return await _stage_payload(request, db, user, payload)


@_tool_errors
async def import_moodle_xml(
    ctx: Context,
    xml: Annotated[
        str | None, Field(description="Moodle XML text for small inline imports")
    ] = None,
    file_key: Annotated[
        str | None, Field(min_length=1, max_length=2_000, description="Owned clean XML upload key")
    ] = None,
) -> dict[str, Any]:
    """Parse Moodle XML and stage the resulting QCM without returning large JSON."""
    if (xml is None) == (file_key is None):
        raise BadRequestError("Provide exactly one of xml or file_key")
    request = http_request(ctx)
    async with authenticated_db(write=True) as (db, user):
        if file_key is not None:
            raw, _row = await _owned_upload_bytes(
                db,
                user,
                file_key,
                MOODLE_XML_MAX_BYTES,
                filename_suffix=".xml",
            )
        else:
            assert xml is not None
            raw = xml.encode("utf-8")
            if not raw:
                raise BadRequestError("Moodle XML must not be empty")
            if len(raw) > MCP_INLINE_XML_MAX_BYTES:
                raise BadRequestError(
                    f"Inline XML exceeds the {MCP_INLINE_XML_MAX_BYTES}-byte MCP limit; "
                    "upload it and pass file_key instead"
                )
        parsed = _parse_xml(raw)
        skipped_questions = int(parsed.pop("skipped_questions", 0) or 0)
        skipped_images = int(parsed.pop("skipped_images", 0) or 0)
        result = await _stage_payload(request, db, user, parsed)
        return {
            **result,
            "skipped_questions": skipped_questions,
            "skipped_images": skipped_images,
        }


@_tool_errors
async def export_moodle_xml(
    material_id: uuid.UUID,
    ctx: Context,
) -> dict[str, Any]:
    """Export a current QCM as bounded Moodle XML text for the client to save."""
    request = http_request(ctx)
    async with authenticated_db() as (db, user):
        await rate_limit_downloads(request, user, db, redis_core.redis_client)
        data = await get_material_with_version(
            db, str(material_id), current_user_id=user.id
        )
        version = data.get("current_version_info")
        if version is None or version.get("file_key") is None:
            raise NotFoundError("No file available for this material")
        if version.get("file_mime_type") != QCM_MIME_TYPE:
            raise BadRequestError("Material is not a QCM")
        raw = await read_object_bytes(str(version["file_key"]), QCM_MAX_BYTES + 1)
        if len(raw) > QCM_MAX_BYTES:
            raise BadRequestError("Stored QCM is too large to export")
        qcm_data = _json_object(raw)
        try:
            xml_bytes = generate_moodle_xml(qcm_data)
        except (ValueError, LookupError) as exc:
            raise BadRequestError(f"Could not export QCM: {exc}") from exc
        if len(xml_bytes) > MCP_QCM_EXPORT_MAX_BYTES:
            raise BadRequestError(
                f"Moodle XML exceeds the {MCP_QCM_EXPORT_MAX_BYTES}-byte MCP response limit"
            )
        title = (data.get("title") or "qcm").strip()
        safe_title = re.sub(r"[^\w\- ]", "", title).strip().replace(" ", "-") or "qcm"
        return {
            "filename": f"{safe_title}.xml",
            "mime_type": "application/xml",
            "content": xml_bytes.decode("utf-8"),
            "size": len(xml_bytes),
        }


@_tool_errors
async def get_qcm_limits(ctx: Context) -> dict[str, Any]:
    """Return QCM structural limits and the additional MCP payload bounds."""
    async with authenticated_db():
        return {
            "max_questions_per_qcm": QCM_MAX_QUESTIONS,
            "max_answers_per_question": QCM_MAX_ANSWERS_PER_QUESTION,
            "max_images_per_qcm": QCM_MAX_IMAGES,
            "max_image_chars": QCM_MAX_IMAGE_CHARS,
            "mcp_inline_xml_max_bytes": MCP_INLINE_XML_MAX_BYTES,
            "mcp_inline_qcm_max_bytes": MCP_INLINE_QCM_MAX_BYTES,
            "mcp_export_max_bytes": MCP_QCM_EXPORT_MAX_BYTES,
        }


@_tool_errors
async def get_material_download_url(
    material_id: uuid.UUID,
    ctx: Context,
) -> dict[str, Any]:
    """Return an expiring URL for the current file, with audit and download budget."""
    request = http_request(ctx)
    async with authenticated_db() as (db, user):
        await rate_limit_downloads(request, user, db, redis_core.redis_client)
        result = await material_download_route(
            material_id=str(material_id),
            request=request,
            user=user,
            db=db,
            _=None,
            redis=redis_core.redis_client,
        )
        return jsonable_encoder(result)


@_tool_errors
async def get_material_version_download_url(
    material_id: uuid.UUID,
    version_number: Annotated[int, Field(ge=1)],
    ctx: Context,
) -> dict[str, Any]:
    """Return an expiring URL for one explicit material version."""
    request = http_request(ctx)
    async with authenticated_db() as (db, user):
        await rate_limit_downloads(request, user, db, redis_core.redis_client)
        result = await version_download_route(
            material_id=str(material_id),
            version_number=version_number,
            request=request,
            user=user,
            db=db,
            _=None,
            redis=redis_core.redis_client,
        )
        return jsonable_encoder(result)


@_tool_errors
async def get_directory_download_urls(
    directory_id: uuid.UUID,
    ctx: Context,
) -> dict[str, Any]:
    """Return signed URLs and relative paths for a bounded directory download.

    The client saves each file locally and can recreate the directory archive;
    binary ZIP data never has to pass through the JSON-RPC transport.
    """
    request = http_request(ctx)
    async with authenticated_db() as (db, user):
        await rate_limit_downloads(request, user, db, redis_core.redis_client)
        try:
            directory_name, entries = await get_directory_download_entries(db, directory_id)
        except ValueError as exc:
            raise BadRequestError(str(exc)) from exc
        if not entries:
            raise BadRequestError("This directory contains no downloadable files.")

        files = []
        for arcname, file_key in entries:
            filename = arcname.rsplit("/", 1)[-1]
            if redis_core.redis_client is not None:
                url = await generate_presigned_get_cached(
                    file_key,
                    redis=redis_core.redis_client,
                    force_download=True,
                    filename=filename,
                )
            else:
                url = await generate_presigned_get(
                    file_key,
                    force_download=True,
                    filename=filename,
                )
            files.append({"path": arcname, "filename": filename, "url": url})
        return {"directory": directory_name, "files": files, "total": len(files)}


@_tool_errors
async def list_material_versions(
    material_id: uuid.UUID,
    ctx: Context,
    page: Annotated[int, Field(ge=1)] = 1,
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """List live material versions, newest first, with an explicit current marker."""
    async with authenticated_db() as (db, user):
        current = await get_material_with_version(
            db, str(material_id), current_user_id=user.id
        )
        current_number = int(current.get("current_version") or 0)
        versions = await get_material_versions(db, str(material_id))
        total = len(versions)
        start = (page - 1) * limit
        items = []
        for version in versions[start : start + limit]:
            item = jsonable_encoder(
                project_material_version(version, public=user.role == UserRole.GUEST)
            )
            item["is_current"] = version.version_number == current_number
            items.append(item)
        return {"items": items, "total": total, "page": page, "limit": limit}


@_tool_errors
async def get_material_version(
    material_id: uuid.UUID,
    version_number: Annotated[int, Field(ge=1)],
    ctx: Context,
) -> dict[str, Any]:
    """Read one explicit material version using the member or guest projection."""
    async with authenticated_db() as (db, user):
        version = await get_material_version_service(db, str(material_id), version_number)
        return jsonable_encoder(
            project_material_version(version, public=user.role == UserRole.GUEST)
        )


@_tool_errors
async def get_material_version_text(
    material_id: uuid.UUID,
    version_number: Annotated[int, Field(ge=1)],
    ctx: Context,
) -> dict[str, Any]:
    """Read bounded text from an explicit version rather than only the current one."""
    async with authenticated_db() as (db, _user):
        version = await get_material_version_service(db, str(material_id), version_number)
        if not version.file_key:
            raise NotFoundError("No file available for this version")
        content, truncated = await read_text_content(version)
        return {
            "version_number": version_number,
            "content": content,
            "truncated": truncated,
        }


@_tool_errors
async def list_material_attachments(
    material_id: uuid.UUID,
    ctx: Context,
    page: Annotated[int, Field(ge=1)] = 1,
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """List direct attachments with their own current-version metadata."""
    async with authenticated_db() as (db, user):
        attachments = await get_material_attachments(
            db, str(material_id), current_user_id=user.id
        )
        total = len(attachments)
        start = (page - 1) * limit
        items = [
            jsonable_encoder(
                project_material_detail(item, public=user.role == UserRole.GUEST)
            )
            for item in attachments[start : start + limit]
        ]
        return {"items": items, "total": total, "page": page, "limit": limit}


def register_document_tools(server: MCPServer) -> None:
    """Register document tools before strict argument schemas are bound."""
    for tool in (
        get_upload_status,
        get_qcm_limits,
        list_material_versions,
        get_material_version,
        get_material_version_text,
        list_material_attachments,
    ):
        server.tool(annotations=_READ_ONLY)(tool)
    for tool in (
        init_multipart_upload,
        resume_multipart_upload,
        complete_multipart_upload,
        stage_qcm,
        import_moodle_xml,
    ):
        server.tool(annotations=_CREATE)(tool)
    server.tool(annotations=_CANCEL)(abort_multipart_upload)
    for tool in (
        get_material_download_url,
        get_material_version_download_url,
        get_directory_download_urls,
        export_moodle_xml,
    ):
        server.tool(annotations=_DOWNLOAD)(tool)
