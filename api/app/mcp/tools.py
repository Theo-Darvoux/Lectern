"""Tool and resource catalog exposed by the hosted INTellect MCP server."""

import uuid
from collections.abc import Callable
from functools import wraps
from typing import Annotated, Any, Literal, cast

from fastapi import HTTPException
from fastapi import Request as FastAPIRequest
from fastapi.encoders import jsonable_encoder
from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.common.exceptions import AppError, BadRequestError, NotFoundError
from app.core.database import redis as redis_core
from app.dependencies.rate_limit import rate_limit_search
from app.mcp.auth import authenticated_db
from app.mcp.runtime import http_request
from app.models.pull_request import PullRequest
from app.models.user import User, UserRole
from app.schemas.directory import (
    BrowseMaterial,
    DirectoryBreadcrumb,
    project_browse_listing,
    project_browse_material_detail,
)
from app.schemas.material import project_material_detail
from app.schemas.pull_request import (
    MAX_PR_DESCRIPTION_LENGTH,
    Operation,
    PROperationFilter,
    PRSort,
    PullRequestCreate,
)
from app.services.directory import get_root_directories, resolve_browse_path
from app.services.material import get_material_file_info, get_material_with_version
from app.services.material_text import read_text_content
from app.services.pr import (
    cancel_pr_service,
    create_pull_request_service,
    get_pr_diff_service,
    get_pr_preview_service,
    list_prs_service,
)
from app.services.pr_visibility import project_pr_for_viewer
from app.services.search import SEARCH_MAX_PAGE, perform_search, validate_search_filters

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_CREATE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
_CANCEL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)


def _validation_detail(exc: ValidationError) -> str:
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'arguments'}: {error['msg']}"
        for error in errors
    )


def _tool_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn expected domain failures into model-readable tool errors."""

    @wraps(fn)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except (ToolError, ResourceError):
            raise
        except HTTPException as exc:
            raise ToolError(str(exc.detail)) from exc
        except ValidationError as exc:
            raise ToolError(f"Invalid arguments: {_validation_detail(exc)}") from exc
        except AppError as exc:
            raise ToolError(exc.detail) from exc

    return wrapped


def _resource_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn expected domain failures into anticipated resource errors."""

    @wraps(fn)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ResourceError:
            raise
        except ValidationError as exc:
            raise ResourceError(f"Invalid arguments: {_validation_detail(exc)}") from exc
        except AppError as exc:
            raise ResourceError(exc.detail) from exc

    return wrapped


async def _material_detail(
    db: AsyncSession,
    user: User,
    material_id: uuid.UUID,
) -> Any:
    data = await get_material_with_version(
        db,
        str(material_id),
        current_user_id=user.id,
    )
    return project_material_detail(data, public=user.role == UserRole.GUEST)


async def _material_text(db: AsyncSession, material_id: uuid.UUID) -> dict[str, Any]:
    try:
        version = await get_material_file_info(db, str(material_id))
    except NotFoundError:
        raise NotFoundError("No file available") from None
    if not version.file_key:
        raise NotFoundError("No file available")
    content, truncated = await read_text_content(version)
    return {"content": content, "truncated": truncated}


@_tool_errors
async def search(
    query: Annotated[str, Field(min_length=1, max_length=200)],
    ctx: Context,
    page: Annotated[int, Field(ge=1, le=SEARCH_MAX_PAGE)] = 1,
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
    directory_id: uuid.UUID | None = None,
    kind: Literal["material", "directory"] | None = None,
    material_type: Annotated[str | None, Field(max_length=50)] = None,
    directory_type: Annotated[str | None, Field(max_length=50)] = None,
    recursive: bool = False,
) -> dict[str, Any]:
    """Search materials and directories with the authenticated user's visibility."""
    validate_search_filters(
        type_filter=None,
        kind_filter=kind,
        material_type_filter=material_type,
        directory_type_filter=directory_type,
        status_filter=None,
    )
    request = cast(FastAPIRequest, http_request(ctx))
    async with authenticated_db() as (db, user):
        await rate_limit_search(request=request, user=user, redis=redis_core.redis_client)
        return await perform_search(
            db,
            query,
            page=page,
            limit=limit,
            current_user_id=user.id,
            directory_id=directory_id,
            kind_filter=kind,
            material_type_filter=material_type,
            directory_type_filter=directory_type,
            recursive=recursive,
        )


@_tool_errors
async def browse(
    ctx: Context,
    path: Annotated[str, Field(max_length=500)] = "",
) -> dict[str, Any]:
    """Browse the root or resolve a slash-separated directory/material path."""
    if len(path.encode("utf-8")) > 500 or "\x00" in path:
        raise BadRequestError("path must contain at most 500 UTF-8 bytes and no null characters")
    if any(segment in {".", ".."} for segment in path.split("/")):
        raise BadRequestError("Path contains an invalid segment")

    async with authenticated_db() as (db, user):
        public = user.role == UserRole.GUEST
        if not path.strip("/"):
            root_result = await get_root_directories(db, current_user_id=user.id)
            return jsonable_encoder(project_browse_listing(None, root_result, [], public=public))

        resolved = await resolve_browse_path(db, path, current_user_id=user.id)
        breadcrumbs = resolved.pop("_breadcrumbs", None) or []
        if resolved["type"] == "material":
            return jsonable_encoder(
                BrowseMaterial(
                    material=project_browse_material_detail(
                        resolved["material"],
                        public=public,
                    ),
                    breadcrumbs=[DirectoryBreadcrumb(**item) for item in breadcrumbs],
                )
            )
        return jsonable_encoder(
            project_browse_listing(
                resolved.get("directory"),
                resolved,
                breadcrumbs,
                public=public,
            )
        )


