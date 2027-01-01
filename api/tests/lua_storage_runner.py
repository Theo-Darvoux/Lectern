"""Execute the real storage Lua scripts with /usr/bin/lua, without a Redis server.

The harness (lua_redis_harness.lua) emulates the handful of Redis commands the
storage scripts use, loads the real script file with dofile, and persists the
reservation state between calls through a small text format.
"""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

LUA = "/usr/bin/lua"
TESTS_DIR = Path(__file__).parent
HARNESS = TESTS_DIR / "lua_redis_harness.lua"
LUA_DIR = TESTS_DIR.parent / "app" / "core" / "database" / "lua"


class LuaScriptRunner:
    """Stateful runner for the real storage_reserve/renew/release Lua scripts."""

    def __init__(self) -> None:
        self.total = 0
        self.sizes: dict[str, int] = {}
        self.expiries: dict[str, int] = {}
        self.calls: list[tuple[str, list[str]]] = []

    def register_script(
        self, script_text: str, scripts: dict[str, str]
    ) -> Callable[..., Awaitable[int]]:
        """Return a redis-py-style script callable bound to ``script_text``."""
        name = scripts[script_text]

        async def run(*, keys: list[str], args: list[object], client: object = None) -> int:
            return self.execute(name, [str(arg) for arg in args])

        return run

    def execute(self, script_name: str, args: list[str]) -> int:
        self.calls.append((script_name, list(args)))
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.txt"
            state_path.write_text(self._dump_state(), encoding="utf-8")
            proc = subprocess.run(
                [LUA, str(HARNESS), str(LUA_DIR / script_name), str(state_path), *args],
                capture_output=True,
                text=True,
                timeout=60,
            )
        if proc.returncode != 0:
            raise AssertionError(f"lua {script_name} failed: {proc.stderr}")
        return self._apply_output(proc.stdout)

    def _dump_state(self) -> str:
        lines = [f"total {self.total}"]
        lines += [f"size {rid} {size}" for rid, size in sorted(self.sizes.items())]
        lines += [f"expiry {rid} {exp}" for rid, exp in sorted(self.expiries.items())]
        return "\n".join(lines) + "\n"

    def _apply_output(self, stdout: str) -> int:
        result = 0
        total: int | None = None
        sizes: dict[str, int] = {}
        expiries: dict[str, int] = {}
        for line in stdout.splitlines():
            parts = line.split()
            if not parts:
                continue
            if parts[0] == "result":
                result = int(parts[1])
            elif parts[0] == "total":
                total = int(parts[1])
            elif parts[0] == "size":
                sizes[parts[1]] = int(parts[2])
            elif parts[0] == "expiry":
                expiries[parts[1]] = int(parts[2])
        self.total = total if total is not None else 0
        self.sizes = sizes
        self.expiries = expiries
        return result
