"""C13/Y1: one job has one settlement posting, even with stale callers.

Regression for job 04c3cce959564d6e807b3176ebefc113 in the C12 final S-b:
the deferred close settled with no gateway measurement (24 micro), then the
late measurement settled the stale job again (66 micro). The ledger kept the
first 24 micro because the idempotency keys collided, while the job row was
overwritten with 66 micro, failing ledger_invariants.
"""

from __future__ import annotations

import asyncio
import copy
import os
import uuid
from contextlib import asynccontextmanager

import asyncpg
import pytest

from app.ai.config import AISettings
from app.ai.keyring import KeyRing
from app.ai.models import Confidentiality
from app.ai.service import Coordinator
from app.ai.store import (
    AI_TABLES_DDL,
    JobRecord,
    MemoryStore,
    PostgresStore,
    Split,
)

DSN = os.environ.get("TEST_POSTGRES_URL")


def _settings(**overrides) -> AISettings:
    values = {
        "environment": "development",
        "api_key_pepper": "unit-test-pepper-not-a-real-secret",
        "coordinator_key_file": None,
        "ticket_ttl_seconds": 120,
        "signup_credits": 500,
        "rate_limit_per_minute": 10_000,
        "rate_limit_burst": 10_000,
        "gateway_measurement_wait_seconds": 0.05,
        "gateway_billing_authority": True,
    }
    values.update(overrides)
    return AISettings(**values)


def _job(job_id: str, account_id: str, *, via_gateway: bool = True) -> JobRecord:
    return JobRecord(
        job_id=job_id,
        account_id=account_id,
        node_id="node-settlement",
        model="llama-3.1-8b-instruct",
        manifest_hash="a" * 64,
        status="placed",
        tier="standard",
        confidentiality=Confidentiality.NONE.value,
        max_tokens=32,
        max_price_micro=1000,
        prompt_tokens_estimate=8,
        hold_micro=312,
        ticket_hash="b" * 64,
        price_effective_from=0,
        split=Split(),
        input_micro_per_mtok=3_000_000,
        output_micro_per_mtok=2_000_000,
        created_at=0,
        via_gateway=via_gateway,
    )


async def _receipt(store, job: JobRecord) -> None:
    await store.save_receipt(
        job.job_id,
        "worker",
        job.node_id,
        {
            "payload": {
                "job_id": job.job_id,
                "node_id": job.node_id,
                "account_id": job.account_id,
                "model": job.model,
                "manifest_hash": job.manifest_hash,
                "input_tokens": 8,
                "output_tokens": 15,
                "output_sha256": "c" * 64,
                "started_at": 0,
                "finished_at": 1,
            }
        },
    )


def _totals_match(total_ledger: int, job: JobRecord) -> bool:
    return (
        total_ledger == job.total_micro
        and job.compute_micro + job.seeder_micro + job.platform_micro == job.total_micro
    )


@pytest.mark.asyncio
async def test_memory_store_stale_second_settlement_posts_nothing_and_keeps_totals():
    settings = _settings()
    store = MemoryStore(settings)
    await store.init()
    await store.credit(
        "acc-settlement",
        10_000,
        source="test:purchase",
        idempotency_key="test:purchase:1",
        kind="purchase",
    )
    job = _job("mem-stale-settle", "acc-settlement")
    await store.create_job(job)
    await store.place_hold(job.job_id, job.account_id, job.hold_micro)
    await _receipt(store, job)
    stored_job = await store.get_job(job.job_id)
    assert stored_job is not None
    stale_a = copy.deepcopy(stored_job)
    stale_b = copy.deepcopy(stored_job)

    first = await store.settle_job(
        stale_a, input_tokens=8, output_tokens=0, total_micro=24, dispute_reason=None
    )
    second = await store.settle_job(
        stale_b, input_tokens=8, output_tokens=7, total_micro=66, dispute_reason=None
    )
    stored = await store.get_job(job.job_id)
    assert stored is not None
    entries = [
        e
        for e in store.ledger.entries
        if e.job_id == job.job_id and e.kind.startswith("job_")
    ]
    ledger_total = sum(e.amount_micro for e in entries)
    assert len(entries) == 3
    assert _totals_match(ledger_total, stored)
    assert stored.total_micro == 24
    assert stored.output_tokens == 0
    assert first.total_micro == 24
    assert second.total_micro == 24
    assert second.output_tokens == 0


