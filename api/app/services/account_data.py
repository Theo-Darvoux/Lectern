"""GDPR export and erasure of one user's account."""

import typing
import uuid

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database.post_commit import PostCommitKey, add_post_commit_job
from app.models.annotation import Annotation
from app.models.collection import Collection, CollectionItem
from app.models.comment import Comment
from app.models.directory import Directory, DirectoryFavourite, DirectoryLike
from app.models.flag import Flag
from app.models.material import Material, MaterialFavourite, MaterialLike
from app.models.notification import Notification
from app.models.pull_request import PRComment, PullRequest
from app.models.upload import Upload
from app.models.user import User
from app.models.view_history import ViewHistory
from app.services.auth import ensure_admin_removal_safe
from app.services.pr import cancel_open_prs_of_author
from app.services.search_documents import reindex_materials_of_author


async def export_user_data(db: AsyncSession, user: User) -> dict[str, typing.Any]:
    uid = user.id

    prs_result = await db.execute(select(PullRequest).where(PullRequest.author_id == uid))
    prs = prs_result.scalars().all()

    annotations_result = await db.execute(select(Annotation).where(Annotation.author_id == uid))
    annotations = annotations_result.scalars().all()

    comments_result = await db.execute(select(Comment).where(Comment.author_id == uid))
    comments = comments_result.scalars().all()

    pr_comments_result = await db.execute(select(PRComment).where(PRComment.author_id == uid))
    pr_comments = pr_comments_result.scalars().all()

    flags_result = await db.execute(select(Flag).where(Flag.reporter_id == uid))
    flags = flags_result.scalars().all()

    notifications_result = await db.execute(select(Notification).where(Notification.user_id == uid))
    notifications = notifications_result.scalars().all()

    view_history_result = await db.execute(select(ViewHistory).where(ViewHistory.user_id == uid))
    view_history = view_history_result.scalars().all()

    favourites_result = await db.execute(
        select(MaterialFavourite).where(MaterialFavourite.user_id == uid)
    )
    favourites = favourites_result.scalars().all()
    directory_favourites = (
        await db.scalars(select(DirectoryFavourite).where(DirectoryFavourite.user_id == uid))
    ).all()
    collections = (await db.scalars(select(Collection).where(Collection.user_id == uid))).all()
    collection_items = (
        await db.scalars(
            select(CollectionItem)
            .join(Collection, Collection.id == CollectionItem.collection_id)
            .where(Collection.user_id == uid)
        )
    ).all()
    items_by_collection: dict[uuid.UUID, list[CollectionItem]] = {}
    for item in collection_items:
        items_by_collection.setdefault(item.collection_id, []).append(item)

    return {
        "profile": {
            "id": str(user.id),
            "email": user.email,
            "display_name": user.display_name,
            "bio": user.bio,
            "academic_year": user.academic_year,
            "role": user.role.value,
            "avatar_url": user.avatar_url,
            "created_at": user.created_at.isoformat(),
            "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
            "auto_approve": user.auto_approve,
            "is_flagged": user.is_flagged,
        },
        "consent": {
            "gdpr_consent": user.gdpr_consent,
            "gdpr_consent_at": user.gdpr_consent_at.isoformat() if user.gdpr_consent_at else None,
        },
        "pull_requests": [
            {"id": str(pr.id), "title": pr.title, "type": pr.type, "status": pr.status.value}
            for pr in prs
        ],
        "annotations": [
            {"id": str(a.id), "body": a.body, "material_id": str(a.material_id)}
            for a in annotations
        ],
        "comments": [
            {"id": str(c.id), "body": c.body, "target_type": c.target_type} for c in comments
        ],
        "pr_comments": [
            {"id": str(pc.id), "body": pc.body, "pr_id": str(pc.pr_id)} for pc in pr_comments
        ],
        "flags": [
            {"id": str(f.id), "target_type": f.target_type, "reason": f.reason} for f in flags
        ],
        "notifications": [
            {
                "id": str(n.id),
                "type": n.type,
                "title": n.title,
                "body": n.body,
                "read": n.read,
                "created_at": n.created_at.isoformat(),
            }
            for n in notifications
        ],
        "view_history": [
            {
                "id": str(vh.id),
                "material_id": str(vh.material_id),
                "viewed_at": vh.viewed_at.isoformat(),
            }
            for vh in view_history
        ],
        "favourites": [
            {
                "id": str(fav.id),
                "material_id": str(fav.material_id),
                "created_at": fav.created_at.isoformat(),
            }
            for fav in favourites
        ],
        "directory_favourites": [
            {
                "id": str(fav.id),
                "directory_id": str(fav.directory_id),
                "created_at": fav.created_at.isoformat(),
            }
            for fav in directory_favourites
        ],
        "collections": [
            {
                "id": str(collection.id),
                "name": collection.name,
                "created_at": collection.created_at.isoformat(),
                "updated_at": collection.updated_at.isoformat(),
                "items": [
                    {
                        "id": str(item.id),
                        "target_type": item.target_type,
                        "target_id": str(item.target_id),
                        "created_at": item.created_at.isoformat(),
                    }
                    for item in items_by_collection.get(collection.id, [])
                ],
            }
            for collection in collections
        ],
    }


