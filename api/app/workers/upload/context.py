from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database.redis import RedisClient


@dataclass(frozen=True)
class WorkerContext:
    """Structured context for upload worker tasks, replacing raw dict."""

    redis: RedisClient
    db_sessionmaker: async_sessionmaker[AsyncSession] | None
    job_try: int = 1
    scanner: Any | None = None

    @classmethod
    def from_arq_ctx(cls, ctx: dict[str, Any]) -> "WorkerContext":
        return cls(
            redis=ctx["redis"],
            db_sessionmaker=ctx.get("db_sessionmaker"),
            job_try=ctx.get("job_try", 1),
            scanner=ctx.get("scanner"),
        )
