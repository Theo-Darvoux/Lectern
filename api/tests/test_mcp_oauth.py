"""End-to-end OAuth authorization-code tests for the hosted MCP server."""

import base64
import hashlib
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import redis as redis_core
from app.core.database.redis import get_redis
from app.core.security.security import create_access_token, create_refresh_token
from app.main import app
from app.mcp.oauth import (
    OAUTH_ACCESS_TOKEN_TYPE,
    OAUTH_REFRESH_TOKEN_TYPE,
    _decode_mcp_token,
    _redirect_uri_allowed,
    oauth_provider,
    verify_mcp_access_token,
)
from app.mcp.server import MCP_MOUNT_PATH, build_mcp_app, create_mcp_server, mcp_server
from app.models.user import User
from tests.test_pull_requests import _create_user

_REDIRECT_URI = "http://127.0.0.1:47823/callback"
_PROTOCOL_VERSION = "2026-07-28"


class FakeRedis:
    """Small stateful Redis double for OAuth records and revocation markers."""

    def __init__(self) -> None:
        self.values: dict[str, tuple[str, float | None]] = {}

    def _live_value(self, key: str) -> str | None:
        entry = self.values.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and expires_at <= time.time():
            self.values.pop(key, None)
            return None
        return value

    async def get(self, key: str) -> str | None:
        return self._live_value(key)

    async def getdel(self, key: str) -> str | None:
        value = self._live_value(key)
        self.values.pop(key, None)
        return value

    async def setex(self, key: str, ttl: int, value: str) -> bool:
        self.values[key] = (value, time.time() + ttl)
        return True

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool | None:
        if nx and self._live_value(key) is not None:
            return None
        self.values[key] = (value, time.time() + ex if ex is not None else None)
        return True

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            if key in self.values:
                deleted += 1
                self.values.pop(key, None)
        return deleted


class MemoryTokenStorage:
    def __init__(self) -> None:
        self.tokens: OAuthToken | None = None
        self.client_info: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client_info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client_info = client_info


@pytest.fixture
def oauth_env(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    fake_redis = FakeRedis()
    monkeypatch.setattr(redis_core, "redis_client", fake_redis)
    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "frontend_url", "http://test")
    monkeypatch.setattr(settings, "mcp_public_origin", "http://test")
    monkeypatch.setattr(settings, "mcp_allowed_hosts", "test")
    monkeypatch.setattr(settings, "mcp_allowed_origins", "http://test")
    monkeypatch.setattr(settings, "mcp_oauth_enabled", True)

    async def override_get_redis() -> AsyncIterator[FakeRedis]:
        yield fake_redis

    app.dependency_overrides[get_redis] = override_get_redis
    return SimpleNamespace(client=client, db=db_session, redis=fake_redis)


def _session_tokens(user: User) -> SimpleNamespace:
    session_id = str(uuid.uuid4())
    access_token, _ = create_access_token(
        str(user.id),
        user.role.value,
        user.email,
        session_id=session_id,
        auth_generation=user.auth_generation,
    )
    refresh_token = create_refresh_token(
        str(user.id),
        session_id=session_id,
        auth_generation=user.auth_generation,
    )
    return SimpleNamespace(
        access=access_token,
        refresh=refresh_token,
        session_id=session_id,
    )


def _auth_headers(session: SimpleNamespace, *, cookie: bool = False) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {session.access}",
        "X-Client-ID": "oauth-pytest",
    }
    if cookie:
        headers["Cookie"] = f"refresh_token={session.refresh}"
    return headers


