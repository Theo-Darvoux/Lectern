"""OAuth discovery, client and consent routes for the hosted INTellect MCP."""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from jwt import InvalidTokenError
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.metadata import MetadataHandler, ProtectedResourceMetadataHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.handlers.token import TokenErrorResponse, TokenHandler
from mcp.server.auth.json_response import PydanticJSONResponse
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata
from pydantic import AnyHttpUrl, BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.common.exceptions import NotFoundError, UnauthorizedError
from app.core.database.database import get_db
from app.core.events.limiter import limiter
from app.core.security.security import decode_token
from app.dependencies.auth import CurrentUser
from app.mcp.oauth import MCP_SCOPE, oauth_provider

router = APIRouter(tags=["mcp-oauth"])
_PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")


class ConsentDecisionIn(BaseModel):
    approve: bool


def _require_oauth_enabled() -> None:
    if not settings.mcp_enabled or not settings.mcp_oauth_enabled:
        raise NotFoundError()


async def _oauth_request_error(request: Request) -> Response | None:
    _require_oauth_enabled()
    transport = TransportSecurityMiddleware(
        TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.mcp_allowed_hosts_list,
            allowed_origins=settings.mcp_allowed_origins_list,
            validate_host=True,
            validate_origin=True,
        )
    )
    return await transport.validate_request(request)


def _registration_options() -> ClientRegistrationOptions:
    return ClientRegistrationOptions(
        enabled=True,
        valid_scopes=[MCP_SCOPE],
        default_scopes=[MCP_SCOPE],
    )


def _authorization_metadata() -> OAuthMetadata:
    metadata = build_metadata(
        issuer_url=AnyHttpUrl(settings.mcp_oauth_issuer_url),
        service_documentation_url=None,
        client_registration_options=_registration_options(),
        revocation_options=RevocationOptions(enabled=True),
    )
    metadata.token_endpoint_auth_methods_supported = ["none"]
    metadata.revocation_endpoint_auth_methods_supported = ["none"]
    metadata.authorization_response_iss_parameter_supported = True
    return metadata


def _protected_resource_metadata() -> ProtectedResourceMetadata:
    return ProtectedResourceMetadata(
        resource=AnyHttpUrl(settings.mcp_resource_url),
        authorization_servers=[AnyHttpUrl(settings.mcp_oauth_issuer_url)],
        scopes_supported=[MCP_SCOPE],
        resource_name="INTellect",
    )


def _invalid_pkce_verifier() -> Response:
    return PydanticJSONResponse(
        status_code=400,
        content=TokenErrorResponse(
            error="invalid_request",
            error_description="code_verifier must be 43-128 unreserved PKCE characters",
        ),
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.get(
    "/.well-known/oauth-authorization-server/api/auth/mcp",
    include_in_schema=False,
)
@router.get(
    "/.well-known/oauth-authorization-server/api/auth/mcp/",
    include_in_schema=False,
)
async def authorization_server_metadata(request: Request) -> Response:
    if error := await _oauth_request_error(request):
        return error
    return await MetadataHandler(_authorization_metadata()).handle(request)


@router.get(
    "/.well-known/oauth-protected-resource/api/mcp",
    include_in_schema=False,
)
@router.get(
    "/.well-known/oauth-protected-resource/api/mcp/",
    include_in_schema=False,
)
async def protected_resource_metadata(request: Request) -> Response:
    if error := await _oauth_request_error(request):
        return error
    return await ProtectedResourceMetadataHandler(_protected_resource_metadata()).handle(request)


@router.api_route("/api/auth/mcp/authorize", methods=["GET", "POST"], include_in_schema=False)
@limiter.limit("60/minute")
async def authorize(request: Request) -> Response:
    if error := await _oauth_request_error(request):
        return error
    return await AuthorizationHandler(oauth_provider).handle(request)


@router.post("/api/auth/mcp/token", include_in_schema=False)
@limiter.limit("120/minute")
async def token(request: Request) -> Response:
    if error := await _oauth_request_error(request):
        return error
    form = await request.form()
    if form.get("grant_type") == "authorization_code":
        verifier = form.get("code_verifier")
        if not isinstance(verifier, str) or not _PKCE_VERIFIER.fullmatch(verifier):
            return _invalid_pkce_verifier()
    handler = TokenHandler(oauth_provider, ClientAuthenticator(oauth_provider))
    return await handler.handle(request)


@router.post("/api/auth/mcp/register", include_in_schema=False)
@limiter.limit("30/minute")
async def register(request: Request) -> Response:
    if error := await _oauth_request_error(request):
        return error
    handler = RegistrationHandler(oauth_provider, _registration_options())
    return await handler.handle(request)


@router.post("/api/auth/mcp/revoke", include_in_schema=False)
@limiter.limit("60/minute")
async def revoke(request: Request) -> Response:
    if error := await _oauth_request_error(request):
        return error
    handler = RevocationHandler(oauth_provider, ClientAuthenticator(oauth_provider))
    return await handler.handle(request)


@router.get("/api/auth/mcp/transaction/{transaction_id}", include_in_schema=False)
async def get_authorization_transaction(
    transaction_id: str,
    request: Request,
    response: Response,
    user: CurrentUser,
) -> Any:
    if error := await _oauth_request_error(request):
        return error
    pending = await oauth_provider.get_pending_authorization(transaction_id)
    if pending is None:
        raise NotFoundError("Authorization transaction is invalid or expired")
    response.headers["Cache-Control"] = "no-store"
    return {
        "client_name": pending.client.client_name,
        "client_uri": str(pending.client.client_uri) if pending.client.client_uri else None,
        "scopes": pending.params.scopes or [MCP_SCOPE],
        "resource": pending.params.resource or settings.mcp_resource_url,
        "expires_at": pending.expires_at,
    }


@router.post("/api/auth/mcp/transaction/{transaction_id}", include_in_schema=False)
@limiter.limit("60/minute")
async def complete_authorization_transaction(
    transaction_id: str,
    data: ConsentDecisionIn,
    request: Request,
    response: Response,
    user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Any:
    if error := await _oauth_request_error(request):
        return error
    if not request.headers.get("x-client-id"):
        raise UnauthorizedError("Missing Client-ID header (CSRF Protection)")

    scheme, _, access_token = request.headers.get("Authorization", "").partition(" ")
    refresh_token = request.cookies.get("refresh_token")
    if scheme.lower() != "bearer" or not access_token or not refresh_token:
        raise UnauthorizedError("Access and refresh credentials are required")
    try:
        access_payload = decode_token(access_token, expected_type="access")
        refresh_payload = decode_token(refresh_token, expected_type="refresh")
    except InvalidTokenError as exc:
        raise UnauthorizedError("Invalid INTellect session") from exc

    redirect_url = await oauth_provider.complete_authorization(
        transaction_id,
        user=user,
        access_payload=access_payload,
        refresh_payload=refresh_payload,
        approve=data.approve,
        db=db,
    )
    response.headers["Cache-Control"] = "no-store"
    return {"redirect_url": redirect_url}
