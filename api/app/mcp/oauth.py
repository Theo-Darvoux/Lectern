"""OAuth 2.0 authorization-code flow for the hosted INTellect MCP server."""

from __future__ import annotations

import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from uuid import uuid4

import jwt
from jwt import InvalidTokenError
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import BaseModel, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import AppError, BadRequestError, UnauthorizedError
from app.core.database import database as database_core
from app.core.database import redis as redis_core
from app.core.database.redis import RedisClient
from app.core.security.security import ALGORITHM
from app.dependencies.auth import _validate_token_payload
from app.models.user import User
from app.services.auth import (
    blacklist_token,
    consume_token_once,
    is_session_revoked,
    revoke_session,
)

MCP_SCOPE = "mcp"
OAUTH_ACCESS_TOKEN_TYPE = "mcp_oauth_access"
OAUTH_REFRESH_TOKEN_TYPE = "mcp_oauth_refresh"

_AUTHORIZATION_CODE_TTL_SECONDS = 300
TRANSACTION_TTL_SECONDS = 600
_MAX_CLIENT_RECORD_BYTES = 4096
_MAX_TRANSACTION_RECORD_BYTES = 4096
_ROTATION_RESULT_TTL_SECONDS = 30
_REFRESH_LOCK_TIMEOUT_SECONDS = 30
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_S256_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")


class IntellectAccessToken(AccessToken):
    """Verified MCP token with the grant metadata needed for revocation."""

    jti: str
    grant_id: str | None = None
    grant_expires_at: float | None = None


class IntellectRefreshToken(RefreshToken):
    """OAuth refresh token with its INTellect session and grant binding."""

    jti: str
    grant_id: str
    grant_expires_at: float


class IntellectAuthorizationCode(AuthorizationCode):
    """Short-lived code bound to both the OAuth client and INTellect session."""

    session_id: str
    auth_generation: int
    grant_id: str
    grant_expires_at: float


class PendingAuthorization(BaseModel):
    """Browser transaction created by the SDK authorization endpoint."""

    client_id: str
    params: AuthorizationParams
    expires_at: float

    @model_validator(mode="before")
    @classmethod
    def _accept_client_shaped_record(cls, value: Any) -> Any:
        if not isinstance(value, dict) or "client" not in value:
            return value
        data = dict(value)
        legacy_client = data.pop("client")
        if "client_id" not in data:
            if isinstance(legacy_client, dict):
                data["client_id"] = legacy_client.get("client_id")
            else:
                data["client_id"] = getattr(legacy_client, "client_id", None)
        return data


def _client_key(client_id: str) -> str:
    return f"mcp:oauth:client:{client_id}"


def _transaction_key(transaction_id: str) -> str:
    return f"mcp:oauth:transaction:{transaction_id}"


def _code_key(code: str) -> str:
    return f"mcp:oauth:code:{code}"


def _rotation_key(jti: str) -> str:
    return f"mcp:oauth:rotation:{jti}"


def _refresh_lock_key(grant_id: str) -> str:
    return f"mcp:oauth:refresh-lock:{grant_id}"


def _grant_session_id(grant_id: str) -> str:
    return f"mcp_oauth:{grant_id}"


def _client_ttl_seconds() -> int:
    """Keep active client metadata at least as long as any credential it can mint."""
    credential_lifetime = max(
        settings.mcp_oauth_refresh_token_expire_seconds,
        settings.jwt_refresh_token_expire_days * 24 * 3600,
    )
    return credential_lifetime + TRANSACTION_TTL_SECONDS + _AUTHORIZATION_CODE_TTL_SECONDS


def _requested_resource(resource: Any) -> Any:
    return settings.mcp_resource_url if resource is None else resource


def resource_matches(resource: Any) -> bool:
    return isinstance(resource, str) and resource.rstrip("/") == settings.mcp_resource_url.rstrip("/")


def _redirect_uri_allowed(uri: Any) -> bool:
    parsed = urlparse(str(uri))
    if parsed.fragment or parsed.username or parsed.password or not parsed.hostname:
        return False
    # The server alone controls this authorization-response parameter.
    if any(key == "iss" for key, _value in parse_qsl(parsed.query, keep_blank_values=True)):
        return False
    if parsed.scheme == "https":
        return True
    if parsed.scheme != "http":
        return False
    hostname = parsed.hostname
    return hostname in _LOOPBACK_HOSTS