async def _withdraw_likes(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Lower the like counters: deleting the account removes the likes, not their count."""
    liked_materials = select(MaterialLike.material_id).where(MaterialLike.user_id == user_id)
    liked_directories = select(DirectoryLike.directory_id).where(DirectoryLike.user_id == user_id)
    material_ids = (await db.scalars(liked_materials)).all()
    directory_ids = (await db.scalars(liked_directories)).all()

    await db.execute(
        update(Material)
        .where(Material.id.in_(liked_materials), Material.like_count > 0)
        .values(like_count=Material.like_count - 1)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(Directory)
        .where(Directory.id.in_(liked_directories), Directory.like_count > 0)
        .values(like_count=Directory.like_count - 1)
        .execution_options(synchronize_session=False)
    )
    if material_ids:
        add_post_commit_job(db, ("index_materials_batch", [str(i) for i in material_ids]))
    if directory_ids:
        add_post_commit_job(db, ("index_directories_batch", [str(i) for i in directory_ids]))


async def hard_delete_user(db: AsyncSession, user: User) -> None:
    # Always enter the authority boundary before deleting. The caller may hold a
    # stale ORM object whose role changed after it was loaded; the service re-reads
    # authoritative role/deletion state under the shared lock and a row lock.
    await ensure_admin_removal_safe(db, user.id)

    await cancel_open_prs_of_author(db, user.id)
    await reindex_materials_of_author(db, user.id)
    await _withdraw_likes(db, user.id)

    # Durably release storage/quota resources only after the user deletion commits.
    # Shared CAS objects are left to the orphan cleanup. OAuth avatar URLs are external
    # and never object-store keys.
    uploads = list((await db.scalars(select(Upload).where(Upload.user_id == user.id))).all())
    storage_keys: set[str] = set()
    if user.avatar_url and user.avatar_url.startswith("avatars/"):
        storage_keys.add(user.avatar_url)
    quota_members: list[str] = []
    for upload in uploads:
        for key in (upload.quarantine_key, upload.final_key):
            if key and not key.startswith("cas/"):
                storage_keys.add(key)
        quota_members.append(f"staging:{upload.user_id}:{upload.upload_id}")

    jobs = db.info.setdefault(PostCommitKey.JOBS, [])
    if storage_keys:
        jobs.append(("delete_storage_objects", sorted(storage_keys)))
    if quota_members:
        jobs.append(("release_upload_quota", str(user.id), quota_members))

    # Cleanup orphaned Upload records (since they might not have a formal FK)
    await db.execute(delete(Upload).where(Upload.user_id == user.id))

    # Delete the user — related rows (annotations, comments, PRs) are handled
    #    by DB-level ON DELETE CASCADE / SET NULL constraints, not ORM cascade.
    await db.execute(delete(User).where(User.id == user.id))
    await db.flush()
