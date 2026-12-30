"""File heartbeat read by the worker containers' Docker healthcheck (``compose.yaml``).

The healthcheck only looks at the file's age (under 60 s), so the probe does not import
the application. The beat runs on the event loop: a blocked loop stops it.
"""

import asyncio
import contextlib
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

HEARTBEAT_FILE = Path("/tmp/worker-heartbeat")
HEARTBEAT_INTERVAL_SECONDS = 10.0


def _touch() -> None:
    try:
        HEARTBEAT_FILE.touch()
    except OSError as exc:
        logger.warning("Cannot write worker heartbeat %s: %s", HEARTBEAT_FILE, exc)


async def _beat() -> None:
    while True:
        _touch()
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)


def start_heartbeat() -> asyncio.Task[None]:
    return asyncio.create_task(_beat())


async def stop_heartbeat(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
