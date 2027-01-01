"""End-to-end OAuth authorization-code tests for the hosted MCP server."""

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from mcp.client.auth import OAuthClientProvider
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from sqlalchemy.ext.asyncio import AsyncSession

import app.mcp.oauth as oauth_module
from app.config import Settings, settings
from app.core.database import redis as redis_core
from app.core.database.redis import get_redis
from app.core.events.limiter import limiter
from app.core.security.security import create_access_token, create_refresh_token
from app.main import app
from app.mcp.oauth import (
    OAUTH_ACCESS_TOKEN_TYPE,
    OAUTH_REFRESH_TOKEN_TYPE,
    PendingAuthorization,
    _authorization_redirect,
    _client_ttl_seconds,
    _decode_mcp_token,
    _redirect_uri_allowed,
    _rotation_key,
    oauth_provider,
    verify_mcp_access_token,
)
from app.mcp.server import MCP_MOUNT_PATH, build_mcp_app, create_mcp_server, mcp_server
from app.models.user import User
from app.routers.mcp_oauth import _ensure_authorization_response_iss
from app.services.auth import revoke_session
from tests.test_pull_requests import _create_user

_REDIRECT_URI = "http://127.0.0.1:47823/callback"
_PROTOCOL_VERSION = "2026-07-28"


class _FakeLock:
    def __init__(self, lock: asyncio.Lock) -> None:
        self.lock = lock

    async def __aenter__(self) -> "_FakeLock":
        await self.lock.acquire()
        return self

    async def __aexit__(self, *_args: object) -> None:
        self.lock.release()
        return None


class FakeRedis:
    """Small stateful Redis double for OAuth records and revocation markers."""

    def __init__(self) -> None:
        self.values: dict[str, tuple[str, float | None]] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    def lock(self, name: str, **_kwargs: object) -> AbstractAsyncContextManager[object]:
        lock = self.locks.setdefault(name, asyncio.Lock())
        return _FakeLock(lock)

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

    async def incr(self, key: str) -> int:
        current = self._live_value(key)
        entry = self.values.get(key)
        value = int(current or 0) + 1
        expires_at = entry[1] if entry is not None else None
        self.values[key] = (str(value), expires_at)
        return value

    async def expire(self, key: str, ttl: int, nx: bool = False) -> bool:
        entry = self.values.get(key)
        if entry is None:
            return False
        if nx and entry[1] is not None:
            return False
        self.values[key] = (entry[0], time.time() + ttl)
        return True

    def pipeline(self, **_kwargs: object) -> "_FakePipeline":
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self.commands: list[tuple[str, ...]] = []

    async def __aenter__(self) -> "_FakePipeline":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def incr(self, key: str) -> "_FakePipeline":
        self.commands.append(("incr", key))
        return self

    async def expire(self, key: str, ttl: int, nx: bool = False) -> "_FakePipeline":
        self.commands.append(("expire", key, str(ttl), str(nx)))
        return self

    async def execute(self) -> list[object]:
        results: list[object] = []
        for command in self.commands:
            if command[0] == "incr":
                results.append(await self.redis.incr(command[1]))
            else:
                results.append(
                    await self.redis.expire(command[1], int(command[2]), command[3] == "True")
                )
        return results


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
    return SimpleNamespace(
        client=client,
        db=db_session,
        redis=fake_redis,
        transaction_proofs={},
    )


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
    state: str | None = None,
) -> SimpleNamespace:
    state = state or f"state-{uuid.uuid4().hex}"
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
            "resource": resource if resource is not None else settings.mcp_resource_url,
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    query = parse_qs(urlparse(location).query)
    transaction_id = query.get("transaction", [None])[0]
    proof = response.cookies.get(f"mcp_oauth_transaction_{transaction_id}")
    if transaction_id is not None and proof is not None:
        env.transaction_proofs[transaction_id] = proof
    return SimpleNamespace(
        location=location,
        query=query,
        state=state,
        transaction_id=transaction_id,
    )


