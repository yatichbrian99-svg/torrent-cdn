"""S2: the whole-ledger invariant checker, against a real Postgres database.

Each test creates its own throwaway database (so it cannot collide with the
suite's rows, and so planted violations are real rows in real tables), plants a
ledger, runs the checker, and drops the database. Skips without
``TEST_POSTGRES_URL``.

The checker is what the soak (S1/S3) and staging run, so the tests drive it the
same way an operator does: ``run_checks`` over a database URL, one pass/fail
verdict per invariant.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import asyncpg
import pytest
import pytest_asyncio

from app.ai.store import AI_TABLES_DDL
from app.database import USERS_TABLE_DDL

DSN = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not DSN, reason="needs TEST_POSTGRES_URL (real Postgres lane)"
)

ACCOUNT = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
NODE = "node_ledger_check"


def _rewrite(dsn: str, database: str) -> str:
    base, _, _ = dsn.rpartition("/")
    return f"{base}/{database}"


async def _admin(dsn: str):
    return await asyncpg.connect(dsn)


@pytest_asyncio.fixture
async def scratch():
    """A fresh database with the AI schema; dropped afterwards."""
    assert DSN is not None
    name = f"ledger_inv_{uuid.uuid4().hex[:12]}"
    admin = await _admin(DSN)
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    url = _rewrite(DSN, name)
    pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    async with pool.acquire() as conn:
        await conn.execute(USERS_TABLE_DDL)
        await conn.execute(AI_TABLES_DDL)
    try:
        yield pool, url
    finally:
        await pool.close()
        admin = await _admin(DSN)
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await admin.close()


async def _job(conn, job_id: str, **fields):
    values = {
        "job_id": job_id,
        "account_id": ACCOUNT,
        "node_id": NODE,
        "model": "m",
        "manifest_hash": "a" * 64,
        "status": "settled",
        "tier": "standard",
        "confidentiality": "none",
        "max_tokens": 8,
        "total_micro": 1000,
        "compute_micro": 700,
        "seeder_micro": 100,
        "platform_micro": 200,
        "split_compute_pct": 70,
        "split_seeder_pct": 10,
        "split_platform_pct": 20,
    }
    values.update(fields)
    columns = ", ".join(values)
    placeholders = ", ".join(f"${index}" for index in range(1, len(values) + 1))
    await conn.execute(
        f"INSERT INTO ai_jobs ({columns}) VALUES ({placeholders})",
        *values.values(),
    )


async def _settle(conn, job_id: str, total: int = 1000, *, amounts=None):
    compute = total * 70 // 100
    seeder = total * 10 // 100
    platform = total - compute - seeder
    legs = amounts or [
        (compute, "job_compute"),
        (seeder, "job_seeder"),
        (platform, "job_platform"),
    ]
    for index, (amount, kind) in enumerate(legs):
        if amount <= 0:
            continue
        credit = {
            "job_compute": f"node:{NODE}:compute",
            "job_seeder": "pool:seeders",
            "job_platform": "platform:revenue",
        }[kind]
        await conn.execute(
            """INSERT INTO ai_ledger_entries
               (debit_account, credit_account, amount_micro,
                idempotency_key, kind, job_id, created_at)
               VALUES ($1, $2, $3, $4, $5, $6, 0)""",
            f"account:{ACCOUNT}:credits",
            credit,
            amount,
            f"settle:{job_id}:{kind}:{index}",
            kind,
            job_id,
        )


async def _hold(conn, job_id: str, amount: int = 1200, status: str = "open"):
    await conn.execute(
        """INSERT INTO ai_holds (job_id, account_id, amount_micro, status)
           VALUES ($1, $2, $3, $4)""",
        job_id,
        ACCOUNT,
        amount,
        status,
    )


async def _credit(conn, account: str, amount: int):
    await conn.execute(
        """INSERT INTO ai_ledger_entries
           (debit_account, credit_account, amount_micro, idempotency_key, kind,
            created_at)
           VALUES ($1, $2, $3, $4, 'credit_purchase', 0)""",
        "gateway:test",
        f"account:{account}:credits",
        amount,
        f"credit:{account}:{amount}",
    )


def _check(report, name: str):
    return next(check for check in report.checks if check.name == name)


@pytest.mark.asyncio
async def test_a_clean_ledger_passes_every_invariant(scratch):
    from scripts.ledger_invariants import run_checks

    pool, url = scratch
    async with pool.acquire() as conn:
        await _credit(conn, ACCOUNT, 10_000)
        await _job(conn, "job_clean")
        await _settle(conn, "job_clean")
        await _hold(conn, "job_clean", status="settled")
    report = await run_checks(url)
    assert report.ok, report.describe()
    assert [check.name for check in report.checks] == [
        "ledger_balanced",
        "job_totals_match_ledger",
        "splits_exact",
        "no_negative_available",
        "no_orphan_holds",
    ]
    assert all(check.ok for check in report.checks)


@pytest.mark.asyncio
async def test_settled_total_that_disagrees_with_the_ledger_is_reported(scratch):
    from scripts.ledger_invariants import run_checks

    pool, url = scratch
    async with pool.acquire() as conn:
        await _credit(conn, ACCOUNT, 10_000)
        await _job(conn, "job_short", total_micro=1000)
        # Only 900 micro of legs: the customer was charged 1000 in the row but
        # the postings transfer 900. A one-micro gap is the smallest real bug.
        await _settle(
            conn,
            "job_short",
            amounts=[(700, "job_compute"), (100, "job_seeder"), (100, "job_platform")],
        )
    report = await run_checks(url)
    check = _check(report, "job_totals_match_ledger")
    assert not check.ok
    assert "job_short" in check.detail
    assert not report.ok


@pytest.mark.asyncio
async def test_a_split_that_is_not_exact_is_reported(scratch):
    from scripts.ledger_invariants import run_checks

    pool, url = scratch
    async with pool.acquire() as conn:
        await _credit(conn, ACCOUNT, 10_000)
        await _job(
            conn,
            "job_split",
            total_micro=1001,
            compute_micro=701,
            seeder_micro=100,
            platform_micro=200,
        )
        await _settle(conn, "job_split", total=1001)
    report = await run_checks(url)
    check = _check(report, "splits_exact")
    assert not check.ok
    assert "job_split" in check.detail


@pytest.mark.asyncio
async def test_payout_percentages_that_do_not_sum_to_100_are_reported(scratch):
    from scripts.ledger_invariants import run_checks

    pool, url = scratch
    async with pool.acquire() as conn:
        await _credit(conn, ACCOUNT, 10_000)
        await _job(conn, "job_pct", split_compute_pct=60)
        await _settle(conn, "job_pct")
    report = await run_checks(url)
    check = _check(report, "splits_exact")
    assert not check.ok
    assert "job_pct" in check.detail


@pytest.mark.asyncio
async def test_a_negative_available_balance_is_reported(scratch):
    from scripts.ledger_invariants import run_checks

    pool, url = scratch
    async with pool.acquire() as conn:
        # 500 in, 700 spent, 100 held open: available = -300.
        await _credit(conn, ACCOUNT, 500)
        await _job(conn, "job_overdrawn", status="placed")
        await _hold(conn, "job_overdrawn", amount=100)
        await _settle(conn, "job_overdrawn", total=700)
        await conn.execute(
            "UPDATE ai_jobs SET status = 'settled' WHERE job_id = 'job_overdrawn'"
        )
    report = await run_checks(url)
    check = _check(report, "no_negative_available")
    assert not check.ok
    assert ACCOUNT in check.detail


@pytest.mark.asyncio
async def test_a_hold_left_open_on_a_finished_job_is_an_orphan(scratch):
    from scripts.ledger_invariants import run_checks

    pool, url = scratch
    async with pool.acquire() as conn:
        await _credit(conn, ACCOUNT, 10_000)
        await _job(conn, "job_orphan")
        await _settle(conn, "job_orphan")
        # Settlement marks the hold settled; this one was never marked.
        await _hold(conn, "job_orphan", amount=1000, status="open")
    report = await run_checks(url)
    check = _check(report, "no_orphan_holds")
    assert not check.ok
    assert "job_orphan" in check.detail


@pytest.mark.asyncio
async def test_an_open_hold_on_an_in_flight_job_is_not_an_orphan(scratch):
    from scripts.ledger_invariants import run_checks

    pool, url = scratch
    async with pool.acquire() as conn:
        await _credit(conn, ACCOUNT, 10_000)
        await _job(conn, "job_inflight", status="placed")
        await _hold(conn, "job_inflight", amount=1200)
    report = await run_checks(url)
    assert _check(report, "no_orphan_holds").ok
    assert report.open_holds == 1
    assert report.open_hold_micro == 1200


@pytest.mark.asyncio
async def test_a_posting_to_the_same_account_on_both_sides_is_reported(scratch):
    from scripts.ledger_invariants import run_checks

    pool, url = scratch
    async with pool.acquire() as conn:
        await _credit(conn, ACCOUNT, 10_000)
        await _job(conn, "job_self")
        await _settle(conn, "job_self")
        await conn.execute(
            """INSERT INTO ai_ledger_entries
               (debit_account, credit_account, amount_micro, idempotency_key,
                kind, created_at)
               VALUES ('platform:revenue', 'platform:revenue', 5, 'self:1',
                       'job_platform', 0)"""
        )
    report = await run_checks(url)
    check = _check(report, "ledger_balanced")
    assert not check.ok
    assert "platform:revenue" in check.detail


@pytest.mark.asyncio
async def test_the_cli_exit_code_is_nonzero_for_a_broken_ledger(scratch):
    import subprocess
    import sys
    from pathlib import Path

    pool, url = scratch
    async with pool.acquire() as conn:
        await _credit(conn, ACCOUNT, 10_000)
        await _job(conn, "job_cli", total_micro=1000)
        await _settle(conn, "job_cli", amounts=[(1, "job_compute")])
    backend = Path(__file__).resolve().parents[1]
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "scripts/ledger_invariants.py", "--database-url", url],
        cwd=backend,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "job_totals_match_ledger" in result.stdout
