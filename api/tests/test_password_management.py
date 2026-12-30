import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.security.security import create_access_token
from app.models.user import User, UserRole
from app.services.auth import get_password_hash


def _auth_headers(user: User) -> dict[str, str]:
    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def reset_email() -> Iterator[AsyncMock]:
    """Replace the mail sender and make its retries immediate."""
    with (
        patch("app.routers.auth.send_password_reset_email", new_callable=AsyncMock) as sender,
        patch("app.routers.auth._PASSWORD_RESET_EMAIL_DELAYS", (0, 0)),
    ):
        yield sender


def _sent_reset_link(reset_email: AsyncMock) -> str:
    assert reset_email.await_args is not None
    _email, reset_link = reset_email.await_args.args
    return reset_link


async def test_passwordless_user_can_create_password_and_use_classic_login(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
) -> None:
    user = User(
        email="passwordless@example.com",
        role=UserRole.STUDENT,
        onboarded=True,
        auto_approve=True,
    )
    db_session.add(user)
    await db_session.flush()

    with patch.object(settings, "classic_auth_enabled", True):
        created = await client.post(
            "/api/auth/password",
            headers=_auth_headers(user),
            json={"password": "a-new-secure-password"},
        )

        assert created.status_code == 200
        assert created.json() == {"message": "Password created"}

        me = await client.get("/api/users/me", headers=_auth_headers(user))
        assert me.status_code == 200
        assert me.json()["has_password"] is True

        login = await client.post(
            "/api/auth/login",
            json={"email": user.email, "password": "a-new-secure-password"},
        )

    assert login.status_code == 200
    assert login.json()["user"]["email"] == user.email


async def test_forgotten_password_can_be_reset_and_invalidates_old_sessions(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
    reset_email: AsyncMock,
) -> None:
    user = User(
        email="forgotten@example.com",
        role=UserRole.STUDENT,
        onboarded=True,
        auto_approve=True,
        password_hash=get_password_hash("the-old-password"),
    )
    db_session.add(user)
    await db_session.flush()
    old_headers = _auth_headers(user)

    with patch.object(settings, "classic_auth_enabled", True):
        requested = await client.post(
            "/api/auth/password-reset/request",
            json={"email": user.email},
        )
        assert requested.status_code == 200
        assert requested.json() == {
            "message": "If an account exists, a password reset link has been sent"
        }

        reset_link = _sent_reset_link(reset_email)
        reset_token = reset_link.split("#token=", 1)[1]
        confirmed = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": reset_token, "password": "the-new-secure-password"},
        )

        assert confirmed.status_code == 200
        assert confirmed.json() == {"message": "Password reset"}
        new_login = await client.post(
            "/api/auth/login",
            json={"email": user.email, "password": "the-new-secure-password"},
        )
        assert new_login.status_code == 200
        assert (
            await client.post(
                "/api/auth/login",
                json={"email": user.email, "password": "the-old-password"},
            )
        ).status_code == 401
        assert (await client.get("/api/users/me", headers=old_headers)).status_code == 401


async def test_password_creation_cannot_overwrite_existing_password(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
) -> None:
    user = User(
        email="configured@example.com",
        role=UserRole.STUDENT,
        onboarded=True,
        auto_approve=True,
        password_hash=get_password_hash("existing-password"),
    )
    db_session.add(user)
    await db_session.flush()

    with patch.object(settings, "classic_auth_enabled", True):
        response = await client.post(
            "/api/auth/password",
            headers=_auth_headers(user),
            json={"password": "replacement-password"},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "This account already has a password"


async def test_password_reset_request_does_not_disclose_unknown_account(
    client: AsyncClient,
    fake_redis_setup,
    reset_email: AsyncMock,
) -> None:
    with patch.object(settings, "classic_auth_enabled", True):
        response = await client.post(
            "/api/auth/password-reset/request",
            json={"email": "missing@example.com"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "message": "If an account exists, a password reset link has been sent"
    }
    reset_email.assert_not_awaited()


async def test_password_reset_token_is_single_use(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
    reset_email: AsyncMock,
) -> None:
    user = User(
        email="single-use@example.com",
        role=UserRole.STUDENT,
        onboarded=True,
        auto_approve=True,
    )
    db_session.add(user)
    await db_session.flush()

    with patch.object(settings, "classic_auth_enabled", True):
        await client.post(
            "/api/auth/password-reset/request",
            json={"email": user.email},
        )
        token = _sent_reset_link(reset_email).split("#token=", 1)[1]

        first = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": token, "password": "first-secure-password"},
        )
        replay = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": token, "password": "second-secure-password"},
        )

    assert first.status_code == 200
    assert replay.status_code == 400
    assert replay.json()["detail"] == "Invalid or expired password reset link"


