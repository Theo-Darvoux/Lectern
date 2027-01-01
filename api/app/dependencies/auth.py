from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import ForbiddenError, UnauthorizedError
from app.core.database.database import get_db
from app.core.database.redis import RedisClient, get_redis
from app.core.security.security import BROWSER_READ_COOKIE, decode_token
from app.models.user import MODERATOR_ROLES, User, UserRole
from app.services.auth import (
    is_session_revoked,
    is_token_blacklisted,
    token_matches_auth_generation,
)
from app.services.user import get_user_by_id

security = HTTPBearer(auto_error=False)

# HTTP methods that never mutate state.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# What an account may still do before it has given its consent: give it, sign out, or leave.
_ALLOWED_BEFORE_ONBOARDING = frozenset(
    {
        ("POST", "/api/users/me/onboard"),
        ("POST", "/api/auth/logout"),
        ("DELETE", "/api/users/me"),
    }
)


def ensure_guest_write_allowed(user: User) -> None:
    """Reject a state change from a guest, regardless of the HTTP transport."""
    if user.role == UserRole.GUEST:
        raise ForbiddenError("Guests have read-only access", code="GUEST_READ_ONLY")


def ensure_user_onboarded(user: User) -> None:
    """Reject a state change until the account has given its consent."""
    if not user.onboarded:
        raise ForbiddenError("Onboarding required", code="ONBOARDING_REQUIRED")


def ensure_pr_access(user: User, message: str = "Guests cannot access this resource") -> None:
    """Apply the PR area's guest restriction outside FastAPI dependencies too."""
    if user.role == UserRole.GUEST:
        raise ForbiddenError(message, code="GUEST_FORBIDDEN")


async def _validate_token_payload(
    payload: dict,  # type: ignore[type-arg]
    db: AsyncSession,
    redis: RedisClient,
    *,
    expected_type: str,
    check_jti_blacklist: bool = True,
) -> User:
    if payload.get("type") != expected_type:
        raise UnauthorizedError("Invalid token type")

    jti = payload.get("jti")
    if check_jti_blacklist and jti and await is_token_blacklisted(redis, jti):
        raise UnauthorizedError("Token has been revoked")

    session_id = payload.get("sid")
    if not isinstance(session_id, str) or not session_id:
        raise UnauthorizedError("Legacy session requires reauthentication")
    if await is_session_revoked(redis, session_id):
        raise UnauthorizedError("Session has been revoked")

    user_id = payload.get("sub")
    if not user_id:
        raise UnauthorizedError("Invalid token payload")

    user = await get_user_by_id(db, user_id)
    if not user:
        raise UnauthorizedError("User not found")
    if not token_matches_auth_generation(payload, user):
        raise UnauthorizedError("Credentials require reauthentication")
    if user.role == UserRole.GUEST and not settings.guest_access_enabled:
        raise UnauthorizedError("Guest access is disabled", code="GUEST_ACCESS_DISABLED")
    if user.role == UserRole.PENDING:
        raise ForbiddenError("Account pending admin approval", code="USER_PENDING")
    return user


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[RedisClient, Depends(get_redis)],
) -> User:
    if not credentials:
        raise UnauthorizedError()

    try:
        payload = decode_token(credentials.credentials, expected_type="access")
    except InvalidTokenError:
        raise UnauthorizedError("Invalid token")

    user = await _validate_token_payload(payload, db, redis, expected_type="access")

    # Central read-only enforcement for guests: every authenticated endpoint
    # funnels through this dependency, so blocking unsafe methods here makes the
    # whole API read-only for guests in one place. Logout is exempt so a guest
    # can still end its own session.
    if (
        user.role == UserRole.GUEST
        and request.method not in _SAFE_METHODS
        and not request.url.path.rstrip("/").endswith("/auth/logout")
    ):
        ensure_guest_write_allowed(user)

    # Same idea for consent: nothing is stored for an account that has not given it.
    if (
        not user.onboarded
        and request.method not in _SAFE_METHODS
        and (request.method, request.url.path.rstrip("/")) not in _ALLOWED_BEFORE_ONBOARDING
    ):
        ensure_user_onboarded(user)

    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_role(*roles: UserRole, message: str = "Insufficient permissions"):  # type: ignore[no-untyped-def]
    async def check_role(user: CurrentUser) -> User:
        if user.role not in roles:
            raise ForbiddenError(message)
        return user

    return check_role


def require_moderator():  # type: ignore[no-untyped-def]
    return require_role(*MODERATOR_ROLES)


def require_not_guest(message: str = "Guests cannot access this resource"):  # type: ignore[no-untyped-def]
    """Reject guests entirely — used for areas guests may not even read (e.g. PRs)."""

    async def check_not_guest(user: CurrentUser) -> User:
        ensure_pr_access(user, message)
        return user

    return check_not_guest


async def get_read_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[RedisClient, Depends(get_redis)],
) -> User:
    """Authenticate an explicitly read-only route.

    API clients may use a normal Authorization bearer. Browser-native surfaces
    that cannot set headers (EventSource, media elements, plain download links)
    use a separate HttpOnly cookie whose JWT type is ``browser_read``.
    """
    if request.method not in _SAFE_METHODS:
        raise ForbiddenError("Read-only authentication cannot authorize state changes")

    if credentials is not None:
        try:
            payload = decode_token(credentials.credentials, expected_type="access")
        except InvalidTokenError:
            raise UnauthorizedError("Invalid token")
        return await _validate_token_payload(payload, db, redis, expected_type="access")

    token = request.cookies.get(BROWSER_READ_COOKIE)
    if not token:
        raise UnauthorizedError("Browser read credential required")
    try:
        payload = decode_token(token, expected_type="browser_read")
    except InvalidTokenError:
        raise UnauthorizedError("Invalid browser read credential")
    return await _validate_token_payload(payload, db, redis, expected_type="browser_read")


ReadUser = Annotated[User, Depends(get_read_user)]


async def get_sse_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[RedisClient, Depends(get_redis)],
) -> User:
    """SSE uses the same restricted read authentication as other browser-native GETs."""
    return await get_read_user(request, credentials, db, redis)


SSEUser = Annotated[User, Depends(get_sse_user)]
