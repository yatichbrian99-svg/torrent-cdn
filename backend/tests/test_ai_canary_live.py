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
import os
import time

import pytest
import pytest_asyncio

from app.ai.pull import PullStore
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
        if await env.pull_redis.exists(f"ai:pull:park:{node_id}"):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the pull worker never parked")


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
        # the second mismatch confirms the strike.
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