def _transaction_headers(
    env: SimpleNamespace,
    session: SimpleNamespace,
    transaction_id: str,
    *,
    refresh_cookie: bool,
    browser: bool = True,
) -> dict[str, str]:
    headers = _auth_headers(session, cookie=refresh_cookie)
    proof = env.transaction_proofs.get(transaction_id) if browser else None
    if proof is not None:
        cookie = headers.get("Cookie")
        proof_cookie = f"mcp_oauth_transaction_{transaction_id}={proof}"
        headers["Cookie"] = f"{cookie}; {proof_cookie}" if cookie else proof_cookie
    return headers


async def _introspect(
    env: SimpleNamespace,
    session: SimpleNamespace,
    transaction_id: str,
    *,
    browser: bool = True,
):
    return await env.client.post(
        "/api/auth/mcp/transaction/introspect",
        headers=_transaction_headers(
            env, session, transaction_id, refresh_cookie=False, browser=browser
        ),
        json={"transaction_id": transaction_id},
    )


async def _decision(
    env: SimpleNamespace,
    session: SimpleNamespace,
    transaction_id: str,
    approve: bool,
    *,
    browser: bool = True,
):
    return await env.client.post(
        "/api/auth/mcp/transaction/decision",
        headers=_transaction_headers(
            env, session, transaction_id, refresh_cookie=True, browser=browser
        ),
        json={"transaction_id": transaction_id, "approve": approve},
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

    details = await _introspect(env, session, authorization.transaction_id)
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


async def _call_tool(
    client: AsyncClient, token: str, name: str, arguments: dict
):
    meta = {
        "io.modelcontextprotocol/protocolVersion": _PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "oauth-pytest", "version": "1"},
    }
    return await client.post(
        "/api/mcp/",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "MCP-Protocol-Version": _PROTOCOL_VERSION,
            "MCP-Method": "tools/call",
            "MCP-Name": name,
        },
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments, "_meta": meta},
        },
    )


def test_redirect_uri_policy_matches_the_consent_page() -> None:
    for uri in (
        "https://client.example.com/callback",
        "https://client.example.com/callback?tenant=one",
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
        "https://client.example.com/callback?iss=https%3A%2F%2Fevil.example",
    ):
        assert not _redirect_uri_allowed(uri)

    legacy = _authorization_redirect(
        "https://client.example.com/callback?tenant=one&iss=https%3A%2F%2Fevil.example",
        code="secret-code",
        iss=settings.mcp_oauth_issuer_url,
    )
    assert parse_qs(urlparse(legacy).query)["iss"] == [settings.mcp_oauth_issuer_url]
    assert parse_qs(urlparse(legacy).query)["tenant"] == ["one"]

    response = Response(
        headers={
            "location": (
                "https://client.example.com/callback?error=invalid_scope"
                "&iss=https%3A%2F%2Fevil.example&iss=duplicate"
            )
        }
    )
    _ensure_authorization_response_iss(response)
    assert parse_qs(urlparse(response.headers["location"]).query)["iss"] == [
        settings.mcp_oauth_issuer_url
    ]