async def _register_client(env: SimpleNamespace) -> str:
    response = await env.client.post(
        "/api/auth/mcp/register",
        json={
            "redirect_uris": [_REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mcp",
            "client_name": "Vibe pytest",
            "application_type": "native",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["token_endpoint_auth_method"] == "none"
    assert body.get("client_secret") is None
    return body["client_id"]


def _pkce() -> SimpleNamespace:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).decode().rstrip("=")
    return SimpleNamespace(verifier=verifier, challenge=challenge)


async def _authorize(
    env: SimpleNamespace,
    client_id: str,
    pkce: SimpleNamespace,
    *,
    resource: str | None = None,
    scope: str = "mcp",
) -> SimpleNamespace:
    state = f"state-{uuid.uuid4().hex}"
    response = await env.client.get(
        "/api/auth/mcp/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": _REDIRECT_URI,
            "code_challenge": pkce.challenge,
            "code_challenge_method": "S256",
            "scope": scope,
            "state": state,
            "resource": resource or settings.mcp_resource_url,
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    query = parse_qs(urlparse(location).query)
    return SimpleNamespace(
        location=location,
        query=query,
        state=state,
        transaction_id=query.get("transaction", [None])[0],
    )


async def _decision(
    env: SimpleNamespace,
    session: SimpleNamespace,
    transaction_id: str,
    approve: bool,
):
    return await env.client.post(
        f"/api/auth/mcp/transaction/{transaction_id}",
        headers=_auth_headers(session, cookie=True),
        json={"approve": approve},
    )


async def _exchange_code(
    env: SimpleNamespace,
    client_id: str,
    code: str,
    verifier: str,
):
    return await env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": settings.mcp_resource_url,
        },
    )


async def _issue_oauth_tokens(env: SimpleNamespace, user: User) -> SimpleNamespace:
    await env.db.commit()
    session = _session_tokens(user)
    client_id = await _register_client(env)
    pkce = _pkce()
    authorization = await _authorize(env, client_id, pkce)
    assert authorization.transaction_id

    details = await env.client.get(
        f"/api/auth/mcp/transaction/{authorization.transaction_id}",
        headers=_auth_headers(session),
    )
    assert details.status_code == 200, details.text
    assert details.json()["client_name"] == "Vibe pytest"
    assert details.json()["scopes"] == ["mcp"]

    decision = await _decision(env, session, authorization.transaction_id, True)
    assert decision.status_code == 200, decision.text
    redirect = urlparse(decision.json()["redirect_url"])
    query = parse_qs(redirect.query)
    assert query["state"] == [authorization.state]
    assert query["iss"] == [settings.mcp_oauth_issuer_url]
    code = query["code"][0]

    exchanged = await _exchange_code(env, client_id, code, pkce.verifier)
    assert exchanged.status_code == 200, exchanged.text
    tokens = exchanged.json()
    assert tokens["token_type"] == "Bearer"
    assert tokens["scope"] == "mcp"
    assert tokens["access_token"]
    assert tokens["refresh_token"]
    return SimpleNamespace(
        **tokens,
        client_id=client_id,
        code=code,
        verifier=pkce.verifier,
        session=session,
        transaction_id=authorization.transaction_id,
    )


@asynccontextmanager
async def _mcp_client() -> AsyncIterator[AsyncClient]:
    server = create_mcp_server()
    host = FastAPI()
    host.mount(MCP_MOUNT_PATH, build_mcp_app(server))
    async with server.session_manager.run():
        async with AsyncClient(
            transport=ASGITransport(app=host),
            base_url="http://test",
        ) as client:
            yield client


async def _tools_list(client: AsyncClient, token: str | None):
    meta = {
        "io.modelcontextprotocol/protocolVersion": _PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "oauth-pytest", "version": "1"},
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "MCP-Protocol-Version": _PROTOCOL_VERSION,
        "MCP-Method": "tools/list",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await client.post(
        "/api/mcp/",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {"_meta": meta},
        },
    )


def test_redirect_uri_policy_matches_the_consent_page() -> None:
    for uri in (
        "https://client.example.com/callback",
        "http://localhost:3000/callback",
        "http://127.0.0.1:8080/callback",
        "http://[::1]:8080/callback",
    ):
        assert _redirect_uri_allowed(uri)

    for uri in (
        "http://app.localhost/callback",
        "http://localhost./callback",
        "http://localhost.evil.example.com/callback",
        "http://attacker.example/callback",
        "https://user:pass@client.example.com/callback",
        "https://client.example.com/callback#fragment",
    ):
        assert not _redirect_uri_allowed(uri)


