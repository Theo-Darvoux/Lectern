"""Per-user INTellect authentication for the hosted MCP transport."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.auth.middleware.auth_context import AuthContextMiddleware, get_access_token
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken, TokenVerifier
from pydantic import AnyHttpUrl
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.types import ASGIApp

from app.config import settings
from app.core.common.exceptions import ForbiddenError, UnauthorizedError
from app.dependencies.auth import (
    ensure_guest_write_allowed,
    ensure_pr_access,
    ensure_user_onboarded,
)
from app.mcp.oauth import MCP_SCOPE, verify_mcp_access_token
from app.mcp.runtime import db_session
from app.models.user import User, UserRole
from app.services.user import get_user_by_id


class IntellectTokenVerifier(TokenVerifier):
    """Validate legacy INTellect JWTs and dedicated MCP OAuth tokens."""

    async def verify_token(self, token: str) -> AccessToken | None:
        return await verify_mcp_access_token(token)


def require_authentication(app: ASGIApp) -> ASGIApp:
    """Require a bearer token and expose it through the SDK's request context."""
    oauth_enabled = settings.mcp_oauth_enabled
    required = RequireAuthMiddleware(
        app,
        required_scopes=[MCP_SCOPE] if oauth_enabled else [],
        resource_metadata_url=(
            AnyHttpUrl(settings.mcp_oauth_resource_metadata_url) if oauth_enabled else None
        ),
        scopes_supported=[MCP_SCOPE] if oauth_enabled else None,
    )
    contextual = AuthContextMiddleware(required)
    return AuthenticationMiddleware(
        contextual,
        backend=BearerAuthBackend(IntellectTokenVerifier()),
    )


async def require_mcp_user(
    db: AsyncSession,
    *,
    write: bool = False,
    pull_request: bool = False,
) -> User:
    """Load the caller in the tool's DB session and enforce transport-neutral RBAC."""
    access_token = get_access_token()
    if access_token is None or not access_token.subject:
        raise UnauthorizedError()

    user = await get_user_by_id(db, access_token.subject)
    if user is None:
        raise UnauthorizedError("User not found")
    if user.role == UserRole.PENDING:
        raise ForbiddenError("Account pending admin approval", code="USER_PENDING")
    if user.role == UserRole.GUEST and not settings.guest_access_enabled:
        raise UnauthorizedError("Guest access is disabled", code="GUEST_ACCESS_DISABLED")

    # Creation matches POST /api/pull-requests: guest write denial precedes the
    # PR-area restriction. Read tools use pull_request=True on their own.
    if write:
        ensure_guest_write_allowed(user)
        ensure_user_onboarded(user)
    if pull_request:
        ensure_pr_access(user)
    return user


@asynccontextmanager
async def authenticated_db(
    *,
    write: bool = False,
    pull_request: bool = False,
) -> AsyncIterator[tuple[AsyncSession, User]]:
    """Provide one managed transaction and its authenticated, attached user."""
    async with db_session() as db:
        user = await require_mcp_user(db, write=write, pull_request=pull_request)
        yield db, user
