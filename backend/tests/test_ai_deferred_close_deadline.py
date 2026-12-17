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
from app.ai.models import Confidentiality, GatewayMeasurement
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


async def _seed_job(
    store, coordinator, account_id, index: int, *, output_tokens: int = 3
):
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
                "output_tokens": output_tokens,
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


class _SettlementStarvedStore(_PoolBoundStore):
    """The measurement saved, then the request's pool budget is spent.

    C12/Z1: the gateway measurement path runs inside the customer's request, so
    it shares the request's single pool-wait budget. On a saturated host the
    request spends that budget before settlement (C11 S-b: 38 jobs with a
    saved measurement and no settle). This store reproduces the exact call in
    that position: every read succeeds, and the settlement's pool acquire
    raises the same ``TimeoutError`` the middleware would produce.
    """

    def __init__(self, settings, pool) -> None:
        super().__init__(settings, pool)
        self.starve_settlement = False

    async def get_ack(self, job_id):
        if self.starve_settlement:
            raise TimeoutError("db pool wait budget exhausted for this request")
        return await super().get_ack(job_id)


async def _seed_measured_job(store, account_id, index: int) -> str:
    job_id = await _seed_job(store, None, account_id, index)
    # The worker received 3 output tokens; the gateway delivered 2.
    await store.save_receipt(
        job_id,
        "gateway",
        "node-deadline",
        {
            "job_id": job_id,
            "prompt_tokens": 4,
            "completion_tokens": 2,
            "token_frames": 2,
            "output_sha256": "d" * 64,
            "measured_at": 1,
        },
    )
    return job_id


def _measured_coordinator(store):
    return Coordinator(
        store=store,
        keyring=KeyRing.generate("coordinator-test"),
        settings=store.settings,
    )


@pytest.mark.asyncio
async def test_a_measurement_whose_settlement_lost_the_budget_still_settles():
    settings = _settings()
    pool = _TimedPool(_RecordingPool())
    store = _SettlementStarvedStore(settings, pool)
    await store.init()
    account_id = "33333333-3333-4333-8333-333333333333"
    await store.credit(
        account_id,
        1_000_000,
        source="c12-test",
        idempotency_key="c12-starved-measurement",
        kind="credit_purchase",
    )
    job_id = await _seed_measured_job(store, account_id, 1)
    coordinator = _measured_coordinator(store)
    store.starve_settlement = True
    response = await coordinator.submit_gateway_measurement(
        job_id,
        GatewayMeasurement(
            job_id=job_id,
            prompt_tokens=4,
            completion_tokens=2,
            token_frames=2,
            output_sha256="d" * 64,
            measured_at=1,
        ),
    )
    assert response.status.value == "running"
    store.starve_settlement = False
    # The recovery task runs in the background; await it as the server would.
    await asyncio.gather(*list(coordinator._background_settles))
    job = await store.get_job(job_id)
    assert job.status == "settled", (
        "the measurement was saved but the job stayed placed: the start watchdog "
        "will fail it as pull_start_timeout and strike an honest worker"
    )
    assert job.output_tokens == 2
    assert await store.held_micro(account_id) == 0


@pytest.mark.asyncio
async def test_the_deferred_close_settles_a_measured_job_left_placed():
    settings = _settings()
    pool = _TimedPool(_RecordingPool())
    store = _SettlementStarvedStore(settings, pool)
    await store.init()
    account_id = "44444444-4444-4444-8444-444444444444"
    await store.credit(
        account_id,
        1_000_000,
        source="c12-test",
        idempotency_key="c12-starved-deferred",
        kind="credit_purchase",
    )
    job_id = await _seed_measured_job(store, account_id, 2)
    coordinator = _measured_coordinator(store)
    # A receipt arrived, deferred, and the measurement landed while the
    # measurement path failed to settle: the job is still placed.
    await coordinator._settle_unmeasured_later(job_id, 0.0)
    job = await store.get_job(job_id)
    assert job.status == "settled"
    assert job.output_tokens == 2
    assert await store.held_micro(account_id) == 0