async def test_metadata_and_registration_validation(oauth_env: SimpleNamespace) -> None:
    resource = await oauth_env.client.get(
        "/.well-known/oauth-protected-resource/api/mcp/"
    )
    assert resource.status_code == 200, resource.text
    assert resource.json() == {
        "resource": "http://test/api/mcp/",
        "authorization_servers": ["http://test/api/auth/mcp"],
        "scopes_supported": ["mcp"],
        "bearer_methods_supported": ["header"],
        "resource_name": "INTellect",
    }

    metadata = await oauth_env.client.get(
        "/.well-known/oauth-authorization-server/api/auth/mcp"
    )
    assert metadata.status_code == 200, metadata.text
    body = metadata.json()
    assert body["issuer"] == "http://test/api/auth/mcp"
    assert body["authorization_endpoint"] == "http://test/api/auth/mcp/authorize"
    assert body["token_endpoint"] == "http://test/api/auth/mcp/token"
    assert body["registration_endpoint"] == "http://test/api/auth/mcp/register"
    assert body["revocation_endpoint"] == "http://test/api/auth/mcp/revoke"
    assert body["scopes_supported"] == ["mcp"]
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["token_endpoint_auth_methods_supported"] == ["none"]
    assert body["authorization_response_iss_parameter_supported"] is True

    base_registration = {
        "redirect_uris": ["http://attacker.example/callback"],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "mcp",
    }
    bad_redirect = await oauth_env.client.post(
        "/api/auth/mcp/register", json=base_registration
    )
    assert bad_redirect.status_code == 400
    assert bad_redirect.json()["error"] == "invalid_redirect_uri"

    confidential = await oauth_env.client.post(
        "/api/auth/mcp/register",
        json={
            **base_registration,
            "redirect_uris": [_REDIRECT_URI],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert confidential.status_code == 400
    assert confidential.json()["error"] == "invalid_client_metadata"


async def test_consent_code_exchange_and_mcp_access(oauth_env: SimpleNamespace) -> None:
    user = await _create_user(oauth_env.db)
    issued = await _issue_oauth_tokens(oauth_env, user)

    access_payload = _decode_mcp_token(issued.access_token, expected_type=OAUTH_ACCESS_TOKEN_TYPE)
    refresh_payload = _decode_mcp_token(issued.refresh_token, expected_type=OAUTH_REFRESH_TOKEN_TYPE)
    assert access_payload["sub"] == str(user.id)
    assert refresh_payload["sub"] == str(user.id)
    assert access_payload["client_id"] == issued.client_id
    assert access_payload["aud"] == settings.mcp_resource_url
    assert access_payload["sid"] == issued.session.session_id
    assert access_payload["grant"] == refresh_payload["grant"]

    # The dedicated OAuth credential is not a general INTellect API JWT.
    wrong_api = await oauth_env.client.get(
        "/api/users/me",
        headers={"Authorization": f"Bearer {issued.access_token}"},
    )
    assert wrong_api.status_code == 401

    # Successful code exchange consumes the code and the browser transaction.
    replayed_code = await _exchange_code(
        oauth_env,
        issued.client_id,
        issued.code,
        issued.verifier,
    )
    assert replayed_code.status_code == 400
    assert replayed_code.json()["error"] == "invalid_grant"
    replayed_consent = await _decision(
        oauth_env,
        issued.session,
        issued.transaction_id,
        True,
    )
    assert replayed_consent.status_code == 400

    async with _mcp_client() as mcp:
        oauth_response = await _tools_list(mcp, issued.access_token)
        assert oauth_response.status_code == 200, oauth_response.text
        assert len(oauth_response.json()["result"]["tools"]) == 10

        legacy_response = await _tools_list(mcp, issued.session.access)
        assert legacy_response.status_code == 200, legacy_response.text

        missing = await _tools_list(mcp, None)
        assert missing.status_code == 401
        challenge = missing.headers["www-authenticate"]
        assert settings.mcp_oauth_resource_metadata_url in challenge
        assert 'scope="mcp"' in challenge


async def test_denial_consumes_transaction_without_a_code(oauth_env: SimpleNamespace) -> None:
    user = await _create_user(oauth_env.db)
    await oauth_env.db.commit()
    session = _session_tokens(user)
    client_id = await _register_client(oauth_env)
    authorization = await _authorize(oauth_env, client_id, _pkce())
    assert authorization.transaction_id

    denied = await _decision(oauth_env, session, authorization.transaction_id, False)
    assert denied.status_code == 200, denied.text
    query = parse_qs(urlparse(denied.json()["redirect_url"]).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == [authorization.state]
    assert "code" not in query

    details = await oauth_env.client.get(
        f"/api/auth/mcp/transaction/{authorization.transaction_id}",
        headers=_auth_headers(session),
    )
    assert details.status_code == 404


async def test_refresh_rotation_and_replay_revoke_the_grant(
    oauth_env: SimpleNamespace,
) -> None:
    user = await _create_user(oauth_env.db)
    issued = await _issue_oauth_tokens(oauth_env, user)

    refreshed = await oauth_env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": issued.refresh_token,
            "client_id": issued.client_id,
            "scope": "mcp",
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    successor = refreshed.json()
    assert successor["access_token"] != issued.access_token
    assert successor["refresh_token"] != issued.refresh_token
    assert await verify_mcp_access_token(successor["access_token"]) is not None

    replay = await oauth_env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": issued.refresh_token,
            "client_id": issued.client_id,
        },
    )
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert await verify_mcp_access_token(successor["access_token"]) is None

    revoked_successor = await oauth_env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": successor["refresh_token"],
            "client_id": issued.client_id,
        },
    )
    assert revoked_successor.status_code == 400


