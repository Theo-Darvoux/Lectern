import asyncio
from pathlib import Path

import pytest

from app.workers import heartbeat


@pytest.mark.asyncio
async def test_heartbeat_touches_file_until_stopped(tmp_path, monkeypatch):
    beat_file = tmp_path / "beat"
    monkeypatch.setattr(heartbeat, "HEARTBEAT_FILE", beat_file)
    monkeypatch.setattr(heartbeat, "HEARTBEAT_INTERVAL_SECONDS", 0.01)

    task = heartbeat.start_heartbeat()
    await asyncio.sleep(0.02)
    assert beat_file.exists()

    beat_file.unlink()
    await asyncio.sleep(0.03)
    assert beat_file.exists()

    await heartbeat.stop_heartbeat(task)
    assert task.cancelled()


def test_compose_healthcheck_reads_the_heartbeat_file():
    compose = Path(__file__).parents[2] / "compose.yaml"
    assert f"find {heartbeat.HEARTBEAT_FILE} -mmin -1" in compose.read_text()