def test_oauth_production_deployment_must_be_same_site_https() -> None:
    valid = Settings.model_construct(
        environment="test",
        mcp_oauth_enabled=True,
        mcp_public_origin="https://intellect.example.org",
        frontend_url="https://intellect.example.org:3000",
    )
    valid._check_mcp_oauth_deployment()

    for frontend_url in ("https://app.example.org", "http://intellect.example.org"):
        invalid = Settings.model_construct(
            environment="test",
            mcp_oauth_enabled=True,
            mcp_public_origin="https://intellect.example.org",
            frontend_url=frontend_url,
        )
        with pytest.raises(ValueError, match="same HTTPS hostname"):
            invalid._check_mcp_oauth_deployment()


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

    injected_iss = await oauth_env.client.post(
        "/api/auth/mcp/register",
        json={
            **base_registration,
            "redirect_uris": ["https://client.example/callback?iss=evil"],
        },
    )
    assert injected_iss.status_code == 400
    assert injected_iss.json()["error"] == "invalid_redirect_uri"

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
        assert len(oauth_response.json()["result"]["tools"]) == 26

        domain_response = await _call_tool(
            mcp, issued.access_token, "get_qcm_limits", {}
        )
        assert domain_response.status_code == 200, domain_response.text
        domain_result = domain_response.json()["result"]
        assert domain_result["isError"] is False, domain_result
        assert domain_result["structuredContent"]["max_questions_per_qcm"] == 100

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
    assert query["iss"] == [settings.mcp_oauth_issuer_url]
    assert "code" not in query

    details = await _introspect(oauth_env, session, authorization.transaction_id)
    assert details.status_code == 404


async def test_refresh_rotation_and_replay_revoke_the_grant(
    oauth_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(oauth_module, "_ROTATION_RESULT_TTL_SECONDS", 0)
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
    assert wrong_target.query["iss"] == [settings.mcp_oauth_issuer_url]
    assert wrong_target.transaction_id is None

    empty_target = await _authorize(oauth_env, client_id, pkce, resource="")
    assert empty_target.query["error"] == ["invalid_target"]
    assert empty_target.query["iss"] == [settings.mcp_oauth_issuer_url]
    assert empty_target.transaction_id is None

    wrong_scope = await _authorize(oauth_env, client_id, pkce, scope="other")
    assert wrong_scope.query["error"] == ["invalid_scope"]
    assert wrong_scope.query["iss"] == [settings.mcp_oauth_issuer_url]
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
        proof = authorization.cookies.get(f"mcp_oauth_transaction_{transaction_id}")
        assert proof is not None
        oauth_env.transaction_proofs[transaction_id] = proof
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
    assert len(response.json()["result"]["tools"]) == 26
    assert storage.client_info is not None
    assert storage.tokens is not None
    assert storage.tokens.access_token
    assert storage.tokens.refresh_token
    assert await verify_mcp_access_token(storage.tokens.access_token) is not None


async def test_transaction_browser_binding_and_validation_precede_consumption(
    oauth_env: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    victim = await _create_user(oauth_env.db)
    attacker = await _create_user(oauth_env.db)
    await oauth_env.db.commit()
    victim_session = _session_tokens(victim)
    attacker_session = _session_tokens(attacker)
    client_id = await _register_client(oauth_env)
    authorization = await _authorize(oauth_env, client_id, _pkce())
    transaction_id = authorization.transaction_id
    assert transaction_id

    attacker_details = await _introspect(oauth_env, attacker_session, transaction_id, browser=False)
    attacker_decision = await _decision(
        oauth_env, attacker_session, transaction_id, False, browser=False
    )
    assert attacker_details.status_code == 403
    assert attacker_decision.status_code == 403
    assert (await _introspect(oauth_env, victim_session, transaction_id)).status_code == 200

    mixed_session = SimpleNamespace(
        access=victim_session.access,
        refresh=attacker_session.refresh,
    )
    mixed_decision = await _decision(oauth_env, mixed_session, transaction_id, True)
    assert mixed_decision.status_code == 401
    assert (await _introspect(oauth_env, victim_session, transaction_id)).status_code == 200

    caplog.clear()
    with caplog.at_level(logging.INFO):
        denied = await _decision(oauth_env, victim_session, transaction_id, False)
    assert denied.status_code == 200, denied.text
    query = parse_qs(urlparse(denied.json()["redirect_url"]).query)
    assert query["iss"] == [settings.mcp_oauth_issuer_url]
    assert transaction_id not in caplog.text
    assert (await _introspect(oauth_env, victim_session, transaction_id)).status_code == 404
    assert all("{transaction_id}" not in getattr(route, "path", "") for route in app.routes)


async def test_concurrent_refresh_rotation_returns_same_valid_successor(
    oauth_env: SimpleNamespace,
) -> None:
    user = await _create_user(oauth_env.db)
    issued = await _issue_oauth_tokens(oauth_env, user)
    client = await oauth_provider.get_client(issued.client_id)
    assert client is not None
    refresh = await oauth_provider.load_refresh_token(client, issued.refresh_token)
    assert refresh is not None

    first, second = await asyncio.gather(
        oauth_provider.exchange_refresh_token(client, refresh, ["mcp"]),
        oauth_provider.exchange_refresh_token(client, refresh, ["mcp"]),
    )
    assert first.access_token == second.access_token
    assert first.refresh_token == second.refresh_token
    assert await verify_mcp_access_token(first.access_token) is not None

    payload = _decode_mcp_token(issued.refresh_token, expected_type=OAUTH_REFRESH_TOKEN_TYPE)
    await oauth_env.redis.delete(_rotation_key(str(payload["jti"])))
    replay = await oauth_env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": issued.refresh_token,
            "client_id": issued.client_id,
        },
    )
    assert replay.status_code == 400
    assert await verify_mcp_access_token(first.access_token) is None