def _authorization_redirect(redirect_uri: str, **params: Any) -> str:
    """Return a callback URL with exactly one server-controlled ``iss`` value."""
    parsed = urlparse(redirect_uri)
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key != "iss"
    ]
    clean_uri = urlunparse(parsed._replace(query=urlencode(query)))
    return construct_redirect_uri(clean_uri, **params)


def _timestamp(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    return None


def _oauth_payload_valid(payload: dict[str, Any], *, client_id: str | None = None) -> bool:
    if payload.get("iss") != settings.mcp_oauth_issuer_url:
        return False
    if not resource_matches(payload.get("aud")):
        return False
    if client_id is not None and payload.get("client_id") != client_id:
        return False
    if not isinstance(payload.get("client_id"), str) or not payload["client_id"]:
        return False
    if MCP_SCOPE not in str(payload.get("scope", "")).split():
        return False
    if not isinstance(payload.get("grant"), str) or not payload["grant"]:
        return False
    if not isinstance(payload.get("sid"), str) or not payload["sid"]:
        return False
    if not isinstance(payload.get("sub"), str) or not payload["sub"]:
        return False
    if not isinstance(payload.get("jti"), str) or not payload["jti"]:
        return False
    if _timestamp(payload.get("exp")) is None:
        return False
    generation = payload.get("gen")
    if not isinstance(generation, int) or isinstance(generation, bool):
        return False
    grant_expires_at = payload.get("grant_exp")
    return isinstance(grant_expires_at, (int, float)) and not isinstance(grant_expires_at, bool)


def _decode_mcp_token(token: str, expected_type: str | None = None) -> dict[str, Any]:
    """Verify signature/expiry, leaving audience checks to the token-type policy."""
    payload = jwt.decode(
        token,
        settings.secret_key.get_secret_value(),
        algorithms=[ALGORITHM],
        options={"verify_aud": False},
    )
    if expected_type is not None and payload.get("type") != expected_type:
        raise InvalidTokenError(
            f"Invalid token type: expected {expected_type!r}, got {payload.get('type')!r}"
        )
    return payload


def _encode_token(payload: dict[str, Any]) -> str:
    return jwt.encode(
        payload,
        settings.secret_key.get_secret_value(),
        algorithm=ALGORITHM,
    )


def _issue_token_pair(
    *,
    user_id: str,
    session_id: str,
    auth_generation: int,
    client_id: str,
    scopes: list[str],
    resource: str,
    grant_id: str,
    grant_expires_at: float,
    include_refresh: bool,
) -> tuple[OAuthToken, dict[str, Any]]:
    now = int(time.time())
    access_expires_at = min(
        now + settings.mcp_oauth_access_token_expire_seconds,
        int(grant_expires_at),
    )
    refresh_expires_at = min(
        now + settings.mcp_oauth_refresh_token_expire_seconds,
        int(grant_expires_at),
    )
    if access_expires_at <= now or (include_refresh and refresh_expires_at <= now):
        raise TokenError(error="invalid_grant", error_description="Authorization grant has expired")

    common = {
        "sub": user_id,
        "iss": settings.mcp_oauth_issuer_url,
        "aud": resource,
        "sid": session_id,
        "gen": auth_generation,
        "client_id": client_id,
        "scope": " ".join(scopes),
        "grant": grant_id,
        "grant_exp": grant_expires_at,
        "iat": now,
    }
    access_payload = {
        **common,
        "jti": str(uuid4()),
        "type": OAUTH_ACCESS_TOKEN_TYPE,
        "exp": access_expires_at,
    }
    refresh_token: str | None = None
    if include_refresh:
        refresh_payload = {
            **common,
            "jti": str(uuid4()),
            "type": OAUTH_REFRESH_TOKEN_TYPE,
            "exp": refresh_expires_at,
        }
        refresh_token = _encode_token(refresh_payload)

    return (
        OAuthToken(
            access_token=_encode_token(access_payload),
            expires_in=access_expires_at - now,
            scope=" ".join(scopes),
            refresh_token=refresh_token,
        ),
        access_payload,
    )


async def verify_mcp_access_token(token: str) -> AccessToken | None:
    """Verify either a legacy INTellect JWT or a dedicated MCP OAuth token."""
    try:
        payload = _decode_mcp_token(token)
    except InvalidTokenError:
        return None

    token_type = payload.get("type")
    redis = redis_core.redis_client
    if token_type == "access":
        expected_type = "access"
        scopes = [MCP_SCOPE]
        client_id = ""
        resource = None
        grant_id = None
        grant_expires_at = None
    elif token_type == OAUTH_ACCESS_TOKEN_TYPE and settings.mcp_oauth_enabled:
        if not _oauth_payload_valid(payload):
            return None
        grant_id = str(payload["grant"])
        if await is_session_revoked(redis, _grant_session_id(grant_id)):
            return None
        expected_type = OAUTH_ACCESS_TOKEN_TYPE
        scopes = str(payload.get("scope", "")).split()
        client_id = str(payload["client_id"])
        resource = str(payload["aud"])
        grant_expires_at = float(payload["grant_exp"])
    else:
        return None

    try:
        async with database_core.async_session_factory() as db:
            user = await _validate_token_payload(
                payload,
                db,
                redis,
                expected_type=expected_type,
            )
    except (InvalidTokenError, AppError, ValueError, TypeError):
        return None

    if not client_id:
        client_id = f"intellect-user:{user.id}"
    expires_at = _timestamp(payload.get("exp"))
    return IntellectAccessToken(
        token=token,
        client_id=client_id,
        scopes=scopes,
        subject=str(user.id),
        expires_at=expires_at,
        resource=resource,
        claims={
            "sid": payload.get("sid"),
            "role": user.role.value,
            "iss": payload.get("iss"),
            "grant": grant_id,
        },
        jti=str(payload.get("jti") or ""),
        grant_id=grant_id,
        grant_expires_at=grant_expires_at,
    )


class IntellectOAuthProvider(
    OAuthAuthorizationServerProvider[
        IntellectAuthorizationCode,
        IntellectRefreshToken,
        IntellectAccessToken,
    ]
):
    """Redis-backed OAuth provider using INTellect accounts and sessions."""

    @property
    def redis(self) -> RedisClient:
        # Resolve the global on every call so workers and test overrides behave alike.
        return redis_core.redis_client

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = await self.redis.get(_client_key(client_id))
        if not raw:
            return None
        try:
            return OAuthClientInformationFull.model_validate_json(raw)
        except ValidationError:
            return None

    async def _renew_client(self, client: OAuthClientInformationFull) -> None:
        await self.redis.setex(
            _client_key(client.client_id),
            _client_ttl_seconds(),
            client.model_dump_json(),
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if client_info.token_endpoint_auth_method != "none" or client_info.client_secret:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="Only public clients using PKCE without a client secret are supported",
            )
        if not client_info.redirect_uris or any(
            not _redirect_uri_allowed(uri) for uri in client_info.redirect_uris
        ):
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="Redirect URIs must use HTTPS or an HTTP loopback address",
            )
        if "authorization_code" not in client_info.grant_types or any(
            grant not in {"authorization_code", "refresh_token"}
            for grant in client_info.grant_types
        ):
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="Only authorization_code and refresh_token grants are supported",
            )
        scopes = set((client_info.scope or MCP_SCOPE).split())
        if scopes != {MCP_SCOPE}:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description=f"Only the {MCP_SCOPE!r} scope is supported",
            )
        client_info.scope = MCP_SCOPE
        serialized = client_info.model_dump_json()
        if len(serialized.encode("utf-8")) > _MAX_CLIENT_RECORD_BYTES:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description=(
                    f"Client metadata must not exceed {_MAX_CLIENT_RECORD_BYTES} bytes"
                ),
            )
        await self._renew_client(client_info)

    async def authorize(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        if not _S256_CHALLENGE.fullmatch(params.code_challenge):
            raise AuthorizeError(
                error="invalid_request",
                error_description="code_challenge must be a base64url-encoded SHA-256 challenge",
            )
        scopes = params.scopes or [MCP_SCOPE]
        if set(scopes) != {MCP_SCOPE}:
            raise AuthorizeError(
                error="invalid_scope",
                error_description=f"Only the {MCP_SCOPE!r} scope is supported",
            )
        resource = _requested_resource(params.resource)
        if not resource_matches(resource):
            raise AuthorizeError(
                error="invalid_target",
                error_description="The requested resource is not this MCP server",
            )

        transaction_id = secrets.token_urlsafe(32)
        pending = PendingAuthorization(
            client_id=client.client_id,
            params=params.model_copy(
                update={"scopes": scopes, "resource": resource},
            ),
            expires_at=time.time() + TRANSACTION_TTL_SECONDS,
        )
        serialized = pending.model_dump_json()
        if len(serialized.encode("utf-8")) > _MAX_TRANSACTION_RECORD_BYTES:
            raise AuthorizeError(
                error="invalid_request",
                error_description=(
                    f"Authorization request must not exceed {_MAX_TRANSACTION_RECORD_BYTES} bytes"
                ),
            )
        await self.redis.setex(
            _transaction_key(transaction_id),
            TRANSACTION_TTL_SECONDS,
            serialized,
        )
        return construct_redirect_uri(
            settings.mcp_oauth_consent_url,
            transaction=transaction_id,
        )

    async def get_pending_authorization(
        self,
        transaction_id: str,
    ) -> PendingAuthorization | None:
        raw = await self.redis.get(_transaction_key(transaction_id))
        if not raw:
            return None
        try:
            pending = PendingAuthorization.model_validate_json(raw)
        except ValidationError:
            return None
        if pending.expires_at <= time.time():
            return None
        return pending

    async def complete_authorization(
        self,
        transaction_id: str,
        *,
        user: User,
        access_payload: dict[str, Any],
        refresh_payload: dict[str, Any],
        approve: bool,
        db: AsyncSession,
    ) -> str:
        raw = await self.redis.get(_transaction_key(transaction_id))
        if not raw:
            raise BadRequestError("Authorization transaction is invalid or expired")
        try:
            pending = PendingAuthorization.model_validate_json(raw)
        except ValidationError as exc:
            raise BadRequestError("Authorization transaction is invalid") from exc
        if pending.expires_at <= time.time():
            raise BadRequestError("Authorization transaction has expired")

        client = await self.get_client(pending.client_id)
        if client is None:
            raise BadRequestError("Authorization client is invalid or expired")
        redirect_uri = str(pending.params.redirect_uri)
        if not _redirect_uri_allowed(redirect_uri) or redirect_uri not in {
            str(uri) for uri in client.redirect_uris or []
        }:
            raise BadRequestError("Authorization redirect URI is no longer valid")
        scopes = pending.params.scopes or [MCP_SCOPE]
        if (
            set(scopes) != {MCP_SCOPE}
            or set((client.scope or "").split()) != {MCP_SCOPE}
            or "authorization_code" not in client.grant_types
        ):
            raise BadRequestError("Authorization scopes are no longer valid")
        resource = _requested_resource(pending.params.resource)
        if not resource_matches(resource):
            raise BadRequestError("Authorization resource is no longer valid")
        if not _S256_CHALLENGE.fullmatch(pending.params.code_challenge):
            raise BadRequestError("Authorization PKCE challenge is invalid")

        access_user = await _validate_token_payload(
            access_payload,
            db,
            self.redis,
            expected_type="access",
        )
        refresh_user = await _validate_token_payload(
            refresh_payload,
            db,
            self.redis,
            expected_type="refresh",
        )
        if access_user.id != user.id or refresh_user.id != user.id:
            raise UnauthorizedError("Authorization session does not match the current user")
        if (
            str(access_payload.get("sub")) != str(user.id)
            or str(refresh_payload.get("sub")) != str(user.id)
            or access_payload.get("sid") != refresh_payload.get("sid")
            or access_payload.get("gen", 0) != refresh_payload.get("gen", 0)
        ):
            raise UnauthorizedError("Access and refresh sessions do not match")

        session_id = access_payload.get("sid")
        grant_expires_at = _timestamp(refresh_payload.get("exp"))
        if not isinstance(session_id, str) or not session_id or grant_expires_at is None:
            raise UnauthorizedError("Invalid INTellect session")
        if grant_expires_at <= time.time():
            raise UnauthorizedError("INTellect session has expired")

        if approve:
            # Active grants renew their public-client metadata; idle records still expire.
            await self._renew_client(client)
        consumed = await self.redis.getdel(_transaction_key(transaction_id))
        if consumed != raw:
            raise BadRequestError("Authorization transaction is invalid or expired")
        if not approve:
            return _authorization_redirect(
                redirect_uri,
                error="access_denied",
                error_description="The user denied the authorization request",
                state=pending.params.state,
                iss=settings.mcp_oauth_issuer_url,
            )

        grant_id = secrets.token_urlsafe(24)
        code = secrets.token_urlsafe(32)
        authorization_code = IntellectAuthorizationCode(
            code=code,
            scopes=scopes,
            expires_at=time.time() + _AUTHORIZATION_CODE_TTL_SECONDS,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=resource,
            subject=str(user.id),
            session_id=session_id,
            auth_generation=int(access_payload.get("gen", 0)),
            grant_id=grant_id,
            grant_expires_at=float(grant_expires_at),
        )
        await self.redis.setex(
            _code_key(code),
            _AUTHORIZATION_CODE_TTL_SECONDS,
            authorization_code.model_dump_json(),
        )
        return _authorization_redirect(
            redirect_uri,
            code=code,
            state=pending.params.state,
            iss=settings.mcp_oauth_issuer_url,
        )

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> IntellectAuthorizationCode | None:
        raw = await self.redis.get(_code_key(authorization_code))
        if not raw:
            return None
        try:
            code = IntellectAuthorizationCode.model_validate_json(raw)
        except ValidationError:
            return None
        if code.client_id != client.client_id or code.expires_at <= time.time():
            return None
        return code

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: IntellectAuthorizationCode,
    ) -> OAuthToken:
        raw = await self.redis.get(_code_key(authorization_code.code))
        if not raw:
            raise TokenError(
                error="invalid_grant", error_description="Authorization code was already used"
            )
        try:
            code = IntellectAuthorizationCode.model_validate_json(raw)
        except ValidationError as exc:
            raise TokenError(
                error="invalid_grant", error_description="Invalid authorization code"
            ) from exc
        if (
            code != authorization_code
            or code.client_id != client.client_id
            or code.expires_at <= time.time()
        ):
            raise TokenError(error="invalid_grant", error_description="Invalid authorization code")
        if not code.subject or await is_session_revoked(
            self.redis,
            _grant_session_id(code.grant_id),
        ):
            raise TokenError(
                error="invalid_grant", error_description="Authorization grant was revoked"
            )
        resource = _requested_resource(code.resource)
        if not resource_matches(resource):
            raise TokenError(
                error="invalid_target", error_description="Invalid authorization resource"
            )

        tokens, access_payload = _issue_token_pair(
            user_id=code.subject,
            session_id=code.session_id,
            auth_generation=code.auth_generation,
            client_id=client.client_id,
            scopes=code.scopes,
            resource=resource,
            grant_id=code.grant_id,
            grant_expires_at=code.grant_expires_at,
            include_refresh="refresh_token" in client.grant_types,
        )
        try:
            async with database_core.async_session_factory() as db:
                await _validate_token_payload(
                    access_payload,
                    db,
                    self.redis,
                    expected_type=OAUTH_ACCESS_TOKEN_TYPE,
                )
        except (AppError, ValueError, TypeError) as exc:
            raise TokenError(
                error="invalid_grant",
                error_description="The INTellect session is no longer valid",
            ) from exc

        # Validate first, then consume atomically so a bad session cannot burn a code.
        if await is_session_revoked(self.redis, _grant_session_id(code.grant_id)):
            raise TokenError(
                error="invalid_grant", error_description="Authorization grant was revoked"
            )
        consumed = await self.redis.getdel(_code_key(code.code))
        if consumed != raw:
            raise TokenError(
                error="invalid_grant", error_description="Authorization code was already used"
            )
        await self._renew_client(client)
        return tokens

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> IntellectRefreshToken | None:
        try:
            payload = _decode_mcp_token(refresh_token, expected_type=OAUTH_REFRESH_TOKEN_TYPE)
        except InvalidTokenError:
            return None
        if not _oauth_payload_valid(payload, client_id=client.client_id):
            return None
        grant_id = str(payload["grant"])
        if await is_session_revoked(self.redis, _grant_session_id(grant_id)):
            return None
        try:
            async with database_core.async_session_factory() as db:
                await _validate_token_payload(
                    payload,
                    db,
                    self.redis,
                    expected_type=OAUTH_REFRESH_TOKEN_TYPE,
                    check_jti_blacklist=False,
                )
        except (AppError, ValueError, TypeError):
            return None
        expires_at = _timestamp(payload.get("exp"))
        if expires_at is None:
            return None
        return IntellectRefreshToken(
            token=refresh_token,
            client_id=str(payload["client_id"]),
            scopes=str(payload.get("scope", "")).split(),
            expires_at=expires_at,
            resource=str(payload["aud"]),
            subject=str(payload["sub"]),
            jti=str(payload["jti"]),
            grant_id=grant_id,
            grant_expires_at=float(payload["grant_exp"]),
        )

    async def _refresh_remaining(
        self,
        payload: dict[str, Any],
        *,
        client_id: str,
        grant_id: str,
        grant_expires_at: float,
    ) -> tuple[int, int]:
        """Revalidate mutable session state after the refresh lock is acquired."""
        if not _oauth_payload_valid(payload, client_id=client_id):
            raise TokenError(error="invalid_grant", error_description="Invalid refresh token")
        if await is_session_revoked(self.redis, _grant_session_id(grant_id)):
            raise TokenError(
                error="invalid_grant", error_description="Authorization grant was revoked"
            )
        try:
            async with database_core.async_session_factory() as db:
                await _validate_token_payload(
                    payload,
                    db,
                    self.redis,
                    expected_type=OAUTH_REFRESH_TOKEN_TYPE,
                    check_jti_blacklist=False,
                )
        except (AppError, ValueError, TypeError) as exc:
            raise TokenError(
                error="invalid_grant",
                error_description="The INTellect session is no longer valid",
            ) from exc

        now = time.time()
        remaining = int(float(payload["exp"]) - now)
        grant_remaining = int(grant_expires_at - now)
        if remaining <= 0:
            raise TokenError(error="invalid_grant", error_description="Refresh token has expired")
        if grant_remaining <= 0:
            raise TokenError(error="invalid_grant", error_description="Authorization grant has expired")
        return remaining, grant_remaining

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: IntellectRefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        try:
            payload = _decode_mcp_token(refresh_token.token, expected_type=OAUTH_REFRESH_TOKEN_TYPE)
        except InvalidTokenError as exc:
            raise TokenError(error="invalid_grant", error_description="Invalid refresh token") from exc
        if not _oauth_payload_valid(payload, client_id=client.client_id):
            raise TokenError(error="invalid_grant", error_description="Invalid refresh token")

        grant_id = str(payload["grant"])
        grant_expires_at = float(payload["grant_exp"])
        token_scopes = str(payload.get("scope", "")).split()
        granted_scopes = scopes or token_scopes
        if any(scope not in token_scopes for scope in granted_scopes):
            raise TokenError(error="invalid_scope", error_description="Cannot expand the granted scopes")

        jti = str(payload["jti"])
        async with self.redis.lock(
            _refresh_lock_key(grant_id),
            timeout=_REFRESH_LOCK_TIMEOUT_SECONDS,
            blocking_timeout=_REFRESH_LOCK_TIMEOUT_SECONDS,
        ):
            remaining, grant_remaining = await self._refresh_remaining(
                payload,
                client_id=client.client_id,
                grant_id=grant_id,
                grant_expires_at=grant_expires_at,
            )
            cached = await self.redis.get(_rotation_key(jti))
            if cached:
                try:
                    cached_tokens = OAuthToken.model_validate_json(cached)
                except ValidationError:
                    await self.redis.delete(_rotation_key(jti))
                else:
                    if set(str(cached_tokens.scope or "").split()) == set(granted_scopes):
                        await self._renew_client(client)
                        return cached_tokens
            if not await consume_token_once(self.redis, jti, remaining):
                await revoke_session(
                    self.redis,
                    _grant_session_id(grant_id),
                    max(1, grant_remaining),
                )
                raise TokenError(
                    error="invalid_grant", error_description="Refresh token replay detected"
                )

            tokens, _ = _issue_token_pair(
                user_id=str(payload["sub"]),
                session_id=str(payload["sid"]),
                auth_generation=int(payload.get("gen", 0)),
                client_id=client.client_id,
                scopes=granted_scopes,
                resource=str(payload["aud"]),
                grant_id=grant_id,
                grant_expires_at=grant_expires_at,
                include_refresh="refresh_token" in client.grant_types,
            )
            await self._renew_client(client)
            rotation_ttl = min(_ROTATION_RESULT_TTL_SECONDS, remaining, grant_remaining)
            if rotation_ttl > 0:
                await self.redis.setex(_rotation_key(jti), rotation_ttl, tokens.model_dump_json())
            return tokens

    async def load_access_token(self, token: str) -> IntellectAccessToken | None:
        try:
            payload = _decode_mcp_token(token)
        except InvalidTokenError:
            return None
        if payload.get("type") != OAUTH_ACCESS_TOKEN_TYPE:
            return None
        verified = await verify_mcp_access_token(token)
        return verified if isinstance(verified, IntellectAccessToken) else None

    async def revoke_token(
        self,
        token: IntellectAccessToken | IntellectRefreshToken,
    ) -> None:
        grant_id = token.grant_id
        if not grant_id:
            return
        grant_expires_at = token.grant_expires_at or 0
        await revoke_session(
            self.redis,
            _grant_session_id(grant_id),
            max(1, int(grant_expires_at - time.time())),
        )
        if token.jti and token.expires_at:
            remaining = int(token.expires_at - time.time())
            if remaining > 0:
                await blacklist_token(self.redis, token.jti, remaining)


oauth_provider = IntellectOAuthProvider()