@_tool_errors
async def get_material(material_id: uuid.UUID, ctx: Context) -> dict[str, Any]:
    """Read one material's current metadata and version information."""
    async with authenticated_db() as (db, user):
        return jsonable_encoder(await _material_detail(db, user, material_id))


@_tool_errors
async def get_material_text(material_id: uuid.UUID, ctx: Context) -> dict[str, Any]:
    """Read bounded UTF-8 text and whether the source exceeded the 10 MiB limit."""
    async with authenticated_db() as (db, _user):
        return await _material_text(db, material_id)


@_tool_errors
async def create_pull_request(
    title: Annotated[str, Field(min_length=3, max_length=300)],
    operations: list[Operation],
    ctx: Context,
    description: Annotated[str | None, Field(max_length=MAX_PR_DESCRIPTION_LENGTH)] = None,
    is_anonymous: bool = False,
) -> dict[str, Any]:
    """Submit any supported PR operation batch without applying or auto-approving it."""
    data = PullRequestCreate.model_validate(
        {
            "title": title,
            "description": description,
            "operations": [operation.model_dump(mode="json") for operation in operations],
            "is_anonymous": is_anonymous,
        }
    )
    async with authenticated_db(write=True, pull_request=True) as (db, user):
        pr = await create_pull_request_service(
            db,
            data,
            user,
            redis=redis_core.redis_client,
            allow_auto_approve=False,
        )
        return jsonable_encoder(project_pr_for_viewer(pr, user))


@_tool_errors
async def list_pull_requests(
    ctx: Context,
    status: Annotated[str | None, Field(max_length=50)] = None,
    type: Annotated[str | None, Field(max_length=50)] = None,
    author_id: uuid.UUID | None = None,
    search: Annotated[str | None, Field(max_length=200)] = None,
    op_type: PROperationFilter | None = None,
    sort: PRSort = "newest",
    page: Annotated[int, Field(ge=1)] = 1,
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """List and filter pull requests visible to the authenticated user."""
    async with authenticated_db(pull_request=True) as (db, user):
        prs, total = await list_prs_service(
            db,
            status,
            type,
            author_id,
            page,
            limit,
            viewer=user,
            search=search,
            op_type=op_type,
            sort=sort,
        )
        return {
            "items": [jsonable_encoder(project_pr_for_viewer(pr, user)) for pr in prs],
            "total": total,
            "page": page,
            "limit": limit,
        }


@_tool_errors
async def get_pull_request(pr_id: uuid.UUID, ctx: Context) -> dict[str, Any]:
    """Get one pull request with anonymous-authorship projection applied."""
    async with authenticated_db(pull_request=True) as (db, user):
        pr = await db.scalar(
            select(PullRequest)
            .options(joinedload(PullRequest.author))
            .where(PullRequest.id == pr_id)
        )
        if pr is None:
            raise NotFoundError("Pull request not found")
        return jsonable_encoder(project_pr_for_viewer(pr, user))


@_tool_errors
async def get_pull_request_diff(pr_id: uuid.UUID, ctx: Context) -> dict[str, Any]:
    """Get the existing summary of files changed by a pull request."""
    async with authenticated_db(pull_request=True) as (db, _user):
        return await get_pr_diff_service(db, pr_id)


@_tool_errors
async def get_pull_request_preview(
    pr_id: uuid.UUID,
    ctx: Context,
    op_index: Annotated[int, Field(ge=0)] = 0,
    applied: bool = False,
) -> dict[str, Any]:
    """Get an authorized presigned preview for one operation's file."""
    async with authenticated_db(pull_request=True) as (db, user):
        return await get_pr_preview_service(db, pr_id, op_index, user, applied=applied)


@_tool_errors
async def cancel_pull_request(pr_id: uuid.UUID, ctx: Context) -> dict[str, str]:
    """Cancel an open pull request only when the caller is its author."""
    async with authenticated_db(write=True, pull_request=True) as (db, user):
        await cancel_pr_service(db, pr_id, user)
        return {"status": "ok"}


@_resource_errors
async def material_resource(material_id: uuid.UUID, ctx: Context) -> dict[str, Any]:
    """Resource representation of one material's metadata."""
    async with authenticated_db() as (db, user):
        return jsonable_encoder(await _material_detail(db, user, material_id))


@_resource_errors
async def material_text_resource(material_id: uuid.UUID, ctx: Context) -> dict[str, Any]:
    """Resource representation of one material's bounded text."""
    async with authenticated_db() as (db, _user):
        return await _material_text(db, material_id)


def register_tools(server: MCPServer) -> None:
    """Register the complete catalog; review transitions are deliberately absent."""
    for tool in (search, browse, get_material, get_material_text):
        server.tool(annotations=_READ_ONLY)(tool)
    server.tool(annotations=_CREATE)(create_pull_request)
    for tool in (
        list_pull_requests,
        get_pull_request,
        get_pull_request_diff,
        get_pull_request_preview,
    ):
        server.tool(annotations=_READ_ONLY)(tool)
    server.tool(annotations=_CANCEL)(cancel_pull_request)

    server.resource(
        "intellect://materials/{material_id}",
        name="material_metadata",
        mime_type="application/json",
    )(material_resource)
    server.resource(
        "intellect://materials/{material_id}/text",
        name="material_text",
        mime_type="application/json",
    )(material_text_resource)