async def test_oauth_records_are_bounded_and_pending_stores_only_client_id(
    oauth_env: SimpleNamespace,
) -> None:
    registered = await oauth_env.client.post(
        "/api/auth/mcp/register",
        json={
            "redirect_uris": [_REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mcp",
            "client_name": "N" * 2000,
        },
    )
    assert registered.status_code == 201, registered.text
    client_id = registered.json()["client_id"]
    authorization = await _authorize(oauth_env, client_id, _pkce())
    assert authorization.transaction_id

    client_entry = oauth_env.redis.values[f"mcp:oauth:client:{client_id}"]
    transaction_entry = oauth_env.redis.values[
        f"mcp:oauth:transaction:{authorization.transaction_id}"
    ]
    client_raw, client_expires_at = client_entry
    transaction_raw, _expires_at = transaction_entry
    pending = json.loads(transaction_raw)
    assert pending["client_id"] == client_id
    assert "client" not in pending
    assert len(transaction_raw.encode()) < len(client_raw.encode())
    assert len(client_raw.encode()) <= 4096
    assert len(transaction_raw.encode()) <= 4096
    client_ttl = client_expires_at - time.time()
    assert _client_ttl_seconds() - 5 < client_ttl <= _client_ttl_seconds()
    assert client_ttl >= settings.mcp_oauth_refresh_token_expire_seconds
    assert client_ttl >= settings.jwt_refresh_token_expire_days * 24 * 3600

    oversized = await oauth_env.client.post(
        "/api/auth/mcp/register",
        json={
            "redirect_uris": [_REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mcp",
            "client_name": "N" * 5000,
        },
    )
    assert oversized.status_code == 400
    assert oversized.json()["error"] == "invalid_client_metadata"


async def test_oversized_authorization_transaction_is_rejected(
    oauth_env: SimpleNamespace,
) -> None:
    client_id = await _register_client(oauth_env)
    authorization = await _authorize(
        oauth_env,
        client_id,
        _pkce(),
        state="S" * 5000,
    )
    assert authorization.query["error"] == ["invalid_request"]
    assert authorization.query["iss"] == [settings.mcp_oauth_issuer_url]
    assert authorization.transaction_id is None
    assert not any(key.startswith("mcp:oauth:transaction:") for key in oauth_env.redis.values)


async def test_token_resource_mismatch_is_rejected_without_consuming_grant(
    oauth_env: SimpleNamespace,
) -> None:
    user = await _create_user(oauth_env.db)
    await oauth_env.db.commit()
    session = _session_tokens(user)
    client_id = await _register_client(oauth_env)
    pkce = _pkce()
    authorization = await _authorize(oauth_env, client_id, pkce)
    assert authorization.transaction_id
    approved = await _decision(oauth_env, session, authorization.transaction_id, True)
    assert approved.status_code == 200, approved.text
    code = parse_qs(urlparse(approved.json()["redirect_url"]).query)["code"][0]

    wrong_resource = await oauth_env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": pkce.verifier,
            "resource": "https://attacker.example/not-mcp",
        },
    )
    assert wrong_resource.status_code == 400
    assert wrong_resource.json()["error"] == "invalid_target"
    exchanged = await _exchange_code(oauth_env, client_id, code, pkce.verifier)
    assert exchanged.status_code == 200, exchanged.text

    refresh_token = exchanged.json()["refresh_token"]
    wrong_refresh_resource = await oauth_env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "resource": "https://attacker.example/not-mcp",
        },
    )
    assert wrong_refresh_resource.status_code == 400
    assert wrong_refresh_resource.json()["error"] == "invalid_target"
    refreshed = await oauth_env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    assert refreshed.status_code == 200, refreshed.text


