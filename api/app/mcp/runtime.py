"""Request and transaction helpers shared by MCP tools and resources."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.core.database.database import get_db


@asynccontextmanager
async def db_session() -> AsyncIterator[AsyncSession]:
    """Use the API's exact commit, rollback and post-commit transaction boundary."""
    async with asynccontextmanager(get_db)() as db:
        yield db


def http_request(ctx: Context) -> Request:
    """Return the HTTP request that carried the current MCP message."""
    request = ctx.request_context.request
    if not isinstance(request, Request):
        raise ToolError("This tool requires the hosted HTTP transport")
    return request
