"""Review F-07: `save_receipt` must say *why* a receipt was rejected.

The Postgres store caught every exception around the INSERT and re-raised it as
"receipt already submitted for this job" (`duplicate_receipt`). Only one of the
four things that can happen there is a duplicate. The other three are a caller
bug, a dead database, and a body that cannot be serialised — and all three sent
whoever reads the logs looking for a double submission that never happened.

The distinction matters operationally: a duplicate receipt is normal (a worker
retries after a dropped ack) and should be swallowed; a storage failure means
the job may never be paid and needs attention.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from asyncpg.exceptions import CheckViolationError, UniqueViolationError

from app.ai.errors import ConflictError, UnavailableError, ValidationError
from app.ai.store import PostgresStore


def _store(exc: Exception | None = None):
    """A PostgresStore whose one connection raises ``exc`` from execute()."""
    conn = MagicMock()
    conn.execute = AsyncMock(side_effect=exc) if exc is not None else AsyncMock()
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    store = PostgresStore.__new__(PostgresStore)
    store.pool = pool
    return store, conn


def _save(store, **over):
    kwargs = {"job_id": "job-1", "kind": "worker", "node_id": "node-1", "body": {"a": 1}}
    kwargs.update(over)
    return asyncio.run(store.save_receipt(**kwargs))


class TestDistinctReasons:
    def test_a_duplicate_is_a_conflict(self):
        store, _ = _store(UniqueViolationError("duplicate key"))
        try:
            _save(store)
        except ConflictError as exc:
            assert exc.code == "duplicate_receipt"
        else:  # pragma: no cover - the assertion below is the point
            raise AssertionError("a unique violation must surface as ConflictError")

    def test_an_unknown_kind_is_the_callers_error(self):
        store, _ = _store(CheckViolationError("ai_receipts_kind_check"))
        try:
            _save(store, kind="banana")
        except ValidationError as exc:
            assert exc.code == "invalid_receipt_kind"
            assert "banana" in exc.message
        else:
            raise AssertionError("a CHECK violation must surface as ValidationError")

    def test_a_storage_failure_is_not_reported_as_a_duplicate(self):
        """The whole finding: a connection problem must not read as a replay."""
        store, _ = _store(ConnectionError("server closed the connection"))
        try:
            _save(store)
        except UnavailableError as exc:
            assert exc.code == "receipt_storage_failed"
            assert isinstance(exc.__cause__, ConnectionError)
        else:
            raise AssertionError("a storage failure must surface as UnavailableError")

    def test_a_body_that_cannot_be_serialised_is_rejected_before_the_insert(self):
        store, conn = _store()
        try:
            _save(store, body={"when": object()})
        except ValidationError as exc:
            assert exc.code == "receipt_body_invalid"
        else:
            raise AssertionError("an unserialisable body must not reach the driver")
        conn.execute.assert_not_awaited()

    def test_the_happy_path_still_inserts(self):
        store, conn = _store()
        _save(store)
        conn.execute.assert_awaited_once()
        sql = str(conn.execute.await_args.args[0])
        assert "INSERT INTO ai_receipts" in sql

    def test_the_storage_failure_is_logged_with_its_class(self, caplog):
        """The log line is what an operator has to work from; it must name the
        original exception rather than the wrapper."""
        store, _ = _store(ConnectionError("boom"))
        import logging as _logging

        with caplog.at_level(_logging.ERROR):
            try:
                _save(store)
            except UnavailableError:
                pass
        assert any("ConnectionError" in r.getMessage() for r in caplog.records)
