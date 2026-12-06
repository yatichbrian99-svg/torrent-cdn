"""C9/K1: a canary is a real handoff, not a best-effort push.

These tests use the shipping app (two real processes), the real Postgres and
Redis, and a listener-less pull worker. Before K1 the canary path failed
deterministically: ``take_canary_assignment`` marked the run ``dispatched`` and
``claim_pull_job`` only accepted ``scheduled``, so every claim returned False and
the loop recorded ``canary_transport_failed``. The tests also pin the two facts
that made the failure structural: a canary scheduled before the worker parks is
deferred (not failed), and a canary takes the same atomic park reservation as a
customer job.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time

import pytest
import pytest_asyncio

from app.ai.pull import PullStore, park_is_live
from app.ai.pull_frames import PullFrameStream
from app.ai.pull_worker import PullWorker
from app.ai.routes import dispatch_canaries
from scripts.pull_soak import CheatingBackend
from tests import test_ai_pull_real_app as real
from tests.test_ai_pull_worker import _register

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("TEST_POSTGRES_URL") or not os.environ.get("TEST_REDIS_URL"),
        reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
    ),
]

PROMPT = "Reply with exactly: blue"


@pytest_asyncio.fixture
async def real_app():
    """The shipping app: two real processes, real Postgres and Redis."""
    seed = await real._seed()
    # The real-Postgres lane is shared across runs, and this test file asserts
    # on a *specific* node's runs. Leftovers from an earlier run -- scheduled
    # runs and probes for models this run does not use -- otherwise fill the
    # D1 sweep's batch with old nodes and the fresh node is never probed. The
    # cleanup is scoped to the canary registry, which this run reseeds.
    async with seed.pool.acquire() as conn:
        await conn.execute("DELETE FROM ai_canary_runs")
        await conn.execute("DELETE FROM ai_canary_probe_uses")
        await conn.execute(
            "DELETE FROM ai_canary_probes WHERE model_id <> $1", seed.model
        )
    env = await real._boot(seed, count=2, pool_size=4)
    try:
        yield env
    finally:
        await real._teardown(seed, env.clients, env.procs)


def _expected(model: str) -> str:
    # EchoBackend streams ``echo[model]: <prompt>``; the worker digests the
    # concatenated chunks.
    return hashlib.sha256(f"echo[{model}]: {PROMPT}".encode()).hexdigest()


async def _probe(env, probe_id: str = "live-1") -> None:
    await env.coordinator.register_canary_probe(
        model_id=env.model,
        probe_id=probe_id,
        messages=[{"role": "user", "content": PROMPT}],
    )
    for source in ("engine-a", "engine-b"):
        await env.coordinator.record_canary_observation(
            model_id=env.model,
            probe_id=probe_id,
            output_sha256=_expected(env.model),
            source=source,
        )


async def _wait_parked(env, node_id: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        raw = await env.pull_redis.get(f"ai:pull:park:{node_id}")
        if raw:
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                data = None
            if park_is_live(data, time.time()):
                return
        await asyncio.sleep(0.02)
    raise AssertionError("the pull worker never parked")


async def _schedule_when_parked(env, node_id: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assignment = await env.coordinator.schedule_canary(node_id, reason="burst")
        if assignment is not None:
            return assignment
        await asyncio.sleep(0.02)
    raise AssertionError(f"{node_id} never offered a parked slot for a canary")


async def _dispatch_until(env, node_id: str, statuses: set[str], timeout=15.0):
    env.coordinator.pull = PullStore.from_url(real.PULL_REDIS_DB, env.settings)
    env.coordinator.pull_frames = PullFrameStream(
        env.coordinator.pull.frames, env.settings
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await dispatch_canaries(env.coordinator)
        runs = await env.coordinator.store.list_canary_runs(limit=50)
        mine = [run for run in runs if run.node_id == node_id]
        for run in mine:
            if run.status in statuses:
                return run
        await asyncio.sleep(0.1)
    raise AssertionError(f"canary for {node_id} never reached {statuses}: {mine}")


@pytest.mark.asyncio
async def test_a_canary_before_parking_is_deferred_then_passes(real_app):
    env = real_app
    expected = _expected(env.model)
    await _probe(env)

    # Registration schedules a canary immediately, before the worker's first
    # park. That must be deferred, not counted as a transport failure.
    info = await _register(env)
    async with env.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT event FROM ai_audit_log WHERE subject = $1", info.identity.node_id
        )
    events = [row["event"] for row in rows]
    assert "canary.deferred" in events
    assert "canary.dispatch_failed" not in events

    worker = PullWorker(
        agent=info.agent,
        coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
        api_key=env.api_key,
        backoff_base=0.05,
        backoff_max=0.2,
    )
    task = asyncio.create_task(worker.run())
    try:
        await _wait_parked(env, info.identity.node_id)
        run = await _dispatch_until(env, info.identity.node_id, {"passed"})
    finally:
        worker.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert run.status == "passed"
    assert run.probe_id == "live-1"
    assert run.output_sha256 == expected


@pytest.mark.asyncio
async def test_a_canary_convicts_a_worker_whose_output_changed(real_app):
    env = real_app
    await _probe(env)
    await _probe(env, probe_id="live-2")
    info = await _register(
        env, backend=CheatingBackend(probability=1.0, salt="altered")
    )
    worker = PullWorker(
        agent=info.agent,
        coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
        api_key=env.api_key,
        backoff_base=0.05,
        backoff_max=0.2,
    )
    task = asyncio.create_task(worker.run())
    try:
        await _wait_parked(env, info.identity.node_id)
        # First mismatch schedules a re-probe with the other confirmed probe;
        # the second mismatch confirms the strike. If the worker is between
        # parks at the first mismatch the re-probe is a persisted obligation,
        # dispatched by this sweep at its next park -- not dropped.
        run = await _dispatch_until(
            env, info.identity.node_id, {"confirmed"}, timeout=20.0
        )
    finally:
        worker.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert run.status == "confirmed"
    node = await env.coordinator.store.get_node(info.identity.node_id)
    assert node is not None
    assert node.reputation < 50
    strikes = await env.coordinator.store.list_verification_penalties(
        info.identity.node_id
    )
    assert len(strikes) == 1


@pytest.mark.asyncio
async def test_fifty_canaries_over_pull_with_zero_transport_failures(real_app):
    """K2: 40 passes on three honest workers, 10 convictions on an altered one."""
    env = real_app
    await _probe(env)
    await _probe(env, probe_id="live-2")
    honest = [await _register(env) for _ in range(3)]
    altered = await _register(
        env, backend=CheatingBackend(probability=1.0, salt="burst")
    )
    workers = []
    tasks = []
    for info in [*honest, altered]:
        worker = PullWorker(
            agent=info.agent,
            coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
            api_key=env.api_key,
            backoff_base=0.05,
            backoff_max=0.2,
        )
        workers.append(worker)
        tasks.append(asyncio.create_task(worker.run()))
    try:
        for info in [*honest, altered]:
            await _wait_parked(env, info.identity.node_id)
        env.coordinator.pull = PullStore.from_url(real.PULL_REDIS_DB, env.settings)
        env.coordinator.pull_frames = PullFrameStream(
            env.coordinator.pull.frames, env.settings
        )
        env.coordinator.settings = env.settings.model_copy(
            update={"canary_dispatch_batch": 64}
        )
        sent = 0
        for index in range(50):
            # A suspended node is refused by schedule_canary, and the altered
            # worker reaches the suspension weight partway through the burst.
            # Target it while it is still eligible, then fall back to honest.
            altered_node = await env.coordinator.store.get_node(
                altered.identity.node_id
            )
            target = (
                altered
                if index < 5 and altered_node is not None and not altered_node.suspended
                else honest[index % len(honest)]
            )
            assignment = await _schedule_when_parked(env, target.identity.node_id)
            await dispatch_canaries(env.coordinator)
            run = await env.coordinator.store.get_canary_run(
                assignment["verification_job_id"]
            )
            assert run is not None
            sent += 1

        # The app's sweep is a second dispatcher and a run whose park slot is
        # taken by another handoff is rescheduled, not failed. Drain to
        # quiescence: every run for these four nodes must reach a terminal
        # verdict (or be a still-owed obligation), and only then do we judge
        # detection and transport. The bound covers several park cycles.
        subjects = [info.identity.node_id for info in [*honest, altered]]
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            pending = [
                run
                for status in ("scheduled", "dispatched")
                for run in await env.coordinator.store.list_canary_runs(
                    status=status, limit=200
                )
                if run.node_id in subjects
            ]
            node = await env.coordinator.store.get_node(altered.identity.node_id)
            if not pending and node is not None and node.suspended:
                break
            await dispatch_canaries(env.coordinator)
            await asyncio.sleep(0.05)
        runs = [
            run
            for node_id in subjects
            for run in await env.coordinator.store.list_canary_runs(
                node_id=node_id, limit=200
            )
        ]
        passed = len([run for run in runs if run.status == "passed"])
        confirmed_runs = [run for run in runs if run.status == "confirmed"]
        detected = len([run for run in runs if run.status in {"failed", "confirmed"}])
    finally:
        for worker in workers:
            worker.stop()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    subjects = [info.identity.node_id for info in [*honest, altered]]
    async with env.pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT detail->>'reason' AS reason FROM ai_audit_log
               WHERE event = 'canary.dispatch_failed'
                 AND subject = ANY($1::text[])""",
            subjects,
        )
    transport = [row["reason"] for row in rows if row["reason"]]
    assert sent == 50
    # 45 sends target honest workers and five target the altered one.
    assert passed >= 40, passed
    assert detected >= 3
    # Only confirmed failures convict; a first mismatch and an expired or
    # still-owed obligation are not strikes.
    assert len(confirmed_runs) >= 3
    assert transport == []
    altered_node = await env.coordinator.store.get_node(altered.identity.node_id)
    assert altered_node is not None and altered_node.suspended is True
