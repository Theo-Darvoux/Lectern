"""Authenticated request budgets for the hosted MCP transport."""

import logging

from mcp.server.auth.middleware.auth_context import get_access_token
from redis.exceptions import RedisError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import settings
from app.core.database import redis as redis_core

logger = logging.getLogger(__name__)


class MCPRateLimitMiddleware:
    """Consume per-account and per-source budgets before reading an MCP body."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        access_token = get_access_token()
        subject = access_token.subject if access_token and access_token.subject else "anonymous"
        source = request.client.host if request.client else "unknown"
        user_key = f"ratelimit:mcp:user:{subject}:min"
        source_key = f"ratelimit:mcp:source:{source}:min"
        user_limit = 300 if settings.is_dev else 120
        source_limit = 1000 if settings.is_dev else 600

        try:
            async with redis_core.redis_client.pipeline(transaction=True) as pipe:
                for key in (user_key, source_key):
                    await pipe.incr(key)
                    await pipe.expire(key, 60, nx=True)
                results = await pipe.execute()
            user_count = int(results[0])
            source_count = int(results[2])
        except (RedisError, OSError, TypeError, ValueError, IndexError):
            logger.exception("MCP rate limiter unavailable; rejecting request")
            response = JSONResponse(
                status_code=503,
                content={"detail": "MCP rate limiter unavailable"},
                headers={"Retry-After": "5"},
            )
            await response(scope, receive, send)
            return

        if user_count > user_limit or source_count > source_limit:
            response = JSONResponse(
                status_code=429,
                content={"detail": "Too many MCP requests"},
                headers={"Retry-After": "60"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