async def test_revocation_endpoint_revokes_the_whole_grant(
    oauth_env: SimpleNamespace,
) -> None:
    user = await _create_user(oauth_env.db)
    issued = await _issue_oauth_tokens(oauth_env, user)

    revoked = await oauth_env.client.post(
        "/api/auth/mcp/revoke",
        data={
            "token": issued.refresh_token,
            "token_type_hint": "refresh_token",
            "client_id": issued.client_id,
        },
    )
    assert revoked.status_code == 200, revoked.text
    assert await verify_mcp_access_token(issued.access_token) is None
    assert await oauth_provider.load_refresh_token(
        await oauth_provider.get_client(issued.client_id),
        issued.refresh_token,
    ) is None


async def test_invalid_target_and_scope_are_redirected(oauth_env: SimpleNamespace) -> None:
    client_id = await _register_client(oauth_env)
    pkce = _pkce()

    wrong_target = await _authorize(
        oauth_env,
        client_id,
        pkce,
        resource="http://test/api/not-mcp",
    )
    assert wrong_target.query["error"] == ["invalid_target"]
    assert wrong_target.transaction_id is None

    wrong_scope = await _authorize(oauth_env, client_id, pkce, scope="other")
    assert wrong_scope.query["error"] == ["invalid_scope"]
    assert wrong_scope.transaction_id is None


async def test_mcp_sdk_client_discovers_and_completes_oauth(
    oauth_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mcp_public_origin", "http://localhost")
    monkeypatch.setattr(settings, "mcp_allowed_hosts", "test,localhost")
    monkeypatch.setattr(settings, "mcp_allowed_origins", "http://test,http://localhost")
    user = await _create_user(oauth_env.db)
    await oauth_env.db.commit()
    session = _session_tokens(user)
    storage = MemoryTokenStorage()
    callback: SimpleNamespace = SimpleNamespace(redirect_url=None)

    async def redirect_handler(authorization_url: str) -> None:
        authorization = await oauth_env.client.get(
            authorization_url,
            follow_redirects=False,
        )
        assert authorization.status_code == 302, authorization.text
        consent_url = authorization.headers["location"]
        transaction_id = parse_qs(urlparse(consent_url).query)["transaction"][0]
        decision = await _decision(oauth_env, session, transaction_id, True)
        assert decision.status_code == 200, decision.text
        callback.redirect_url = decision.json()["redirect_url"]

    async def callback_handler() -> AuthorizationCodeResult:
        assert callback.redirect_url is not None
        query = parse_qs(urlparse(callback.redirect_url).query)
        return AuthorizationCodeResult(
            code=query["code"][0],
            state=query["state"][0],
            iss=query["iss"][0],
        )

    provider = OAuthClientProvider(
        server_url="http://localhost/api/mcp/",
        client_metadata=OAuthClientMetadata(
            redirect_uris=[_REDIRECT_URI],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="mcp",
            client_name="MCP SDK pytest",
            application_type="native",
        ),
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )
    meta = {
        "io.modelcontextprotocol/protocolVersion": _PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "sdk-oauth-pytest", "version": "1"},
    }
    async with mcp_server.session_manager.run():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://localhost",
            auth=provider,
        ) as client:
            response = await client.post(
                "/api/mcp/",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "MCP-Protocol-Version": _PROTOCOL_VERSION,
                    "MCP-Method": "tools/list",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {"_meta": meta},
                },
            )

    assert response.status_code == 200, response.text
    assert len(response.json()["result"]["tools"]) == 10
    assert storage.client_info is not None
    assert storage.tokens is not None
    assert storage.tokens.access_token
    assert storage.tokens.refresh_token
    assert await verify_mcp_access_token(storage.tokens.access_token) is not None