async def test_new_password_reset_link_supersedes_the_previous_link(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
    reset_email: AsyncMock,
) -> None:
    user = User(
        email="superseded-reset@example.com",
        role=UserRole.STUDENT,
        onboarded=True,
        auto_approve=True,
    )
    db_session.add(user)
    await db_session.flush()

    with patch.object(settings, "classic_auth_enabled", True):
        await client.post("/api/auth/password-reset/request", json={"email": user.email})
        first_token = _sent_reset_link(reset_email).split("#token=", 1)[1]
        await client.post("/api/auth/password-reset/request", json={"email": user.email})
        second_token = _sent_reset_link(reset_email).split("#token=", 1)[1]

        stale = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": first_token, "password": "stale-secure-password"},
        )
        current = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": second_token, "password": "current-secure-password"},
        )

    assert first_token != second_token
    assert stale.status_code == 400
    assert current.status_code == 200


async def test_password_reset_email_is_retried(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
    reset_email: AsyncMock,
) -> None:
    db_session.add(User(email="retried@example.com", role=UserRole.STUDENT, onboarded=True))
    await db_session.flush()
    reset_email.side_effect = [ConnectionError("SMTP down"), None]

    with patch.object(settings, "classic_auth_enabled", True):
        await client.post("/api/auth/password-reset/request", json={"email": "retried@example.com"})

    assert reset_email.await_count == 2


async def test_failed_password_reset_email_is_neither_disclosed_nor_logged(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
    reset_email: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    email = "undeliverable@example.com"
    db_session.add(User(email=email, role=UserRole.STUDENT, onboarded=True))
    await db_session.flush()
    reset_email.side_effect = ConnectionError(f"recipient {email} refused")

    with (
        patch.object(settings, "classic_auth_enabled", True),
        caplog.at_level(logging.DEBUG, logger="app.routers.auth"),
    ):
        known = await client.post("/api/auth/password-reset/request", json={"email": email})
        unknown = await client.post(
            "/api/auth/password-reset/request", json={"email": "missing@example.com"}
        )

    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
    assert reset_email.await_count == 3
    router_logs = "\n".join(r.getMessage() for r in caplog.records if r.name == "app.routers.auth")
    assert "ConnectionError" in router_logs
    assert email not in router_logs
    assert _sent_reset_link(reset_email) not in router_logs


async def test_password_management_is_unavailable_when_classic_login_is_disabled(
    client: AsyncClient,
    db_session: AsyncSession,
    fake_redis_setup,
) -> None:
    user = User(
        email="disabled-classic@example.com",
        role=UserRole.STUDENT,
        onboarded=True,
        auto_approve=True,
    )
    db_session.add(user)
    await db_session.flush()

    with patch.object(settings, "classic_auth_enabled", False):
        create = await client.post(
            "/api/auth/password",
            headers=_auth_headers(user),
            json={"password": "a-secure-password"},
        )
        request = await client.post(
            "/api/auth/password-reset/request",
            json={"email": user.email},
        )

    assert create.status_code == 401
    assert request.status_code == 401
