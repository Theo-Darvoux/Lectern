from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database.database import get_db
from app.core.database.redis import RedisClient, get_redis
from app.core.storage.capacity import forget_bucket_bytes
from app.routers.admin import AdminUser
from app.services.storage_reconciliation import find_storage_drift, prune_orphaned_keys

router = APIRouter(prefix="/api/admin/storage", tags=["Admin Storage"])


@router.get("/reconcile")
async def reconcile_storage(
    _user: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Identify orphaned S3 objects and missing database files."""
    return await find_storage_drift(db)


@router.post("/prune")
async def prune_storage(
    _user: AdminUser,
    keys: list[str],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[RedisClient, Depends(get_redis)],
) -> dict[str, Any]:
    """Delete specified orphaned objects from S3.

    Only keys under ``cas/`` and ``thumbnails/`` are accepted.  Any other
    prefix is rejected to prevent administrators from accidentally (or
    maliciously) deleting in-flight uploads or other protected objects.
    """
    result = await prune_orphaned_keys(db, keys)
    await forget_bucket_bytes(redis)
    return result
