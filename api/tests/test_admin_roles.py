"""Tests for role-based access control on /api/moderator and /api/admin routes."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import GUEST_EMAIL, User, UserRole


async def _make_user(db: AsyncSession, role: UserRole) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{role.value}_{uuid.uuid4().hex[:6]}@example.com",
        display_name=role.value.capitalize(),
        role=role,
        onboarded=True,
        gdpr_consent=True,
    )
    db.add(user)
    await db.flush()
    return user


def _auth(user: User) -> dict[str, str]:
    from app.core.security.security import create_access_token

    token, _ = create_access_token(str(user.id), user.role.value, user.email)
    return {"Authorization": f"Bearer {token}"}


# ── /api/moderator routes ─────────────────────────────────────────────────────


@pytest.mark.parametrize("role", [UserRole.MODERATOR, UserRole.BUREAU, UserRole.VIEUX])
async def test_moderator_stats_allowed(
    client: AsyncClient, db_session: AsyncSession, role: UserRole
) -> None:
    user = await _make_user(db_session, role)
    r = await client.get("/api/moderator/stats", headers=_auth(user))
    assert r.status_code == 200
    data = r.json()
    assert "user_count" in data
    assert "material_count" in data


async def test_moderator_stats_student_forbidden(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _make_user(db_session, UserRole.STUDENT)
    r = await client.get("/api/moderator/stats", headers=_auth(user))
    assert r.status_code == 403


async def test_moderator_stats_unauthenticated(client: AsyncClient) -> None:
    r = await client.get("/api/moderator/stats")
    assert r.status_code == 401


@pytest.mark.parametrize("role", [UserRole.MODERATOR, UserRole.BUREAU, UserRole.VIEUX])
async def test_moderator_directories_allowed(
    client: AsyncClient, db_session: AsyncSession, role: UserRole
) -> None:
    user = await _make_user(db_session, role)
    r = await client.get("/api/moderator/directories", headers=_auth(user))
    assert r.status_code == 200
    assert isinstance(r.json(), list)


async def test_moderator_directories_student_forbidden(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _make_user(db_session, UserRole.STUDENT)
    r = await client.get("/api/moderator/directories", headers=_auth(user))
    assert r.status_code == 403


@pytest.mark.parametrize("role", [UserRole.MODERATOR, UserRole.BUREAU, UserRole.VIEUX])
async def test_moderator_featured_list_allowed(
    client: AsyncClient, db_session: AsyncSession, role: UserRole
) -> None:
    user = await _make_user(db_session, role)
    r = await client.get("/api/moderator/featured", headers=_auth(user))
    assert r.status_code == 200
    assert isinstance(r.json(), list)


async def test_moderator_featured_student_forbidden(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _make_user(db_session, UserRole.STUDENT)
    r = await client.get("/api/moderator/featured", headers=_auth(user))
    assert r.status_code == 403


# ── /api/admin routes (BUREAU/VIEUX only) ────────────────────────────────────


@pytest.mark.parametrize("role", [UserRole.BUREAU, UserRole.VIEUX])
async def test_admin_users_list_allowed(
    client: AsyncClient, db_session: AsyncSession, role: UserRole
) -> None:
    user = await _make_user(db_session, role)
    r = await client.get("/api/admin/users", headers=_auth(user))
    assert r.status_code == 200
    data = r.json()
    assert "items" in data
    assert "total" in data


async def test_admin_users_list_moderator_forbidden(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _make_user(db_session, UserRole.MODERATOR)
    r = await client.get("/api/admin/users", headers=_auth(user))
    assert r.status_code == 403


async def test_admin_users_list_student_forbidden(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await _make_user(db_session, UserRole.STUDENT)
    r = await client.get("/api/admin/users", headers=_auth(user))
    assert r.status_code == 403


@pytest.mark.parametrize("role", [UserRole.BUREAU, UserRole.VIEUX])
async def test_admin_update_role_allowed(
    client: AsyncClient, db_session: AsyncSession, role: UserRole
) -> None:
    admin = await _make_user(db_session, role)
    target = await _make_user(db_session, UserRole.STUDENT)
    r = await client.patch(
        f"/api/admin/users/{target.id}/role?role=moderator",
        headers=_auth(admin),
    )
    assert r.status_code == 200
    assert r.json()["role"] == "moderator"


async def test_admin_update_role_moderator_forbidden(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    mod = await _make_user(db_session, UserRole.MODERATOR)
    target = await _make_user(db_session, UserRole.STUDENT)
    r = await client.patch(
        f"/api/admin/users/{target.id}/role?role=moderator",
        headers=_auth(mod),
    )
    assert r.status_code == 403


async def test_admin_update_role_invalid_role(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _make_user(db_session, UserRole.BUREAU)
    target = await _make_user(db_session, UserRole.STUDENT)
    r = await client.patch(
        f"/api/admin/users/{target.id}/role?role=superadmin",
        headers=_auth(admin),
    )
    assert r.status_code == 400


async def test_admin_update_role_not_found(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = await _make_user(db_session, UserRole.BUREAU)
    fake_id = uuid.uuid4()
    r = await client.patch(
        f"/api/admin/users/{fake_id}/role?role=moderator",
        headers=_auth(admin),
    )
    assert r.status_code == 404


@pytest.mark.parametrize("role", [UserRole.BUREAU, UserRole.VIEUX])
async def test_admin_dlq_list_allowed(
    client: AsyncClient, db_session: AsyncSession, role: UserRole
) -> None:
    admin = await _make_user(db_session, role)
    r = await client.get("/api/admin/dlq", headers=_auth(admin))
    assert r.status_code == 200
    data = r.json()
    assert "items" in data


async def test_admin_dlq_moderator_forbidden(client: AsyncClient, db_session: AsyncSession) -> None:
    mod = await _make_user(db_session, UserRole.MODERATOR)
    r = await client.get("/api/admin/dlq", headers=_auth(mod))
    assert r.status_code == 403


async def test_admin_dlq_student_forbidden(client: AsyncClient, db_session: AsyncSession) -> None:
    student = await _make_user(db_session, UserRole.STUDENT)
    r = await client.get("/api/admin/dlq", headers=_auth(student))
    assert r.status_code == 403


async def test_admin_dlq_retry_not_found(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = await _make_user(db_session, UserRole.BUREAU)
    fake_id = uuid.uuid4()
    r = await client.post(f"/api/admin/dlq/{fake_id}/retry", headers=_auth(admin))
    assert r.status_code == 404


async def test_admin_dlq_dismiss_not_found(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = await _make_user(db_session, UserRole.BUREAU)
    fake_id = uuid.uuid4()
    r = await client.post(f"/api/admin/dlq/{fake_id}/dismiss", headers=_auth(admin))
    assert r.status_code == 404


# ── Old /api/admin endpoints now return 404 (removed) ────────────────────────


async def test_old_admin_stats_gone(client: AsyncClient, db_session: AsyncSession) -> None:
    """GET /api/admin/stats was moved to /api/moderator/stats."""
    admin = await _make_user(db_session, UserRole.BUREAU)
    r = await client.get("/api/admin/stats", headers=_auth(admin))
    assert r.status_code == 404


async def test_old_admin_directories_gone(client: AsyncClient, db_session: AsyncSession) -> None:
    """GET /api/admin/directories was moved to /api/moderator/directories."""
    admin = await _make_user(db_session, UserRole.BUREAU)
    r = await client.get("/api/admin/directories", headers=_auth(admin))
    assert r.status_code == 404


async def test_admin_cannot_demote_final_administrator(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = User(
        email="last-admin@example.com",
        display_name="Last Admin",
        role=UserRole.BUREAU,
        onboarded=True,
    )
    db_session.add(admin)
    await db_session.commit()

    response = await client.patch(
        f"/api/admin/users/{admin.id}/role?role=student",
        headers=_auth(admin),
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "LAST_ADMIN_REQUIRED"

    await db_session.refresh(admin)
    assert admin.role == UserRole.BUREAU


@pytest.mark.parametrize("operation", ["promote", "delete", "approve", "reject"])
async def test_admin_user_mutations_revalidate_stale_actor(
    db_session: AsyncSession, operation: str
) -> None:
    """A dependency-authorized admin must be revalidated inside the authority lock."""
    from app.core.common.exceptions import ForbiddenError
    from app.routers.admin import (
        admin_approve_user,
        admin_delete_user,
        admin_reject_user,
        admin_update_role,
    )

    actor = await _make_user(db_session, UserRole.BUREAU)
    target_role = UserRole.PENDING if operation in {"approve", "reject"} else UserRole.STUDENT
    target = await _make_user(db_session, target_role)

    # Emulate another transaction revoking the actor after the FastAPI dependency
    # admitted the request, while keeping this session's ORM actor intentionally stale.
    await db_session.execute(
        update(User).where(User.id == actor.id).values(role=UserRole.STUDENT),
        execution_options={"synchronize_session": False},
    )
    assert actor.role == UserRole.BUREAU

    with pytest.raises(ForbiddenError, match="authority was revoked"):
        if operation == "promote":
            await admin_update_role(
                user_id=target.id,
                _user=actor,
                db=db_session,
                role=UserRole.BUREAU.value,
            )
        elif operation == "delete":
            await admin_delete_user(user_id=target.id, _user=actor, db=db_session)
        elif operation == "approve":
            await admin_approve_user(user_id=target.id, _user=actor, db=db_session)
        else:
            await admin_reject_user(user_id=target.id, _user=actor, db=db_session, reason=None)

    current_target = await db_session.get(User, target.id)
    assert current_target is not None
    assert current_target.role == target_role


async def test_admin_reject_rechecks_pending_state_after_authority_lock(
    db_session: AsyncSession,
) -> None:
    """A stale PENDING ORM object cannot delete an account approved in the meantime."""
    from app.core.common.exceptions import BadRequestError
    from app.routers.admin import admin_reject_user

    actor = await _make_user(db_session, UserRole.BUREAU)
    target = await _make_user(db_session, UserRole.PENDING)

    await db_session.execute(
        update(User).where(User.id == target.id).values(role=UserRole.STUDENT),
        execution_options={"synchronize_session": False},
    )
    assert target.role == UserRole.PENDING

    with pytest.raises(BadRequestError, match="not pending approval"):
        await admin_reject_user(user_id=target.id, _user=actor, db=db_session, reason=None)

    current_target = await db_session.get(User, target.id)
    assert current_target is not None
    assert current_target.role == UserRole.STUDENT


async def test_role_promotion_rotates_target_auth_generation(db_session: AsyncSession) -> None:
    from app.routers.admin import admin_update_role
    from app.services.auth import token_matches_auth_generation

    actor = await _make_user(db_session, UserRole.BUREAU)
    target = await _make_user(db_session, UserRole.STUDENT)
    stale_payload = {"gen": target.auth_generation}

    await admin_update_role(
        user_id=target.id,
        _user=actor,
        db=db_session,
        role=UserRole.MODERATOR.value,
    )

    assert target.role == UserRole.MODERATOR
    assert target.auth_generation == 1
    assert token_matches_auth_generation(stale_payload, target) is False


async def test_pending_approval_rotates_target_auth_generation(db_session: AsyncSession) -> None:
    from app.routers.admin import admin_approve_user
    from app.services.auth import token_matches_auth_generation

    actor = await _make_user(db_session, UserRole.BUREAU)
    target = await _make_user(db_session, UserRole.PENDING)
    stale_payload = {"gen": target.auth_generation}

    await admin_approve_user(user_id=target.id, _user=actor, db=db_session)

    assert target.role == UserRole.STUDENT
    assert target.auth_generation == 1
    assert token_matches_auth_generation(stale_payload, target) is False


async def test_admin_overview_moderator_allowed_with_filtered_fields(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    mod = await _make_user(db_session, UserRole.MODERATOR)
    r = await client.get("/api/admin/overview", headers=_auth(mod))
    assert r.status_code == 200
    data = r.json()
    assert "attention" in data
    assert data["attention"]["pending_users"] == 0
    assert data["attention"]["failed_jobs"] == 0
    assert data["recent"]["pending_users"] == []


async def test_admin_overview_bureau_allowed_full_fields(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    bureau = await _make_user(db_session, UserRole.BUREAU)
    r = await client.get("/api/admin/overview", headers=_auth(bureau))
    assert r.status_code == 200
    data = r.json()
    assert "attention" in data
    assert "content" in data
    assert "recent" in data


@pytest.mark.parametrize("role", [UserRole.MODERATOR, UserRole.BUREAU, UserRole.VIEUX])
async def test_admin_content_staff_allowed(
    client: AsyncClient, db_session: AsyncSession, role: UserRole
) -> None:
    staff = await _make_user(db_session, role)
    r = await client.get("/api/admin/content", headers=_auth(staff))
    assert r.status_code == 200
    assert "items" in r.json()


async def test_admin_content_student_forbidden(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    student = await _make_user(db_session, UserRole.STUDENT)
    r = await client.get("/api/admin/content", headers=_auth(student))
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_admin_dlq_retry_refused_when_quarantine_object_is_gone(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models.dead_letter import DeadLetterJob

    async def _missing(_key: str) -> bool:
        return False

    monkeypatch.setattr("app.core.storage.facade.object_exists", _missing)
    admin = await _make_user(db_session, UserRole.BUREAU)
    job = DeadLetterJob(
        job_name="process_upload",
        upload_id="gone",
        payload={"quarantine_key": "quarantine/u/gone/file.pdf"},
        attempts=3,
    )
    db_session.add(job)
    await db_session.commit()

    r = await client.post(f"/api/admin/dlq/{job.id}/retry", headers=_auth(admin))

    assert r.status_code == 409
    await db_session.refresh(job)
    assert job.resolved_at is None


# ── The guest role belongs to the shared guest account only ───────────────────


async def _make_shared_guest(db: AsyncSession) -> User:
    guest = await _make_user(db, UserRole.GUEST)
    guest.email = GUEST_EMAIL
    await db.flush()
    return guest


async def test_nobody_can_be_given_the_guest_role(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _make_user(db_session, UserRole.BUREAU)
    student = await _make_user(db_session, UserRole.STUDENT)
    await db_session.commit()

    single = await client.patch(
        f"/api/admin/users/{student.id}/role?role=guest", headers=_auth(admin)
    )
    bulk = await client.post(
        "/api/admin/users/bulk",
        json={"user_ids": [str(student.id)], "action": "set_role", "role": "guest"},
        headers=_auth(admin),
    )

    assert (single.status_code, bulk.status_code) == (400, 400)
    await db_session.refresh(student)
    assert student.role == UserRole.STUDENT


async def test_the_shared_guest_account_cannot_be_changed_or_deleted(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _make_user(db_session, UserRole.BUREAU)
    guest = await _make_shared_guest(db_session)
    await db_session.commit()

    role = await client.patch(
        f"/api/admin/users/{guest.id}/role?role=student", headers=_auth(admin)
    )
    delete = await client.delete(f"/api/admin/users/{guest.id}", headers=_auth(admin))
    bulk = await client.post(
        "/api/admin/users/bulk",
        json={"user_ids": [str(guest.id)], "action": "delete"},
        headers=_auth(admin),
    )

    assert (role.status_code, delete.status_code) == (400, 400)
    assert bulk.json()["skipped_count"] == 1
    await db_session.refresh(guest)
    assert guest.role == UserRole.GUEST


async def test_a_person_wrongly_given_the_guest_role_can_get_another(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _make_user(db_session, UserRole.BUREAU)
    person = await _make_user(db_session, UserRole.GUEST)
    r = await client.patch(f"/api/admin/users/{person.id}/role?role=student", headers=_auth(admin))
    assert r.status_code == 200
