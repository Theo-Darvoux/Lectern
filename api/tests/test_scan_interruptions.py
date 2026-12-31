"""A scan stopped by the machine, not by the file, must be retried and never blame the file."""

import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.database.redis_locks import RedisSemaphoreUnavailableError
from app.core.security import isolated_parser, parser_child
from app.core.security.file_security.errors import EXIT_OUT_OF_MEMORY
from app.workers.upload.exceptions import MalwareError, UploadError
from app.workers.upload.stages import scan_strip


async def _inspect(path: Path) -> object:
    return await isolated_parser.inspect_upload(
        path, filename="f.pdf", declared_mime="application/pdf", inspect_archive=False
    )


async def _sanitize(path: Path) -> object:
    return await isolated_parser.sanitize_upload(path, mime_type="application/pdf")


@pytest.mark.parametrize("parse", [_inspect, _sanitize, isolated_parser.check_pdf_safety_isolated])
@pytest.mark.parametrize(
    ("returncode", "expected"),
    [
        (-9, RuntimeError),
        (137, RuntimeError),
        (152, RuntimeError),
        (EXIT_OUT_OF_MEMORY, RuntimeError),
        (1, ValueError),
    ],
)
async def test_interrupted_parser_is_not_a_verdict(
    tmp_path: Path,
    parse: Callable[[Path], Awaitable[object]],
    returncode: int,
    expected: type[Exception],
) -> None:
    source = tmp_path / "f.pdf"
    source.write_bytes(b"%PDF-1.4")
    completed = subprocess.CompletedProcess([], returncode, b"", b"reason")
    with (
        patch.object(isolated_parser, "run_managed_subprocess", AsyncMock(return_value=completed)),
        pytest.raises(expected) as caught,
    ):
        await parse(source)
    assert type(caught.value) is expected


def test_parser_child_reports_memory_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    def exhaust(_arguments: list[str]) -> dict[str, object]:
        raise MemoryError

    monkeypatch.setitem(parser_child._OPERATIONS, "pdf-check", exhaust)
    monkeypatch.setattr("sys.argv", ["parser_child", "pdf-check", "f.pdf"])
    assert parser_child.main() == EXIT_OUT_OF_MEMORY


@pytest.mark.parametrize("translate", [scan_strip._scan_failure, scan_strip._strip_failure])
def test_redis_outage_is_not_a_timeout(
    translate: Callable[[BaseException], BaseException],
) -> None:
    outage = RedisSemaphoreUnavailableError("Redis down")
    assert translate(outage) is outage
    assert isinstance(translate(TimeoutError()), UploadError)
    assert not isinstance(translate(RuntimeError()), MalwareError)
