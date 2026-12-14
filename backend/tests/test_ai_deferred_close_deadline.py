"""The deferred settlement close must run even when its request spent the budget.

C11/B1 integration: ``_settle_unmeasured_after_window`` is spawned from the
client's receipt request. With the old ``asyncio.create_task`` the spawned task
inherited that request's absolute pool deadline, so after the 5 s window its
first acquire raised ``TimeoutError`` and the job waited for the TTL sweep (C10
measured 27 such jobs). Here the store touches a real ``_TimedPool`` on every
call, the request budget is exhausted before the task is spawned, and the close
must still settle the job and release its hold — 50 runs, two coordinator
instances sharing the store, with no sweep.

The store is in-memory; the pool is a recording stand-in. What this test proves
is the scheduling contract (a task spawned from a request has no deadline),
which is store-independent — the same task does the same first acquire against
Postgres. The full-Postgres soak in C11/B3 proves it end to end.
"""

import asyncio

import pytest

from app.ai.config import AISettings
from app.ai.keyring import KeyRing
from app.ai.models import Confidentiality
from app.ai.service import Coordinator
from app.ai.store import JobRecord, MemoryStore, ModelRecord, Split
from app.database import _TimedPool, pool_wait_budget
from tests.test_db_pool_budget import _RecordingPool


class _PoolBoundStore(MemoryStore):
    """Every store call takes a connection from the timed pool first."""

    def __init__(self, settings, pool) -> None:
        super().__init__(settings)
        self.pool = pool

    async def _touch(self) -> None:
        async with self.pool.acquire() as conn:
            await conn.fetchval("SELECT 1")

    async def get_job(self, job_id):
        await self._touch()
        return await super().get_job(job_id)

    async def get_receipt(self, job_id):
        await self._touch()
        return await super().get_receipt(job_id)

    async def get_gateway_measurement(self, job_id):
        await self._touch()
        return await super().get_gateway_measurement(job_id)

    async def get_ack(self, job_id):
        await self._touch()
        return await super().get_ack(job_id)

    async def settle_job(self, job, **kwargs):
        await self._touch()
        return await super().settle_job(job, **kwargs)

    async def release_hold(self, job_id):
        await self._touch()
        return await super().release_hold(job_id)

    async def audit(self, event, **kwargs):
        await self._touch()
        return await super().audit(event, **kwargs)


def _settings() -> AISettings:
    return AISettings(
        environment="development",
        api_key_pepper="unit-test-pepper-not-a-real-secret",
        coordinator_key_file=None,
        ticket_ttl_seconds=120,
        signup_credits=500,
        rate_limit_per_minute=10_000,
        rate_limit_burst=10_000,
        gateway_measurement_wait_seconds=0.05,
        gateway_billing_authority=True,
    )


async def _seed_job(store, coordinator, account_id, index: int):
    job_id = f"{index:032x}"
    job = JobRecord(
        job_id=job_id,
        account_id=account_id,
        node_id="node-deadline",
        model="llama-3.1-8b-instruct",
        manifest_hash="a" * 64,
        status="placed",
        tier="standard",
        confidentiality=Confidentiality.NONE.value,
        max_tokens=32,
        max_price_micro=1000,
        prompt_tokens_estimate=4,
        hold_micro=500,
        ticket_hash="b" * 64,
        price_effective_from=0,
        split=Split(),
        input_micro_per_mtok=3_000_000,
        output_micro_per_mtok=6_000_000,
        created_at=0,
        via_gateway=True,
    )
    await store.create_job(job)
    await store.place_hold(job_id, account_id, 500)
    await store.save_receipt(
        job_id,
        "worker",
        "node-deadline",
        {
            "payload": {
                "job_id": job_id,
                "node_id": "node-deadline",
                "account_id": account_id,
                "model": "llama-3.1-8b-instruct",
                "manifest_hash": "a" * 64,
                "input_tokens": 4,
                "output_tokens": 3,
                "output_sha256": "c" * 64,
                "started_at": 0,
                "finished_at": 1,
            }
        },
    )
    return job_id


@pytest.mark.asyncio
async def test_fifty_deferred_closes_fire_after_a_spent_request_budget():
    settings = _settings()
    recording = _RecordingPool()
    pool = _TimedPool(recording)
    store = _PoolBoundStore(settings, pool)
    await store.init()
    model = ModelRecord(
        model_id="llama-3.1-8b-instruct",
        name="Llama 3.1 8B Instruct",
        format="safetensors",
        manifest_hash="a" * 64,
        size_bytes=16 * 1024**3,
        required_vram_gb=8,
        license_note="test",
        allowlisted=True,
        price_class="small",
        input_micro_per_mtok=3_000_000,
        output_micro_per_mtok=6_000_000,
        effective_from=0,
        history=[(0, 3_000_000, 6_000_000)],
    )
    store.models[model.model_id] = model
    keyring = KeyRing.generate("coordinator-test")
    replica_a = Coordinator(store=store, keyring=keyring, settings=settings)
    replica_b = Coordinator(store=store, keyring=keyring, settings=settings)
    account_id = "22222222-2222-4222-8222-222222222222"
    await store.credit(
        account_id,
        1_000_000,
        source="c11-test",
        idempotency_key="c11-deferred-close",
        kind="credit_purchase",
    )

    tasks = []
    for index in range(50):
        job_id = await _seed_job(store, replica_a, account_id, index)
        # The request spends its whole budget before spawning the close.
        with pool_wait_budget(0.001):
            await asyncio.sleep(0.005)
            coordinator = replica_a if index % 2 == 0 else replica_b
            tasks.append(coordinator._settle_unmeasured_after_window(job_id, 0.05))
    await asyncio.gather(*tasks)

    remaining = await asyncio.gather(
        *(store.get_job(f"{index:032x}") for index in range(50))
    )
    assert [job.status for job in remaining] == ["settled"] * 50
    assert await store.held_micro(account_id) == 0
    assert recording.timeouts, "the store never touched the pool"