async def test_concurrent_transactions_coexist_in_a_real_cookie_jar(
    oauth_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "frontend_url", "https://test")
    monkeypatch.setattr(settings, "mcp_public_origin", "https://test")
    monkeypatch.setattr(settings, "mcp_allowed_origins", "https://test")
    user = await _create_user(oauth_env.db)
    await oauth_env.db.commit()
    session = _session_tokens(user)
    client_id = await _register_client(oauth_env)
    pkce = _pkce()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as browser:
        browser.cookies.set("refresh_token", session.refresh, path="/")

        async def start_transaction(state: str) -> str:
            response = await browser.get(
                "/api/auth/mcp/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": _REDIRECT_URI,
                    "code_challenge": pkce.challenge,
                    "code_challenge_method": "S256",
                    "scope": "mcp",
                    "state": state,
                    "resource": settings.mcp_resource_url,
                },
                follow_redirects=False,
            )
            assert response.status_code == 302, response.text
            location = urlparse(response.headers["location"])
            return parse_qs(location.query)["transaction"][0]

        first = await start_transaction("first")
        second = await start_transaction("second")
        first_cookie = f"mcp_oauth_transaction_{first}"
        second_cookie = f"mcp_oauth_transaction_{second}"
        assert first_cookie != second_cookie
        cookie_names = {cookie.name for cookie in browser.cookies.jar}
        assert {first_cookie, second_cookie} <= cookie_names

        headers = _auth_headers(session)
        for transaction_id in (first, second):
            details = await browser.post(
                "/api/auth/mcp/transaction/introspect",
                headers=headers,
                json={"transaction_id": transaction_id},
            )
            assert details.status_code == 200, details.text

        first_decision = await browser.post(
            "/api/auth/mcp/transaction/decision",
            headers=headers,
            json={"transaction_id": first, "approve": True},
        )
        assert first_decision.status_code == 200, first_decision.text
        cookie_names = {cookie.name for cookie in browser.cookies.jar}
        assert first_cookie not in cookie_names
        assert second_cookie in cookie_names

        second_details = await browser.post(
            "/api/auth/mcp/transaction/introspect",
            headers=headers,
            json={"transaction_id": second},
        )
        assert second_details.status_code == 200, second_details.text
        second_decision = await browser.post(
            "/api/auth/mcp/transaction/decision",
            headers=headers,
            json={"transaction_id": second, "approve": False},
        )
        assert second_decision.status_code == 200, second_decision.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("redirect_uri", "https://client.example/other"),
        ("scopes", ["other"]),
        ("resource", ""),
    ],
)
async def test_decision_revalidates_pending_parameters_without_consumption(
    oauth_env: SimpleNamespace,
    field: str,
    value: object,
) -> None:
    user = await _create_user(oauth_env.db)
    await oauth_env.db.commit()
    session = _session_tokens(user)
    client_id = await _register_client(oauth_env)
    authorization = await _authorize(oauth_env, client_id, _pkce())
    transaction_id = authorization.transaction_id
    assert transaction_id
    key = f"mcp:oauth:transaction:{transaction_id}"
    raw = await oauth_env.redis.get(key)
    assert raw is not None
    pending = PendingAuthorization.model_validate_json(raw)
    data = pending.model_dump(mode="json")
    data["params"][field] = value
    tampered = PendingAuthorization.model_validate(data).model_dump_json()
    await oauth_env.redis.setex(key, 600, tampered)

    decision = await _decision(oauth_env, session, transaction_id, True)
    assert decision.status_code == 400, decision.text
    assert await oauth_env.redis.get(key) is not None


