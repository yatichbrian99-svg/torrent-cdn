"""C10/Z1: the soak's duplicate-execution counter must separate two things.

The C9 soaks printed ``duplicate executions: 20``. The counter grouped
``ai_ledger_entries`` by ``(job_id, kind)`` and counted every group with more
than one row. A verification sample pays each verifier under the *customer's*
``job_id`` with its own ``verification:{verification_job_id}:compute`` key, so a
customer job that got a third verifier has two ``verification_compute`` rows --
two distinct payments to two distinct nodes, exactly one each. The counter
called that a duplicate execution.

A customer duplicate (the same customer job settled twice, or its compute paid
to two nodes) is a money bug and must stay 0. These tests pin the split.
"""

from __future__ import annotations

import os
import time
import uuid

import asyncpg
import pytest
import pytest_asyncio

from app.ai.store import AI_TABLES_DDL
from scripts.pull_soak import duplicate_counts, duplicate_gate

DSN = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not DSN, reason="TEST_POSTGRES_URL not set (real Postgres lane)"
)

ACCOUNT = "acct-test"
NODE_A = "node_test_a"
NODE_B = "node_test_b"


def _entry(
    job_id: str,
    kind: str,
    *,
    key: str,
    debit: str,
    credit: str,
    amount: int = 10,
) -> tuple:
    return (
        debit,
        credit,
        amount,
        key,
        kind,
        job_id,
        int(time.time()),
    )


@pytest_asyncio.fixture
async def conn():
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=1)
    connection = await pool.acquire()
    await connection.execute(AI_TABLES_DDL)
    # C13/Y1: the production schema has a unique index on settlement postings.
    # These tests simulate legacy corrupted rows written before that index, so
    # the detector can still be tested against historical data.
    await connection.execute(
        "DROP INDEX IF EXISTS idx_ai_ledger_one_settlement_per_job_kind"
    )
    try:
        yield connection
    finally:
        await connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_ledger_one_settlement_per_job_kind
                ON ai_ledger_entries(job_id, kind)
                WHERE kind IN ('job_compute', 'job_seeder', 'job_platform')
            """
        )
        await pool.release(connection)
        await pool.close()


async def _insert(conn, rows) -> None:
    await conn.executemany(
        """INSERT INTO ai_ledger_entries
             (debit_account, credit_account, amount_micro, idempotency_key,
              kind, job_id, created_at)
           VALUES ($1,$2,$3,$4,$5,$6,$7)""",
        rows,
    )


@pytest.mark.asyncio
async def test_one_settlement_per_job_counts_as_zero(conn):
    job = uuid.uuid4().hex
    try:
        await _insert(
            conn,
            [
                _entry(
                    job,
                    "job_compute",
                    key=f"settle:{job}:job_compute",
                    debit=f"account:{ACCOUNT}:credits",
                    credit=f"node:{NODE_A}:compute",
                )
            ],
        )
        counts = await duplicate_counts(conn)
        assert counts["customer_duplicate_executions"] == 0
        assert counts["customer_split_paid_jobs"] == 0
        assert duplicate_gate(counts) is True
    finally:
        await conn.execute("DELETE FROM ai_ledger_entries WHERE job_id = $1", job)


@pytest.mark.asyncio
async def test_a_job_settled_twice_is_a_customer_duplicate(conn):
    job = uuid.uuid4().hex
    try:
        await _insert(
            conn,
            [
                _entry(
                    job,
                    "job_compute",
                    key=f"settle:{job}:job_compute",
                    debit=f"account:{ACCOUNT}:credits",
                    credit=f"node:{NODE_A}:compute",
                ),
                _entry(
                    job,
                    "job_compute",
                    key=f"resettle:{job}:job_compute",
                    debit=f"account:{ACCOUNT}:credits",
                    credit=f"node:{NODE_A}:compute",
                ),
            ],
        )
        counts = await duplicate_counts(conn)
        assert counts["customer_duplicate_executions"] == 1
        assert duplicate_gate(counts) is False
    finally:
        await conn.execute("DELETE FROM ai_ledger_entries WHERE job_id = $1", job)


@pytest.mark.asyncio
async def test_compute_paid_to_two_nodes_is_a_customer_duplicate(conn):
    job = uuid.uuid4().hex
    try:
        await _insert(
            conn,
            [
                _entry(
                    job,
                    "job_compute",
                    key=f"settle:{job}:job_compute",
                    debit=f"account:{ACCOUNT}:credits",
                    credit=f"node:{NODE_A}:compute",
                ),
                _entry(
                    job,
                    "job_compute",
                    key=f"settle:{job}:job_compute:other",
                    debit=f"account:{ACCOUNT}:credits",
                    credit=f"node:{NODE_B}:compute",
                ),
            ],
        )
        counts = await duplicate_counts(conn)
        assert counts["customer_split_paid_jobs"] == 1
        assert duplicate_gate(counts) is False
    finally:
        await conn.execute("DELETE FROM ai_ledger_entries WHERE job_id = $1", job)


@pytest.mark.asyncio
async def test_two_verifiers_paid_for_one_job_are_reexecutions_not_duplicates(conn):
    """The shape that produced the C9 ``duplicate executions: 20``."""
    job = uuid.uuid4().hex
    primary, tertiary = uuid.uuid4().hex, uuid.uuid4().hex
    try:
        await _insert(
            conn,
            [
                _entry(
                    job,
                    "job_compute",
                    key=f"settle:{job}:job_compute",
                    debit=f"account:{ACCOUNT}:credits",
                    credit=f"node:{NODE_A}:compute",
                ),
                _entry(
                    job,
                    "verification_compute",
                    key=f"verification:{primary}:compute",
                    debit="platform:revenue",
                    credit=f"node:{NODE_B}:compute",
                ),
                _entry(
                    job,
                    "verification_compute",
                    key=f"verification:{tertiary}:compute",
                    debit="platform:revenue",
                    credit="node:node_test_c:compute",
                ),
            ],
        )
        counts = await duplicate_counts(conn)
        assert counts["customer_duplicate_executions"] == 0
        assert counts["customer_split_paid_jobs"] == 0
        assert counts["verification_reexecutions"] == 1
        assert counts["verification_reexecution_postings"] == 2
        assert duplicate_gate(counts) is True
    finally:
        await conn.execute("DELETE FROM ai_ledger_entries WHERE job_id = $1", job)
