"""The monthly usage cap is enforced by the increment, not by a prior read.

``_check_usage_limit`` reads the month's total and compares it to the plan
limit, but the accounting happened later in a separate statement. Two finalizes
running concurrently could both read 99GB, both pass, and both be accounted —
overshooting the cap by however much the two files weigh.

The increment is now conditional in SQL, inside the same transaction as the
upload row, so the limit is decided by the write itself.
"""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        class _Ctx:
            async def __aenter__(_self):
                return self._conn

            async def __aexit__(_self, *exc):
                return False

        return _Ctx()


class _Conn:
    """Minimal connection: the upload INSERT succeeds, the accounting decides."""

    def __init__(self, incremented):
        self.incremented = incremented
        self.fetchrow = AsyncMock(return_value={"id": str(uuid4())})
        self.fetchval = AsyncMock(return_value=incremented)
        self.execute = AsyncMock(return_value="INSERT 0 1")
        self.transaction = lambda: _Tx()


def _pool(conn):
    return _Pool(conn)


def _kwargs(**over):
    base = {
        "pool": None,
        "user_id": uuid4(),
        "file_id": str(uuid4()),
        "safe_filename": "v.mp4",
        "minio_http_url": "https://storage.example/v.mp4",
        "magnet_link": "magnet:?xt=urn:btih:" + "a" * 40,
        "file_size_mb": 2048.0,
        "thumbnail_url": None,
        "idempotency_key": None,
        "month": "2026-11",
        "limit_gb": 100.0,
        "used_gb": 99.0,
        "content_hash": "b" * 64,
    }
    base.update(over)
    return base


@pytest.mark.asyncio
async def test_the_cap_is_decided_by_the_increment():
    from app.routes.upload import _insert_upload_record

    conn = _Conn(incremented=None)  # the conditional upsert refused
    with pytest.raises(HTTPException) as exc:
        await _insert_upload_record(**_kwargs(pool=_pool(conn)))

    assert exc.value.status_code == 402
    assert "Usage limit exceeded" in exc.value.detail

    # The refusal came from the conditional write, not from a second read.
    sql = conn.fetchval.call_args[0][0]
    assert "ON CONFLICT (user_id, month)" in sql
    assert "WHERE usage_records.total_gb_used" in sql
    assert "RETURNING total_gb_used" in sql


@pytest.mark.asyncio
async def test_a_file_that_fits_is_accounted():
    from app.routes.upload import _insert_upload_record

    conn = _Conn(incremented=99.0 + 2.0)
    resp = await _insert_upload_record(**_kwargs(pool=_pool(conn)))

    assert resp.file_id
    sql = conn.fetchval.call_args[0][0]
    assert "EXCLUDED.total_gb_used <= $4" in sql
    # The limit is passed to the statement, so the decision happens in the DB.
    assert conn.fetchval.call_args[0][-1] == 100.0


@pytest.mark.asyncio
async def test_the_upload_row_is_written_in_the_same_transaction():
    from app.routes.upload import _insert_upload_record

    conn = _Conn(incremented=None)
    with pytest.raises(HTTPException):
        await _insert_upload_record(**_kwargs(pool=_pool(conn)))

    # The file row was inserted first; raising inside the transaction is what
    # rolls it back, so a refused upload cannot appear in the dashboard.
    assert conn.fetchrow.await_count >= 1
    assert "INSERT INTO uploads" in conn.fetchrow.call_args[0][0]