async def test_decision_reloads_client_without_consuming_transaction(
    oauth_env: SimpleNamespace,
) -> None:
    user = await _create_user(oauth_env.db)
    await oauth_env.db.commit()
    session = _session_tokens(user)
    client_id = await _register_client(oauth_env)
    authorization = await _authorize(oauth_env, client_id, _pkce())
    transaction_id = authorization.transaction_id
    assert transaction_id
    client_key = f"mcp:oauth:client:{client_id}"
    transaction_key = f"mcp:oauth:transaction:{transaction_id}"
    client_raw = await oauth_env.redis.get(client_key)
    assert client_raw is not None
    await oauth_env.redis.delete(client_key)

    rejected = await _decision(oauth_env, session, transaction_id, True)
    assert rejected.status_code == 400, rejected.text
    assert await oauth_env.redis.get(transaction_key) is not None

    await oauth_env.redis.setex(client_key, _client_ttl_seconds(), client_raw)
    accepted = await _decision(oauth_env, session, transaction_id, True)
    assert accepted.status_code == 200, accepted.text


async def test_invalid_session_does_not_consume_authorization_code(
    oauth_env: SimpleNamespace,
) -> None:
    user = await _create_user(oauth_env.db)
    await oauth_env.db.commit()
    session = _session_tokens(user)
    client_id = await _register_client(oauth_env)
    pkce = _pkce()
    authorization = await _authorize(oauth_env, client_id, pkce)
    assert authorization.transaction_id
    approved = await _decision(oauth_env, session, authorization.transaction_id, True)
    assert approved.status_code == 200, approved.text
    code = parse_qs(urlparse(approved.json()["redirect_url"]).query)["code"][0]
    code_key = f"mcp:oauth:code:{code}"

    await revoke_session(oauth_env.redis, session.session_id, 300)
    rejected = await _exchange_code(oauth_env, client_id, code, pkce.verifier)
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["error"] == "invalid_grant"
    assert await oauth_env.redis.get(code_key) is not None

    await oauth_env.redis.delete(f"auth:session_revoked:{session.session_id}")
    accepted = await _exchange_code(oauth_env, client_id, code, pkce.verifier)
    assert accepted.status_code == 200, accepted.text


