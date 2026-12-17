"""Background work must not inherit the request's spent pool budget (C11/B1).

The per-request pool deadline lives in a ContextVar. ``asyncio.create_task``
copies the caller's context, so a task spawned from an HTTP request keeps that
request's absolute deadline — and once the request has used its 5 s budget, the
task's very first ``pool.acquire()`` raises ``TimeoutError`` and the work never
happens. C10 measured the damage: 27 deferred settlements expired with no
measurement and 3 jobs were still ``placed`` when a 25-client soak ended.

Two contracts:
* a background task spawned through ``spawn_background`` gets a clean context;
* every request-spawned task in the AI surface goes through it.
"""

import asyncio

import pytest

from app import database
from app.database import _TimedPool, pool_wait_budget, spawn_background
from tests.test_db_pool_budget import _one_acquire, _RecordingPool


async def _acquire_and_report(pool, out: dict) -> None:
    try:
        await _one_acquire(pool)
        out["ok"] = True
    except Exception as exc:
        out["ok"] = False
        out["error"] = f"{type(exc).__name__}: {exc}"


@pytest.mark.asyncio
async def test_a_task_spawned_from_a_spent_request_still_acquires():
    recording = _RecordingPool()
    pool = _TimedPool(recording)
    out: dict = {}
    with pool_wait_budget(0.05):
        # The request spends its whole budget, exactly as a slow route does.
        await asyncio.sleep(0.06)
        task = spawn_background(_acquire_and_report(pool, out))
    await task
    assert out.get("ok") is True, out.get("error")
    assert recording.timeouts == [database.settings.db_pool_acquire_timeout]


@pytest.mark.asyncio
async def test_the_deferred_settlement_and_the_abandon_write_use_the_helper():
    """The two paths C10 saw stuck, plus the other request-side spawns."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    sources = {
        name: (root / "app" / "ai" / name).read_text(encoding="utf-8")
        for name in ("service.py", "gateway.py", "routes.py")
    }
    for name, source in sources.items():
        assert "asyncio.create_task(" not in source, (
            f"{name} still spawns a task with the caller's context; use "
            "app.database.spawn_background"
        )
    assert "spawn_background(" in sources["service.py"]
    assert "spawn_background(" in sources["gateway.py"]


@pytest.mark.asyncio
async def test_a_plain_create_task_inside_a_request_is_still_bound(monkeypatch):
    """Negative control: the bug is real unless the context is reset."""
    pool = _TimedPool(_RecordingPool())
    out: dict = {}
    with pool_wait_budget(0.05):
        await asyncio.sleep(0.06)
        task = asyncio.create_task(_acquire_and_report(pool, out))
    await task
    assert out.get("ok") is False
    assert "db pool wait budget exhausted" in out.get("error", "")
