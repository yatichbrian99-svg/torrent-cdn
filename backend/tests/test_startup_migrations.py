"""Review F-03 / F-04: a required migration that fails must stop the boot.

Before this, `run_startup_migrations()` caught every exception, logged it at
WARNING and returned — the app served. A missing `visibility` column then 500s on
every public file read, a missing `verified` column 500s on every analytics call,
and a missing `webhook_events` table silently downgrades webhook idempotency to
Redis-only. All three look like code bugs, not like the deploy that caused them.

The policy now: one transaction, `lock_timeout` with a bounded retry, and in
production/staging a failure is fatal — log ERROR, raise, exit, and let the
platform keep the previous instance serving. Development still boots, because a
half-migrated local database should be inspectable.

Also covered: a lock timeout is retried, a *different* failure is not (retrying a
syntax error just delays the report), and the batch really is one transaction.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from app import main as app_main


class _FakeTx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        self._conn.transaction_entered += 1
        return self._conn

    async def __aexit__(self, *exc):
        return False


def _conn(execute):
    conn = MagicMock()
    conn.execute = AsyncMock(side_effect=execute)
    conn.fetchval = AsyncMock(return_value=None)
    conn.transaction_entered = 0
    conn.transaction = MagicMock(return_value=_FakeTx(conn))
    return conn


def _pool(conn):
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_acquire_cm(conn))
    return pool


class _acquire_cm:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


@pytest.fixture()
def env(monkeypatch):
    """Point the module at a fake pool and a chosen environment."""

    def _setup(*, env_name: str, execute):
        from types import SimpleNamespace

        conn = _conn(execute)
        monkeypatch.setattr(app_main, "get_db_pool", AsyncMock(return_value=_pool(conn)))
        monkeypatch.setattr(
            app_main, "settings", SimpleNamespace(app_env=env_name)
        )
        # No real backoff in tests.
        monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))
        return conn

    return _setup


class TestFatalPolicy:
    def test_production_refuses_to_boot(self, env, caplog):
        import logging

        env(env_name="production", execute=RuntimeError("column does not exist"))
        with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError) as exc:
            asyncio.run(app_main.run_startup_migrations())
        assert "required startup migration failed" in str(exc.value)
        assert any(
            r.levelno == logging.ERROR and "refusing to start" in r.getMessage()
            for r in caplog.records
        ), [r.getMessage() for r in caplog.records]

    def test_staging_refuses_to_boot(self, env):
        env(env_name="staging", execute=RuntimeError("nope"))
        with pytest.raises(RuntimeError):
            asyncio.run(app_main.run_startup_migrations())

    def test_development_only_warns(self, env, caplog):
        import logging

        env(env_name="development", execute=RuntimeError("nope"))
        with caplog.at_level(logging.WARNING):
            asyncio.run(app_main.run_startup_migrations())  # must not raise
        assert any(
            "serving without the schema" in r.getMessage() for r in caplog.records
        )

    def test_the_original_error_is_the_cause(self, env):
        original = RuntimeError("boom")
        env(env_name="production", execute=original)
        with pytest.raises(RuntimeError) as exc:
            asyncio.run(app_main.run_startup_migrations())
        assert exc.value.__cause__ is original


class TestBoundedLockWait:
    def test_a_lock_timeout_is_retried_and_then_succeeds(self, env, monkeypatch):
        calls = {"n": 0}

        def execute(sql, *a, **k):
            calls["n"] += 1
            # First attempt: any DDL statement hits the lock timeout.
            if calls["n"] == 1:
                raise asyncpg.exceptions.LockNotAvailableError("lock timeout")

        env(env_name="production", execute=execute)
        asyncio.run(app_main.run_startup_migrations())
        assert calls["n"] > 1, "the batch must be retried after a lock timeout"

    def test_a_lock_timeout_that_never_clears_is_fatal_in_production(self, env):
        def execute(sql, *a, **k):
            raise asyncpg.exceptions.LockNotAvailableError("lock timeout")

        env(env_name="production", execute=execute)
        with pytest.raises(RuntimeError):
            asyncio.run(app_main.run_startup_migrations())

    def test_other_failures_are_not_retried(self, env):
        calls = {"n": 0}

        def execute(sql, *a, **k):
            calls["n"] += 1
            raise RuntimeError("syntax error")

        env(env_name="production", execute=execute)
        with pytest.raises(RuntimeError):
            asyncio.run(app_main.run_startup_migrations())
        assert calls["n"] == 1, "retrying a deterministic failure only delays the report"


class TestTransactionAndTimeout:
    def test_the_batch_runs_in_one_transaction_with_a_lock_timeout(self, env):
        conn = env(env_name="production", execute=None)
        asyncio.run(app_main.run_startup_migrations())

        assert conn.transaction_entered == 1
        # The lock timeout is set with a bound parameter (never assembled SQL)
        # and is transaction-scoped, exactly like SET LOCAL.
        lock_call = conn.fetchval.await_args_list[0]
        assert "set_config('lock_timeout', $1, true)" in lock_call.args[0]
        assert lock_call.args[1] == f"{app_main.MIGRATION_LOCK_TIMEOUT_MS}ms"

        statements = [c.args[0] for c in conn.execute.await_args_list]
        assert any("CREATE TABLE IF NOT EXISTS" in s for s in statements)

    def test_the_timeout_is_bounded_and_small(self):
        """A five-second wait, not the platform's 30-60s health-check budget."""
        assert 1000 <= app_main.MIGRATION_LOCK_TIMEOUT_MS <= 10000
        assert 1 < app_main.MIGRATION_ATTEMPTS <= 5