async def test_refresh_expiry_is_rechecked_after_lock_wait(
    oauth_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _create_user(oauth_env.db)
    issued = await _issue_oauth_tokens(oauth_env, user)
    client = await oauth_provider.get_client(issued.client_id)
    assert client is not None
    refresh = await oauth_provider.load_refresh_token(client, issued.refresh_token)
    assert refresh is not None
    payload = _decode_mcp_token(issued.refresh_token, expected_type=OAUTH_REFRESH_TOKEN_TYPE)
    current_time = [time.time()]

    class ExpireOnEnterLock:
        def __init__(self, lock: asyncio.Lock) -> None:
            self.lock = lock

        async def __aenter__(self) -> "ExpireOnEnterLock":
            await self.lock.acquire()
            current_time[0] = float(payload["exp"]) + 1
            return self

        async def __aexit__(self, *_args: object) -> None:
            self.lock.release()

    def expiring_lock(name: str, **_kwargs: object) -> ExpireOnEnterLock:
        lock = oauth_env.redis.locks.setdefault(name, asyncio.Lock())
        return ExpireOnEnterLock(lock)

    with monkeypatch.context() as contextual:
        contextual.setattr(
            oauth_module, "time", SimpleNamespace(time=lambda: current_time[0])
        )
        contextual.setattr(oauth_env.redis, "lock", expiring_lock)
        with pytest.raises(TokenError) as caught:
            await oauth_provider.exchange_refresh_token(client, refresh, ["mcp"])
        assert caught.value.error == "invalid_grant"

    # The failed, expired attempt did not consume the still-valid real-time token.
    successor = await oauth_provider.exchange_refresh_token(client, refresh, ["mcp"])
    assert await verify_mcp_access_token(successor.access_token) is not None


async def test_successful_refresh_renews_client_metadata(
    oauth_env: SimpleNamespace,
) -> None:
    user = await _create_user(oauth_env.db)
    issued = await _issue_oauth_tokens(oauth_env, user)
    client_key = f"mcp:oauth:client:{issued.client_id}"
    raw = await oauth_env.redis.get(client_key)
    assert raw is not None
    await oauth_env.redis.setex(client_key, 60, raw)

    refreshed = await oauth_env.client.post(
        "/api/auth/mcp/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": issued.refresh_token,
            "client_id": issued.client_id,
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    _value, expires_at = oauth_env.redis.values[client_key]
    assert expires_at is not None
    assert _client_ttl_seconds() - 5 < expires_at - time.time() <= _client_ttl_seconds()


async def test_registration_rate_limit_uses_the_shared_limiter(
    oauth_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = MemoryStorage()
    strategy = FixedWindowRateLimiter(storage)
    monkeypatch.setattr(limiter, "_storage", storage)
    monkeypatch.setattr(limiter, "_limiter", strategy)
    monkeypatch.setattr(limiter, "enabled", True)
    payload = {
        "redirect_uris": [_REDIRECT_URI],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "mcp",
        "client_name": "Rate limited client",
    }

    responses = [
        await oauth_env.client.post("/api/auth/mcp/register", json=payload) for _ in range(6)
    ]
    assert [response.status_code for response in responses[:5]] == [201] * 5
    assert responses[5].status_code == 429


async def test_registration_global_limit_is_separate_from_source_limits(
    oauth_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", storage)
    monkeypatch.setattr(limiter, "_limiter", FixedWindowRateLimiter(storage))
    monkeypatch.setattr(limiter, "enabled", True)
    payload = {
        "redirect_uris": [_REDIRECT_URI],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "mcp",
    }

    responses = []
    for source in range(1, 102):
        response = await oauth_env.client.post(
            "/api/auth/mcp/register",
            json=payload,
            headers={"X-Forwarded-For": f"198.51.100.{source}"},
        )
        responses.append(response)
    assert [response.status_code for response in responses[:100]] == [201] * 100
    assert responses[100].status_code == 429


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_authorization_source_limit_covers_get_and_post(
    oauth_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    client_id = await _register_client(oauth_env)
    pkce = _pkce()
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": _REDIRECT_URI,
        "code_challenge": pkce.challenge,
        "code_challenge_method": "S256",
        "scope": "mcp",
        "resource": settings.mcp_resource_url,
    }
    storage = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", storage)
    monkeypatch.setattr(limiter, "_limiter", FixedWindowRateLimiter(storage))
    monkeypatch.setattr(limiter, "enabled", True)

    responses = []
    for _ in range(31):
        kwargs = {"params": params} if method == "GET" else {"data": params}
        response = await oauth_env.client.request(
            method, "/api/auth/mcp/authorize", follow_redirects=False, **kwargs
        )
        oauth_env.client.cookies.clear()
        responses.append(response)
    assert [response.status_code for response in responses[:30]] == [302] * 30
    assert responses[30].status_code == 429
