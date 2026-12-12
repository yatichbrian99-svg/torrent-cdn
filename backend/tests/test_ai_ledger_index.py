"""The ledger invariant check must be able to run on a real soak's ledger.

C10/F1-c: the 110-minute detection soak could not finish. `ledger_invariants`
(the check every soak report runs) scans every settled job with three
correlated subqueries over `ai_ledger_entries`:

    SELECT SUM(amount_micro) FROM ai_ledger_entries e
     WHERE e.job_id = j.job_id AND e.kind = 'job_compute'

and the table had no index on `job_id`, only on `(entry_id)`,
`(idempotency_key)` and `(debit_account, credit_account)`. At 41,126 jobs and
122,922 ledger rows the check planned three sequential scans per job (~15
billion row reads): it ran 35+ minutes without finishing and the soak never
produced its report. The soak is the acceptance instrument for every F-item, so
this is a pass-criterion blocker, not a tuning nit.

The invariant pinned here is the schema one: the predicate the check uses must
be served by an index, and the check must finish in seconds at soak scale.
"""
from __future__ import annotations

import os
import time
import uuid

import asyncpg
import pytest
import pytest_asyncio

from app.ai.store import AI_TABLES_DDL

DSN = os.environ.get("TEST_POSTGRES_URL")
requires_db = pytest.mark.skipif(
    not DSN, reason="TEST_POSTGRES_URL not set (real Postgres integration lane)"
)

CHECK_SUBQUERY = (
    "SELECT COALESCE(SUM(amount_micro), 0) FROM ai_ledger_entries "
    "WHERE job_id = $1 AND kind = 'job_compute'"
)


@pytest_asyncio.fixture
async def schema():
    name = f"ledger_index_{uuid.uuid4().hex[:10]}"
    admin = await asyncpg.connect(DSN)
    await admin.execute(f'CREATE SCHEMA "{name}"')
    pool = await asyncpg.create_pool(
        DSN, min_size=1, max_size=4, server_settings={"search_path": name}
    )
    try:
        async with pool.acquire() as conn:
            from app.database import USERS_TABLE_DDL

            await conn.execute(USERS_TABLE_DDL)
            await conn.execute(AI_TABLES_DDL)
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{name}" CASCADE')
        await admin.close()


@requires_db
@pytest.mark.asyncio
async def test_the_ledger_has_an_index_on_the_check_predicate(schema):
    async with schema.acquire() as conn:
        rows = await conn.fetch(
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = current_schema() AND tablename = 'ai_ledger_entries'"
        )
    defs = [row["indexdef"] for row in rows]
    assert any(
        "job_id" in d and "kind" in d for d in defs
    ), (
        "no index covers ai_ledger_entries(job_id, kind); the ledger invariant "
        "check does three sequential scans per settled job and cannot finish on "
        f"a soak-scale database (indexes: {defs})"
    )


@requires_db
@pytest.mark.asyncio
async def test_the_check_subquery_can_use_an_index(schema):
    async with schema.acquire() as conn:
        await conn.execute("SET LOCAL enable_seqscan = off")
        plan = await conn.fetch(
            "EXPLAIN " + CHECK_SUBQUERY, "a" * 32
        )
    text = "\n".join(row["QUERY PLAN"] for row in plan)
    assert "ai_ledger_entries" in text
    assert "Seq Scan" not in text.replace("Seq Scan on ai_jobs", ""), plan_text(text)


def plan_text(text: str) -> str:
    return f"the predicate still plans as a sequential scan:\n{text}"


@requires_db
@pytest.mark.asyncio
async def test_the_check_finishes_in_seconds_at_soak_scale(schema):
    """2,000 jobs x 100 ledger rows: 200k lookups' worth of scanning.

    Without the index that is 200M row reads (tens of seconds even in cache,
    minutes cold, and the 41k-job run that stalled did ~15 billion); with it,
    milliseconds.
    """
    async with schema.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO ai_ledger_entries
                (debit_account, credit_account, amount_micro,
                 idempotency_key, kind, job_id, created_at)
            SELECT 'a', 'b', 1, 'k' || g, 'job_compute', 'job_' || (g % 2000), 0
            FROM generate_series(1, 200000) AS g
            """
        )
        await conn.execute("ANALYZE ai_ledger_entries")
        started = time.monotonic()
        for index in range(2000):
            await conn.fetchval(CHECK_SUBQUERY, f"job_{index}")
        elapsed = time.monotonic() - started

    assert elapsed < 10.0, (
        f"2,000 lookups took {elapsed:.1f} s — the ledger check still scans the "
        "table per job and a soak-scale run cannot finish"
    )
