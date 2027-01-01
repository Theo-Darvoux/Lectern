"""Per-user INTellect authentication for the hosted MCP transport."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from jwt import InvalidTokenError
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware, get_access_token
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken, TokenVerifier
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.types import ASGIApp

from app.config import settings
from app.core.common.exceptions import AppError, ForbiddenError, UnauthorizedError
from app.core.database import database as database_core
from app.core.database import redis as redis_core
from app.core.security.security import decode_token
from app.dependencies.auth import (
    _validate_token_payload,
    ensure_guest_write_allowed,
    ensure_pr_access,
    ensure_user_onboarded,
)
from app.mcp.runtime import db_session
from app.models.user import User, UserRole
from app.services.user import get_user_by_id

logger = logging.getLogger(__name__)


class IntellectTokenVerifier(TokenVerifier):
    """Validate the same access JWTs as the HTTP API, never a shared MCP token."""

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            payload = decode_token(token, expected_type="access")
            async with database_core.async_session_factory() as db:
                # Keep token type, JTI, session, user, generation, guest and pending
                # checks identical to get_current_user/get_read_user.
                user = await _validate_token_payload(
                    payload,
                    db,
                    redis_core.redis_client,
                    expected_type="access",
                )
        except InvalidTokenError:
            return None
        except AppError as exc:
            logger.info("MCP access token rejected (%s)", exc.code or exc.status_code)
            return None

        expires_at = payload.get("exp")
        return AccessToken(
            token=token,
            client_id=f"intellect-user:{user.id}",
            scopes=[],
            subject=str(user.id),
            expires_at=int(expires_at) if isinstance(expires_at, (int, float)) else None,
            claims={"sid": payload.get("sid"), "role": user.role.value},
        )


def require_authentication(app: ASGIApp) -> ASGIApp:
    """Require a bearer token and expose it through the SDK's request context."""
    required = RequireAuthMiddleware(app, required_scopes=[], resource_metadata_url=None)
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
