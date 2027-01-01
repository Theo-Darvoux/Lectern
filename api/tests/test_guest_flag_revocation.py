"""Disabling guest access revokes already-issued guest credentials.

Tokens minted while ``guest_access_enabled`` is on must stop working for
bearer, browser_read cookie and refresh as soon as the flag turns off.
"""

import uuid
from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.security.security import BROWSER_READ_COOKIE
from app.models.user import GUEST_EMAIL, User, UserRole


def _cookie_value(response: Any, name: str) -> str:
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{name}="):
            return header.split(";", 1)[0].split("=", 1)[1]
    raise AssertionError(f"cookie {name!r} not set on the response")


async def _create_shared_guest(db_session: AsyncSession) -> User:
    guest = User(
        id=uuid.uuid4(),
        email=GUEST_EMAIL,
        display_name="Guest",
        role=UserRole.GUEST,
        onboarded=True,
        gdpr_consent=True,
    )
    db_session.add(guest)
    await db_session.flush()
    return guest


@pytest.mark.asyncio
async def test_flag_off_revokes_bearer_browser_read_and_refresh(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _create_shared_guest(db_session)
    await db_session.commit()

    # Emission while guest access is enabled.
    with patch.object(settings, "guest_access_enabled", True):
        issued = await client.post("/api/auth/guest")
    assert issued.status_code == 200, issued.text
    access_token = issued.json()["access_token"]
    browser_read = _cookie_value(issued, BROWSER_READ_COOKIE)
    refresh = _cookie_value(issued, "refresh_token")

    # Flag turned off afterwards: every already-issued credential is refused.
    with patch.object(settings, "guest_access_enabled", False):
        bearer = await client.get(
            "/api/users/me", headers={"Authorization": f"Bearer {access_token}"}
        )
        assert bearer.status_code == 401
        assert bearer.json().get("error_code") == "GUEST_ACCESS_DISABLED"

        browser = await client.get(
            "/api/openapi.json", headers={"Cookie": f"{BROWSER_READ_COOKIE}={browser_read}"}
        )
        assert browser.status_code == 401
        assert browser.json().get("error_code") == "GUEST_ACCESS_DISABLED"

        refreshed = await client.post(
            "/api/auth/refresh",
            headers={"Cookie": f"refresh_token={refresh}", "x-client-id": "test-client"},
        )
        assert refreshed.status_code == 401

    # Cleanup: re-enabling the flag restores the still-valid credentials.
    with patch.object(settings, "guest_access_enabled", True):
        restored = await client.get(
            "/api/users/me", headers={"Authorization": f"Bearer {access_token}"}
        )
        assert restored.status_code == 200
        browser_ok = await client.get(
            "/api/openapi.json", headers={"Cookie": f"{BROWSER_READ_COOKIE}={browser_read}"}
        )
        assert browser_ok.status_code == 200


@pytest.mark.asyncio
async def test_flag_off_does_not_affect_non_guest_users(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        display_name="Student",
        role=UserRole.STUDENT,
        onboarded=True,
        gdpr_consent=True,
    )
    db_session.add(user)
    await db_session.commit()

    from app.core.security.security import create_access_token

    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    with patch.object(settings, "guest_access_enabled", False):
        response = await client.get("/api/users/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
