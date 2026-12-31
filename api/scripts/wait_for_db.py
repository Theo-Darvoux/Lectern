import asyncio
import logging
import sys
import time
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("wait_for_db")

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "app" / "migrations"
MIGRATION_TIMEOUT_SECONDS = 600


async def wait_for_db() -> None:
    """Wait for the database to be ready to accept queries."""
    engine = create_async_engine(settings.database_url)
    start_time = time.time()
    timeout = 60

    logger.info("Waiting for database to be ready (timeout=%ds)...", timeout)

    while True:
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            logger.info("Database is ready!")
            break
        except Exception as e:
            if time.time() - start_time > timeout:
                logger.error("Timed out waiting for database after %ds: %s", timeout, e)
                sys.exit(1)

            # Only log the error type and a short message to avoid log spam
            logger.info("Database not ready yet, retrying in 1s... (%s)", type(e).__name__)
            await asyncio.sleep(1)

    await engine.dispose()


async def wait_for_migrations() -> None:
    """Wait until the database has the schema of this image.

    A revision this image does not know is newer than it: someone rolled the image back and
    kept the schema. No migration will come, so the caller may start.
    """
    script = ScriptDirectory(str(MIGRATIONS_DIR))
    head = script.get_current_head()
    known = {revision.revision for revision in script.walk_revisions()}
    engine = create_async_engine(settings.database_url)
    deadline = time.monotonic() + MIGRATION_TIMEOUT_SECONDS

    while True:
        async with engine.connect() as conn:
            current = await conn.run_sync(
                lambda sync_conn: MigrationContext.configure(sync_conn).get_current_revision()
            )
        if current == head:
            logger.info("Database schema is up to date (%s)", head)
            break
        if current is not None and current not in known:
            logger.warning("Database schema %s is newer than this image (%s)", current, head)
            break
        if time.monotonic() > deadline:
            logger.error("Migrations not applied after %ds", MIGRATION_TIMEOUT_SECONDS)
            sys.exit(1)
        logger.info("Waiting for migrations (database at %s, need %s)...", current, head)
        await asyncio.sleep(2)

    await engine.dispose()


async def main() -> None:
    await wait_for_db()
    if "--migrated" in sys.argv[1:]:
        await wait_for_migrations()


if __name__ == "__main__":
    asyncio.run(main())
