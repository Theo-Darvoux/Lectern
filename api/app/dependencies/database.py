"""Database session dependencies."""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database.database import get_db

# A session committed before the response is sent. The default request-scoped
# ``get_db`` commits after the body has gone out, so a client that acts on the
# response at once could miss the rows it announces.
CommittedDb = Annotated[AsyncSession, Depends(get_db, scope="function")]
