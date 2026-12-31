"""
Tests for the GDPR cleanup worker.

Bug fixed: gdpr_cleanup's User SELECT was silently returning 0 rows because
database.py registers a global soft-delete filter (do_orm_execute event) that
adds `User.deleted_at IS NULL` to all User queries.  The fix adds
`.execution_options(include_deleted=True)` to bypass the filter.

Testing strategy:
- Selection logic: patch hard_delete_user to capture which users were selected.
  (The internal session created by gdpr_cleanup uses async_session_factory, which
  the conftest patches to use the shared SQLite connection.  We avoid committing
  that session by stubbing out hard_delete_user.)
- hard_delete_user correctness: tested directly via db_session.
"""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User, UserRole
from app.workers.gdpr_cleanup import GDPR_RETENTION_DAYS, gdpr_cleanup


def _past(days: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


async def _make_user(db: AsyncSession, deleted_at: datetime | None = None) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex[:8]}@test.example",
        display_name="Test",
        role=UserRole.STUDENT,
        onboarded=True,
        gdpr_consent=True,
        deleted_at=deleted_at,
    )
    db.add(user)
    await db.flush()
    return user


async def test_gdpr_cleanup_selects_past_retention(db_session: AsyncSession) -> None:
    old = await _make_user(db_session, deleted_at=_past(GDPR_RETENTION_DAYS + 1))

    deleted_ids: list[uuid.UUID] = []

    async def capture(db: AsyncSession, user: User) -> None:
        deleted_ids.append(user.id)

    with patch("app.workers.gdpr_cleanup.hard_delete_user", side_effect=capture):
        await gdpr_cleanup({})

    assert old.id in deleted_ids


async def test_gdpr_cleanup_skips_recently_soft_deleted(db_session: AsyncSession) -> None:
    recent = await _make_user(db_session, deleted_at=_past(GDPR_RETENTION_DAYS - 1))

    deleted_ids: list[uuid.UUID] = []

    async def capture(db: AsyncSession, user: User) -> None:
        deleted_ids.append(user.id)

    with patch("app.workers.gdpr_cleanup.hard_delete_user", side_effect=capture):
        await gdpr_cleanup({})

    assert recent.id not in deleted_ids


async def test_gdpr_cleanup_skips_active_users(db_session: AsyncSession) -> None:
    active = await _make_user(db_session, deleted_at=None)

    deleted_ids: list[uuid.UUID] = []

    async def capture(db: AsyncSession, user: User) -> None:
        deleted_ids.append(user.id)

    with patch("app.workers.gdpr_cleanup.hard_delete_user", side_effect=capture):
        await gdpr_cleanup({})

    assert active.id not in deleted_ids


async def test_gdpr_cleanup_noop_when_no_eligible_users(db_session: AsyncSession) -> None:
    await _make_user(db_session, deleted_at=None)

    mock_hard_delete = AsyncMock()
    with patch("app.workers.gdpr_cleanup.hard_delete_user", mock_hard_delete):
        await gdpr_cleanup({})

    mock_hard_delete.assert_not_called()


async def test_gdpr_cleanup_handles_exactly_at_cutoff(db_session: AsyncSession) -> None:
    """User deleted exactly GDPR_RETENTION_DAYS ago is at/past the cutoff and must be purged."""
    boundary = await _make_user(db_session, deleted_at=_past(GDPR_RETENTION_DAYS))

    deleted_ids: list[uuid.UUID] = []

    async def capture(db: AsyncSession, user: User) -> None:
        deleted_ids.append(user.id)

    with patch("app.workers.gdpr_cleanup.hard_delete_user", side_effect=capture):
        await gdpr_cleanup({})

    assert boundary.id in deleted_ids


async def test_hard_delete_user_removes_user_row(db_session: AsyncSession) -> None:
    """hard_delete_user must delete the user from the DB."""
    from app.services.account_data import hard_delete_user

    user = await _make_user(db_session)
    await db_session.flush()

    with patch("app.core.storage.facade.delete_object", new_callable=AsyncMock):
        await hard_delete_user(db_session, user)
    await db_session.flush()

    result = (
        await db_session.execute(
            select(User).where(User.id == user.id).execution_options(include_deleted=True)
        )
    ).scalar_one_or_none()
    assert result is None