@asynccontextmanager
async def _pg_store():
    if not DSN:
        pytest.skip("TEST_POSTGRES_URL not set")
    from app.database import USERS_TABLE_DDL

    pool = await asyncpg.create_pool(DSN, min_size=2, max_size=12)
    async with pool.acquire() as conn:
        await conn.execute(USERS_TABLE_DDL)
        await conn.execute(AI_TABLES_DDL)
    store = PostgresStore(pool, _settings())
    account_id = str(uuid.uuid4())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO users (id, email, password_hash, verified, is_admin)
               VALUES ($1, $2, 'x', TRUE, FALSE)""",
            uuid.UUID(account_id),
            f"settle-{account_id}@example.test",
        )
        await conn.execute(
            "INSERT INTO ai_accounts (account_id) VALUES ($1)",
            uuid.UUID(account_id),
        )
        await conn.execute(
            """INSERT INTO ai_nodes (
                   node_id, identity_public_key, identity_key_id,
                   session_public_key, models
               ) VALUES ('node-settlement', 'pub', 'kid', 'sess', $1)
               ON CONFLICT (node_id) DO NOTHING""",
            ["llama-3.1-8b-instruct"],
        )
    await store.credit(
        account_id,
        10_000,
        source="test:purchase",
        idempotency_key=f"test:purchase:{account_id}",
        kind="purchase",
    )
    try:
        yield store, account_id
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM ai_ledger_entries WHERE debit_account = $1 OR credit_account = $1",
                f"account:{account_id}:credits",
            )
            await conn.execute(
                "DELETE FROM ai_holds WHERE account_id = $1", uuid.UUID(account_id)
            )
            await conn.execute(
                "DELETE FROM ai_jobs WHERE account_id = $1", uuid.UUID(account_id)
            )
            await conn.execute(
                "DELETE FROM ai_accounts WHERE account_id = $1", uuid.UUID(account_id)
            )
            await conn.execute("DELETE FROM users WHERE id = $1", uuid.UUID(account_id))
        await pool.close()


async def _ledger_rows(store: PostgresStore, job_id: str):
    async with store.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT kind, amount_micro FROM ai_ledger_entries WHERE job_id = $1 AND kind IN ('job_compute','job_seeder','job_platform')",
            job_id,
        )
    return rows


@pytest.mark.asyncio
async def test_postgres_store_stale_second_settlement_posts_nothing_and_keeps_totals():
    async with _pg_store() as (store, account_id):
        job = _job(f"pg-stale-{uuid.uuid4().hex[:12]}", account_id)
        await store.create_job(job)
        await store.place_hold(job.job_id, job.account_id, job.hold_micro)
        await _receipt(store, job)
        stale_a = await store.get_job(job.job_id)
        stale_b = await store.get_job(job.job_id)
        assert stale_a is not None and stale_b is not None

        await store.settle_job(
            stale_a,
            input_tokens=8,
            output_tokens=0,
            total_micro=24,
            dispute_reason=None,
        )
        second = await store.settle_job(
            stale_b,
            input_tokens=8,
            output_tokens=7,
            total_micro=66,
            dispute_reason=None,
        )
        stored = await store.get_job(job.job_id)
        assert stored is not None
        rows = await _ledger_rows(store, job.job_id)
        ledger_total = sum(int(r["amount_micro"]) for r in rows)
        assert len(rows) == 3
        assert _totals_match(ledger_total, stored)
        assert stored.total_micro == 24
        assert second.total_micro == 24


@pytest.mark.asyncio
async def test_postgres_store_concurrent_two_settlements_post_once():
    async with _pg_store() as (store, account_id):
        job = _job(f"pg-race-{uuid.uuid4().hex[:12]}", account_id)
        await store.create_job(job)
        await store.place_hold(job.job_id, job.account_id, job.hold_micro)
        stale_a = await store.get_job(job.job_id)
        stale_b = await store.get_job(job.job_id)
        assert stale_a is not None and stale_b is not None
        await asyncio.gather(
            store.settle_job(
                stale_a,
                input_tokens=8,
                output_tokens=0,
                total_micro=24,
                dispute_reason=None,
            ),
            store.settle_job(
                stale_b,
                input_tokens=8,
                output_tokens=7,
                total_micro=66,
                dispute_reason=None,
            ),
        )
        stored = await store.get_job(job.job_id)
        assert stored is not None
        rows = await _ledger_rows(store, job.job_id)
        assert len(rows) == 3
        assert _totals_match(sum(int(r["amount_micro"]) for r in rows), stored)


@pytest.mark.asyncio
async def test_service_deferred_close_then_late_measurement_posts_once():
    async with _pg_store() as (store, account_id):
        job = _job(f"pg-service-{uuid.uuid4().hex[:12]}", account_id)
        await store.create_job(job)
        await store.place_hold(job.job_id, job.account_id, job.hold_micro)
        await _receipt(store, job)
        receipt_doc = await store.get_receipt(job.job_id)
        assert receipt_doc is not None
        from app.ai.receipts import ReceiptPayload

        receipt = ReceiptPayload(**receipt_doc["payload"])
        coordinator = Coordinator(
            store=store,
            keyring=KeyRing.generate("coordinator-c13"),
            settings=store.settings,
        )
        stale = await store.get_job(job.job_id)
        assert stale is not None
        first = await coordinator._reconcile_and_settle(
            stale, receipt, allow_wait=False
        )
        assert first.total_micro == 24
        # Late gateway measurement lands after the stale close.
        stale_second = await store.get_job(job.job_id)
        assert stale_second is not None
        # Force the stale-job window: both paths held a pre-settlement snapshot.
        stale_second.status = "placed"
        from app.ai.models import GatewayMeasurement

        await coordinator.submit_gateway_measurement(
            job.job_id,
            GatewayMeasurement(
                job_id=job.job_id,
                prompt_tokens=8,
                completion_tokens=15,
                token_frames=7,
                output_sha256="d" * 64,
                measured_at=1,
            ),
        )
        await coordinator._reconcile_and_settle(stale_second, receipt, allow_wait=False)
        stored = await store.get_job(job.job_id)
        assert stored is not None
        rows = await _ledger_rows(store, job.job_id)
        assert len(rows) == 3
        assert _totals_match(sum(int(r["amount_micro"]) for r in rows), stored)
        assert stored.total_micro == 24
        assert stored.dispute_reason == "gateway_measured_after_settlement"
