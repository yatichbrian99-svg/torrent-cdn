"""One bounded pool wait per request, then a stable retryable 503.

C10 P0: the fuzz harness (2 replicas, pool 6 each, concurrency 8) saw a
20 s timeout on ``GET /admin/health/status`` with zero 5xx. That route acquires
a pool connection TWICE (``SELECT 1`` and the malware count), and each acquire
carried its own full ``db_pool_acquire_timeout`` — so a request queued on an
exhausted pool for 2 × the configured bound (2 × 10 s) and looked like a hang.

The contract these tests pin:

* an HTTP request gets ONE wait budget, shared by every acquire it makes;
* the budget is ``db_pool_acquire_timeout`` (default 5 s) and it does not
  restart when an acquire succeeds;
* a spent budget raises immediately instead of queueing again;
* background tasks (no request) keep the per-acquire bound, so a long-lived
  loop cannot inherit a stale deadline;
* the 503 the wait ends in carries a stable machine code, so a caller (and the
  fuzz's 5xx budget) can tell pool exhaustion from a defect.
"""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from app import database


class _Conn:
    async def fetchval(self, *a, **kw):
        return 1

    async def fetchrow(self, *a, **kw):
        # One row shape that satisfies both acquires: the admin check reads
        # is_admin, the malware count reads cnt.
        return {"is_admin": True, "cnt": 0}

    async def fetch(self, *a, **kw):
        return []


class _Acquire:
    """Context manager/awaitable stand-in for asyncpg's acquire() result."""

    def __init__(self, recorder):
        self._recorder = recorder

    async def __aenter__(self):
        # A real acquire that had to queue spends time here; 20 ms guarantees
        # the second acquire sees a measurably smaller remaining budget.
        await asyncio.sleep(0.02)
        return _Conn()

    async def __aexit__(self, *exc):
        return False

    def __await__(self):
        async def _get():
            await asyncio.sleep(0.02)
            return _Conn()

        return _get().__await__()


class _RecordingPool:
    def __init__(self):
        self.timeouts: list[float | None] = []

    def acquire(self, *args, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        return _Acquire(self)


async def _one_acquire(pool):
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT 1")


class TestOneWaitBudgetPerRequest:
    def test_the_second_acquire_in_one_request_gets_the_remaining_budget(self):
        raw = _RecordingPool()
        pool = database._TimedPool(raw)

        with database.pool_wait_budget(0.5):
            asyncio.run(_one_acquire(pool))
            asyncio.run(_one_acquire(pool))

        first, second = raw.timeouts
        assert first == pytest.approx(0.5, abs=0.02)
        assert 0 < second < first, (
            "the second acquire in the same request must inherit the request's "
            f"remaining budget, not a fresh 0.5 s (got {second!r})"
        )

    def test_a_spent_budget_raises_immediately_instead_of_queueing_again(self):
        raw = _RecordingPool()
        pool = database._TimedPool(raw)

        with database.pool_wait_budget(0.05):
            time.sleep(0.1)
            with pytest.raises(TimeoutError):
                pool.acquire()

        assert raw.timeouts == [], "an exhausted budget must not wait on the pool"

    def test_outside_a_request_each_acquire_keeps_the_configured_bound(self):
        raw = _RecordingPool()
        pool = database._TimedPool(raw)

        asyncio.run(_one_acquire(pool))
        asyncio.run(_one_acquire(pool))

        assert raw.timeouts == [database.settings.db_pool_acquire_timeout] * 2

    def test_the_budget_does_not_leak_out_of_its_request(self):
        raw = _RecordingPool()
        pool = database._TimedPool(raw)

        with database.pool_wait_budget(0.05):
            time.sleep(0.1)
        # Same task, after the request: full bound again.
        asyncio.run(_one_acquire(pool))
        assert raw.timeouts == [database.settings.db_pool_acquire_timeout]

    def test_the_configured_default_is_about_five_seconds(self):
        assert 0 < database.settings.db_pool_acquire_timeout <= 5.0


class TestTheBudgetIsInstalledOnEveryRequest:
    def test_a_route_that_acquires_twice_shares_one_budget(
        self, client, admin_headers, mock_conn, mock_redis, mock_s3_client, monkeypatch
    ):
        """Wiring test: the ASGI middleware must install the budget, or a
        two-acquire route stacks two full waits again under saturation."""
        import app.routes.admin as admin_mod

        mock_conn.fetchrow.return_value = {"is_admin": True}

        raw = _RecordingPool()
        pool = database._TimedPool(raw)
        # The route reaches the pool through two bindings: its own acquire uses
        # the module-level `get_db_pool`, the malware count re-imports it. Both
        # must be the same proxy or this test measures nothing.
        monkeypatch.setattr(admin_mod, "get_db_pool", AsyncMock(return_value=pool))
        monkeypatch.setattr(database, "get_db_pool", AsyncMock(return_value=pool))
        monkeypatch.setattr(
            admin_mod._WafProbeCache,
            "get",
            AsyncMock(
                return_value={"status": "unknown", "detail": "stubbed", "headers": {}}
            ),
        )
        mock_redis.ping = AsyncMock(return_value=True)

        resp = client.get("/admin/health/status", headers=admin_headers)
        assert resp.status_code == 200

        assert len(raw.timeouts) >= 2, "the health route acquires twice by design"
        first, second = raw.timeouts[0], raw.timeouts[1]
        assert first <= database.settings.db_pool_acquire_timeout + 1e-6
        assert second < first, (
            "both acquires were handed the full configured timeout — the "
            "request-scoped budget is not installed (this is the 20 s hang)"
        )

    def test_a_saturated_pool_cannot_stack_two_waits_into_one_request(self, monkeypatch):
        """Wall-clock reproduction of the observed stall.

        The pool never frees a connection, so every acquire waits out whatever
        timeout it was handed and then raises TimeoutError (what asyncpg does at
        the bound). A route that acquires twice cost 2 × the bound inside ONE
        request before the request-scoped budget — with the 10 s default that
        is the 20 s stall the fuzz harness logged for
        ``GET /admin/health/status`` with zero 5xx. With the budget the request
        costs one bound. Real middleware, real ``_TimedPool``, real route
        shape (two acquires, each handling its own TimeoutError).
        """
        import time

        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient

        from app.main import _DbPoolWaitBudgetMiddleware

        budget = 0.2
        monkeypatch.setattr(database.settings, "db_pool_acquire_timeout", budget)

        class _NeverFree:
            def acquire(self, *args, **kwargs):
                wait = kwargs.get("timeout")

                class _CM:
                    async def __aenter__(self):
                        await asyncio.sleep(wait)
                        raise TimeoutError("pool never freed a connection")

                    async def __aexit__(self, *exc):
                        return False

                return _CM()

        pool = database._TimedPool(_NeverFree())

        async def twice(request):
            outcomes = []
            for _ in range(2):
                try:
                    async with pool.acquire():
                        outcomes.append("acquired")
                except TimeoutError:
                    outcomes.append("timeout")
            return JSONResponse({"outcomes": outcomes})

        app = Starlette(routes=[Route("/twice", twice)])
        app.add_middleware(_DbPoolWaitBudgetMiddleware)

        started = time.monotonic()
        resp = TestClient(app).get("/twice")
        elapsed = time.monotonic() - started

        assert resp.status_code == 200
        assert resp.json()["outcomes"] == ["timeout", "timeout"]
        assert elapsed < budget * 1.6, (
            f"one request waited {elapsed:.2f} s on a {budget} s budget — the "
            "two acquires are stacking full waits again"
        )
