from typing import Any
from unittest.mock import patch

import pytest
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.config import settings

TRUSTED_NGINX = ["127.0.0.1", "::1", "10.233.254.10", "10.233.255.10"]


async def _resolved_client(peer: str, forwarded_for: str) -> str:
    captured: dict[str, Any] = {}

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        captured["client"] = scope["client"]

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message: dict[str, Any]) -> None:
        return None

    with patch.object(settings, "trusted_proxy_hosts", ",".join(TRUSTED_NGINX)):
        trusted_hosts = settings.trusted_proxy_hosts_list
    middleware = ProxyHeadersMiddleware(app, trusted_hosts=trusted_hosts)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [(b"x-forwarded-for", forwarded_for.encode())],
        "client": (peer, 12345),
        "server": ("testserver", 80),
    }
    await middleware(scope, receive, send)  # type: ignore[arg-type]
    return captured["client"][0]


def test_app_registers_configured_proxy_trust_boundaries() -> None:
    from app.main import app

    registered = next(
        middleware for middleware in app.user_middleware if middleware.cls is ProxyHeadersMiddleware
    )
    assert registered.kwargs["trusted_hosts"] == settings.trusted_proxy_hosts_list


@pytest.mark.asyncio
async def test_untrusted_internal_peer_cannot_spoof_forwarded_for() -> None:
    assert await _resolved_client("10.0.0.8", "198.51.100.24, 10.0.0.8") == "10.0.0.8"


@pytest.mark.asyncio
@pytest.mark.parametrize("nginx_ip", ["10.233.254.10", "10.233.255.10"])
async def test_exact_nginx_peer_uses_the_rightmost_untrusted_client(nginx_ip: str) -> None:
    # nginx append le pair réel à droite ; une valeur injectée à gauche ne gagne pas.
    assert await _resolved_client(nginx_ip, "198.51.100.24, 203.0.113.10") == "203.0.113.10"
