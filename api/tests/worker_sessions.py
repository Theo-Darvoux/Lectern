"""A session factory for worker tests that replace the upload repository."""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


def idle_sessionmaker() -> async_sessionmaker[AsyncSession]:
    """Open sessions that never connect as long as no query runs."""
    return async_sessionmaker(create_async_engine("sqlite+aiosqlite://"))
