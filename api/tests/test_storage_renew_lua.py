"""Real Lua semantics of the storage capacity scripts, executed with /usr/bin/lua.

These tests run the actual script files from app/core/database/lua through the
lua_redis_harness.lua emulation, so expiration, renewal and accounting are
proven against the real Lua code, not a Python re-implementation.
"""

from __future__ import annotations

import asyncio

from app.core.storage import capacity
from tests.lua_storage_runner import LuaScriptRunner

CAPACITY = 100


def _reserve(
    runner: LuaScriptRunner,
    rid: str,
    size: int,
    now: int,
    *,
    ttl: int = 100,
    stored: int = 0,
) -> int:
    return runner.execute(
        "storage_reserve.lua",
        [rid, str(size), str(now + ttl), str(now), str(CAPACITY), str(stored)],
    )


def _renew(
    runner: LuaScriptRunner,
    rid: str,
    size: int,
    now: int,
    *,
    ttl: int = 100,
    stored: int = 0,
) -> int:
    return runner.execute(
        "storage_renew.lua", [rid, str(size), str(now + ttl), str(now), str(CAPACITY), str(stored)]
    )


def _release(runner: LuaScriptRunner, rid: str) -> int:
    return runner.execute("storage_release.lua", [rid])


def test_renew_of_active_reservation_never_double_counts() -> None:
    runner = LuaScriptRunner()
    assert _reserve(runner, "A", 10, now=1000) == 1
    assert runner.total == 10

    assert _renew(runner, "A", 10, now=1050) == 1
    assert runner.total == 10  # not 20: the previous size is subtracted first
    assert runner.sizes == {"A": 10}
    assert runner.expiries == {"A": 1150}  # lease extended to now + ttl


def test_renew_of_active_reservation_skips_the_capacity_check() -> None:
    runner = LuaScriptRunner()
    assert _reserve(runner, "A", 60, now=1000) == 1
    assert _reserve(runner, "B", 40, now=1000) == 1
    assert runner.total == 100

    # Stored usage grew meanwhile (other uploads committed their rows): a plain
    # re-reserve of A would be refused (50 + 100 > 100), but renewing the active
    # reservation only extends its lease, because its bytes are already counted.
    assert _reserve(runner, "A", 60, now=1001, stored=50) == 0
    assert runner.total == 100
    assert _renew(runner, "A", 60, now=1001, stored=50) == 1
    assert runner.total == 100
    assert runner.expiries["A"] == 1101


def test_expired_reservation_is_purged_then_rereserved_or_refused() -> None:
    runner = LuaScriptRunner()
    assert _reserve(runner, "A", 10, now=1000) == 1  # expires at 1100

    # B reserves after A expired: A is purged and B is accepted.
    assert _reserve(runner, "B", 95, now=1200) == 1
    assert runner.sizes == {"B": 95}
    assert runner.total == 95

    # Renewing the expired A is refused: 95 + 10 > 100, and nothing changes.
    assert _renew(runner, "A", 10, now=1200) == 0
    assert runner.total == 95
    assert runner.sizes == {"B": 95}

    # Once capacity frees, the same renew re-reserves A atomically.
    assert _release(runner, "B") == 95
    assert runner.total == 0
    assert _renew(runner, "A", 10, now=1200) == 1
    assert runner.total == 10
    assert runner.sizes == {"A": 10}


def test_renew_tops_up_a_smaller_reservation_without_double_counting() -> None:
    runner = LuaScriptRunner()
    assert _reserve(runner, "A", 10, now=1000) == 1
    assert _renew(runner, "A", 50, now=1001) == 1
    assert runner.total == 50  # not 60
    assert runner.sizes == {"A": 50}


def test_release_after_renew_frees_exactly_once() -> None:
    runner = LuaScriptRunner()
    assert _reserve(runner, "A", 10, now=1000) == 1
    assert _renew(runner, "A", 10, now=1001) == 1
    assert _release(runner, "A") == 10
    assert runner.total == 0
    assert runner.sizes == {}
    assert _release(runner, "A") == 0  # idempotent
    assert runner.total == 0


def test_fake_redis_capacity_matches_real_lua() -> None:
    from tests.conftest import FakeRedis

    fake = FakeRedis()
    real = LuaScriptRunner()
    scripts = {
        "storage_reserve.lua": capacity._STORAGE_RESERVE_SCRIPT,
        "storage_renew.lua": capacity._STORAGE_RENEW_SCRIPT,
        "storage_release.lua": capacity._STORAGE_RELEASE_SCRIPT,
    }
    operations = [
        ("storage_reserve.lua", ["A", "60", "1100", "1000", "100", "0"]),
        ("storage_reserve.lua", ["B", "40", "1100", "1000", "100", "0"]),
        ("storage_renew.lua", ["A", "60", "1101", "1001", "100", "50"]),
        ("storage_renew.lua", ["A", "40", "1102", "1002", "100", "0"]),
        ("storage_renew.lua", ["A", "60", "1103", "1003", "100", "0"]),
        ("storage_reserve.lua", ["C", "10", "1300", "1200", "100", "0"]),
        ("storage_renew.lua", ["A", "10", "1300", "1200", "100", "0"]),
        ("storage_release.lua", ["A"]),
        ("storage_release.lua", ["A"]),
    ]

    for script_name, args in operations:
        expected = real.execute(script_name, args)
        actual = asyncio.run(
            fake.register_script(scripts[script_name])(
                keys=capacity._STORAGE_RESERVATION_KEYS,
                args=args,
                client=fake,
            )
        )

        assert actual == expected
        assert (
            fake.data.get(capacity._STORAGE_RESERVATION_TOTAL, 0),
            fake.data.get(capacity._STORAGE_RESERVATION_SIZES, {}),
            fake.data.get(capacity._STORAGE_RESERVATION_EXPIRIES, {}),
        ) == (real.total, real.sizes, real.expiries)
