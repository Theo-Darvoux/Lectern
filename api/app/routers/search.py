import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database.database import get_db
from app.dependencies.auth import CurrentUser
from app.dependencies.rate_limit import rate_limit_search
from app.services.search import SEARCH_MAX_PAGE, perform_search, validate_search_filters

router = APIRouter(prefix="/api/search", tags=["search"])


@router.get("", dependencies=[Depends(rate_limit_search)])
async def search(
    query: str = Query(..., min_length=1, max_length=200),
    user: CurrentUser = None,  # type: ignore[assignment]
    # A mixed search can contain SEARCH_MAX_TOTAL_HITS from each index. Keep
    # page reachable even at limit=1; the service still owns the hard hit cap.
    page: int = Query(1, ge=1, le=SEARCH_MAX_PAGE),
    limit: int = Query(10, ge=1, le=50),
    directory_id: uuid.UUID | None = Query(None),
    type: str | None = Query(None, max_length=50),
    kind: Literal["material", "directory"] | None = Query(None),
    material_type: str | None = Query(None, max_length=50),
    directory_type: str | None = Query(None, max_length=50),
    status: str | None = Query(None, max_length=20),
    recursive: bool = Query(False),
    db: Annotated[AsyncSession, Depends(get_db)] = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    validate_search_filters(
        type_filter=type,
        kind_filter=kind,
        material_type_filter=material_type,
        directory_type_filter=directory_type,
        status_filter=status,
    )

    return await perform_search(
        db,
        query,
        page=page,
        limit=limit,
        current_user_id=user.id,
        directory_id=directory_id,
        type_filter=type,
        kind_filter=kind,
        material_type_filter=material_type,
        directory_type_filter=directory_type,
        status_filter=status,
        recursive=recursive,
    )