async def test_hard_delete_defers_owned_avatar_removal_until_database_commit(
    db_session: AsyncSession,
) -> None:
    """A failed user deletion transaction must not destroy the user's avatar."""
    from app.core.database.post_commit import PostCommitKey
    from app.services.account_data import hard_delete_user

    user = await _make_user(db_session)
    user.avatar_url = f"avatars/{user.id}/profile.webp"
    db_session.info[PostCommitKey.JOBS] = []
    delete = AsyncMock()

    with patch("app.core.storage.facade.delete_object", delete):
        await hard_delete_user(db_session, user)

    delete.assert_not_awaited()
    assert ("delete_storage_objects", [user.avatar_url]) in db_session.info[PostCommitKey.JOBS]


async def test_one_failing_account_does_not_stop_the_others(db_session: AsyncSession) -> None:
    broken = await _make_user(db_session, deleted_at=_past(GDPR_RETENTION_DAYS + 1))
    other = await _make_user(db_session, deleted_at=_past(GDPR_RETENTION_DAYS + 1))
    purged: list[uuid.UUID] = []

    async def purge(db: AsyncSession, user: User) -> None:
        if user.id == broken.id:
            raise RuntimeError("boom")
        purged.append(user.id)

    with (
        patch("app.workers.gdpr_cleanup.hard_delete_user", side_effect=purge),
        pytest.raises(RuntimeError, match="1 of 2"),
    ):
        await gdpr_cleanup({})

    assert purged == [other.id]


async def test_hard_delete_withdraws_likes_and_refreshes_search(db_session: AsyncSession) -> None:
    from app.core.database.post_commit import PostCommitKey
    from app.models.directory import Directory, DirectoryLike, DirectoryType
    from app.models.material import Material, MaterialLike
    from app.services.account_data import hard_delete_user

    user = await _make_user(db_session)
    directory = Directory(name="Maths", slug="maths", type=DirectoryType.FOLDER, like_count=2)
    db_session.add(directory)
    await db_session.flush()
    written, liked = (
        Material(title=t, slug=t, type="document", directory_id=directory.id, like_count=n)
        for t, n in (("written", 0), ("liked", 3))
    )
    written.author_id = user.id
    db_session.add_all([written, liked])
    await db_session.flush()
    db_session.add_all(
        [
            MaterialLike(user_id=user.id, material_id=liked.id),
            DirectoryLike(user_id=user.id, directory_id=directory.id),
        ]
    )
    await db_session.flush()
    db_session.info[PostCommitKey.JOBS] = []

    await hard_delete_user(db_session, user)

    await db_session.refresh(liked)
    await db_session.refresh(directory)
    assert (liked.like_count, directory.like_count) == (2, 1)
    jobs = db_session.info[PostCommitKey.JOBS]
    assert ("index_materials_batch", [str(written.id)]) in jobs
    assert ("index_materials_batch", [str(liked.id)]) in jobs
    assert ("index_directories_batch", [str(directory.id)]) in jobs


async def test_renaming_refreshes_the_authors_documents_in_search(
    db_session: AsyncSession,
) -> None:
    from app.core.database.post_commit import PostCommitKey
    from app.models.material import Material
    from app.services.user import update_user_profile

    user = await _make_user(db_session)
    named = Material(title="Named", slug="named", type="document", author_id=user.id)
    hidden = Material(
        title="Hidden", slug="hidden", type="document", author_id=user.id, is_anonymous=True
    )
    db_session.add_all([named, hidden])
    await db_session.flush()
    db_session.info[PostCommitKey.JOBS] = []

    await update_user_profile(db_session, user, display_name="Test")
    assert db_session.info[PostCommitKey.JOBS] == []
    await update_user_profile(db_session, user, display_name="Renamed")
    assert db_session.info[PostCommitKey.JOBS] == [("index_materials_batch", [str(named.id)])]