class _FreshConsumer:
    """A gateway frame consumer whose last progress marker is ``age`` s old."""

    def __init__(self, age: float = 0.0) -> None:
        self.age = age
        self.calls = 0

    async def consumer_age(self, job_id: str) -> float:
        self.calls += 1
        return self.age


def _late_settings() -> AISettings:
    return _settings().model_copy(
        update={
            "pull_gateway_idle_timeout_seconds": 0.4,
            "pull_frame_poll_seconds": 0.05,
        }
    )


async def _late_job(store, account_id: str, index: int) -> str:
    return await _seed_job(store, None, account_id, index, output_tokens=14)


async def _late_measurement(coordinator, job_id: str, delay: float) -> None:
    await asyncio.sleep(delay)
    await coordinator.submit_gateway_measurement(
        job_id,
        GatewayMeasurement(
            job_id=job_id,
            prompt_tokens=4,
            completion_tokens=14,
            token_frames=7,
            output_sha256="e" * 64,
            measured_at=1,
        ),
    )


@pytest.mark.asyncio
async def test_a_late_abort_measurement_is_not_capped_by_missing_measurement():
    """C12/Z2b: the 5 s R9 close beat the abort-path measurement by 55 s.

    In S-a the pull gateway waited out its 60 s idle timeout, then
    ``_measured_on_every_exit`` wrote the F1-a measurement at 60.1 s, while the
    deferred close had already settled at zero at 5 s. That produced one
    ``capped_by_missing_measurement`` job. While a live frame consumer's
    progress marker is fresh, the close must wait until that consumer's idle
    deadline (the same bound the gateway uses), then close at zero only if no
    measurement arrived.
    """
    settings = _late_settings()
    store = _PoolBoundStore(settings, _TimedPool(_RecordingPool()))
    await store.init()
    account_id = "55555555-5555-4555-8555-555555555555"
    await store.credit(
        account_id,
        1_000_000,
        source="c12-z2b",
        idempotency_key="c12-z2b-counter",
        kind="credit_purchase",
    )
    job_id = await _late_job(store, account_id, 41)
    coordinator = Coordinator(
        store=store,
        keyring=KeyRing.generate("coordinator-test"),
        settings=settings,
    )
    coordinator.pull_frames = _FreshConsumer(0.02)
    close = coordinator._settle_unmeasured_after_window(job_id, 0.05)
    await asyncio.gather(close, _late_measurement(coordinator, job_id, 0.15))
    job = await store.get_job(job_id)
    assert job is not None and job.status == "settled"
    assert job.output_tokens == 14, (
        "the deferred close settled at zero before the abort measurement landed"
    )
    assert await store.held_micro(account_id) == 0


@pytest.mark.asyncio
async def test_fifty_late_measurements_per_exit_path_across_two_replicas():
    """C12/Z2b: 50 runs on each exit path, split across two coordinator replicas."""
    settings = _late_settings()
    store = _PoolBoundStore(settings, _TimedPool(_RecordingPool()))
    await store.init()
    keyring = KeyRing.generate("coordinator-test")
    replicas = [
        Coordinator(store=store, keyring=keyring, settings=settings),
        Coordinator(store=store, keyring=keyring, settings=settings),
    ]
    account_id = "66666666-6666-4666-8666-666666666666"
    await store.credit(
        account_id,
        5_000_000,
        source="c12-z2b-fifty",
        idempotency_key="c12-z2b-fifty-counter",
        kind="credit_purchase",
    )
    results: dict[str, list[int]] = {"abort": [], "final": []}
    for path_index, (path, delay) in enumerate((("abort", 0.15), ("final", 0.25))):
        outcomes = []
        for index in range(50):
            job_id = await _late_job(store, account_id, path_index * 1000 + index)
            replica = replicas[index % 2]
            replica.pull_frames = _FreshConsumer(0.02)
            close = replica._settle_unmeasured_after_window(job_id, 0.05)
            await asyncio.gather(close, _late_measurement(replica, job_id, delay))
            job = await store.get_job(job_id)
            assert job is not None
            outcomes.append(job.output_tokens)
        results[path] = outcomes
    assert results["abort"] == [14] * 50
    assert results["final"] == [14] * 50
    assert await store.held_micro(account_id) == 0
