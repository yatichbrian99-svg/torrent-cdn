"""C10/D1: the canary sweep is a schedule, not a random draw.

Before D1 the background sweep shuffled the eligible nodes and scheduled a run
for the first one it could, so a cheater was probed with probability
``1 / nodes`` per interval and could go many intervals untouched. The tests
below pin the replacement: every eligible node has a persisted
``canary_next_due``, the sweep probes the most overdue first (ties by node id),
the period is jittered deterministically, and a probe that could not be handed
off at this park is retried at the next tick rather than skipped for an
interval.

Bound: with ``interval`` and ``jitter`` the worst case is
``interval * (1 + jitter) + tick`` seconds, ``tick = max(5, min(60, interval // 6))``.
At the defaults (600 s, 0.1, 60 s) that is 720 s.
"""

from __future__ import annotations

import hashlib

import pytest

from app.ai.routes import _canary_period, dispatch_canaries

MODEL = "llama-3.1-8b-instruct"
PROMPT = "Reply with exactly: blue"


def _bound(settings) -> int:
    interval = max(30, int(settings.canary_interval_seconds))
    tick = max(5, min(60, interval // 6))
    return int(interval * (1 + settings.canary_jitter_fraction)) + tick


async def _online(ai_env, ai_worker_factory, count: int) -> list[str]:
    """Register nodes before any probe exists, so registration schedules none."""
    nodes = []
    for _ in range(count):
        agent = await ai_worker_factory()
        ai_env.store.nodes[agent.identity.node_id].models = [MODEL]
        ai_env.store.nodes[agent.identity.node_id].last_heartbeat = 1
        nodes.append(agent.identity.node_id)
    return nodes


async def _probe(ai_env) -> None:
    await ai_env.coordinator.register_canary_probe(
        model_id=MODEL,
        probe_id="schedule-1",
        messages=[{"role": "user", "content": PROMPT}],
    )
    expected = hashlib.sha256(f"echo[{MODEL}]: {PROMPT}".encode()).hexdigest()
    for source in ("engine-a", "engine-b"):
        await ai_env.coordinator.record_canary_observation(
            model_id=MODEL,
            probe_id="schedule-1",
            output_sha256=expected,
            source=source,
        )


async def _dispatch(ai_env) -> None:
    """One sweep, with the worker endpoint unreachable (as in this lane)."""
    await dispatch_canaries(ai_env.coordinator)
    for run in await ai_env.store.list_canary_runs(status="scheduled", limit=100):
        await ai_env.store.update_canary_run(
            run.job_id, status="failed", reason="endpoint_unreachable"
        )


@pytest.mark.asyncio
async def test_every_node_is_probed_within_the_bound_under_no_load(
    ai_env, ai_worker_factory
):
    nodes = await _online(ai_env, ai_worker_factory, 5)
    await _probe(ai_env)
    now = 1_000
    ai_env.coordinator.clock = lambda: now
    bound = _bound(ai_env.settings)

    probed: dict[str, int] = {}
    tick = 30
    while now < 1_000 + bound:
        await _dispatch(ai_env)
        for run in await ai_env.store.list_canary_runs(limit=100):
            probed.setdefault(run.node_id, now)
        now += tick

    assert set(probed) == set(nodes), (probed, nodes)
    assert max(probed.values()) - 1_000 <= bound


@pytest.mark.asyncio
async def test_the_sweep_is_deterministic_and_most_overdue_first(
    ai_env, ai_worker_factory
):
    nodes = sorted(await _online(ai_env, ai_worker_factory, 5))
    await _probe(ai_env)
    ai_env.coordinator.clock = lambda: 1_000

    await _dispatch(ai_env)
    first = [run.node_id for run in await ai_env.store.list_canary_runs(limit=100)]
    batch = ai_env.settings.canary_dispatch_batch
    assert first == nodes[:batch]

    # Only the node made due is probed next, and it is the most overdue one.
    for node_id in nodes:
        await ai_env.store.set_canary_due(node_id, 2_000)
    await ai_env.store.set_canary_due(nodes[-1], 900)
    await _dispatch(ai_env)
    runs = await ai_env.store.list_canary_runs(limit=100)
    assert {run.node_id for run in runs} == set(nodes)
    assert len(runs) == batch + 1
    node = await ai_env.store.get_node(nodes[-1])
    assert node is not None and node.canary_next_due is not None
    assert node.canary_next_due > 1_000


def test_the_period_is_jittered_deterministically(ai_env):
    interval = 600
    jitter = ai_env.settings.canary_jitter_fraction
    first = _canary_period(interval, jitter, "node_a", 1_000)
    again = _canary_period(interval, jitter, "node_a", 1_000)
    other = _canary_period(interval, jitter, "node_b", 1_000)
    later = _canary_period(interval, jitter, "node_a", 1_000 + interval)
    assert first == again
    assert interval <= first <= int(interval * (1 + jitter))
    assert interval <= later <= int(interval * (1 + jitter))
    assert len({first, other, later}) == 3


class _NoPark:
    """A pull store whose node is never parked (the deferral path)."""

    async def current_park(self, node_id: str, *, raise_on_error: bool = False):
        return None


@pytest.mark.asyncio
async def test_a_probe_that_cannot_be_handed_off_is_retried_next_tick(
    ai_env, ai_worker_factory
):
    """A pull node that is not parked keeps its past due time, not the interval."""
    nodes = await _online(ai_env, ai_worker_factory, 1)
    node_id = nodes[0]
    await _probe(ai_env)
    ai_env.store.nodes[node_id].transport = "pull"
    ai_env.coordinator.pull = _NoPark()
    ai_env.coordinator.clock = lambda: 1_000

    await dispatch_canaries(ai_env.coordinator)
    assert await ai_env.store.list_canary_runs(limit=10) == []
    node = await ai_env.store.get_node(node_id)
    assert node is not None and node.canary_next_due is None

    # Already past due: the miss must leave it due, not push it an interval out.
    await ai_env.store.set_canary_due(node_id, 900)
    await dispatch_canaries(ai_env.coordinator)
    assert await ai_env.store.list_canary_runs(limit=10) == []
    node = await ai_env.store.get_node(node_id)
    assert node is not None and node.canary_next_due == 900


@pytest.mark.asyncio
async def test_a_finished_probe_sets_a_persisted_next_due(ai_env, ai_worker_factory):
    nodes = await _online(ai_env, ai_worker_factory, 1)
    node_id = nodes[0]
    await _probe(ai_env)
    ai_env.coordinator.clock = lambda: 1_000

    await _dispatch(ai_env)
    node = await ai_env.store.get_node(node_id)
    assert node is not None
    interval = ai_env.settings.canary_interval_seconds
    jitter = ai_env.settings.canary_jitter_fraction
    assert node.canary_next_due is not None
    assert (
        1_000 + interval <= node.canary_next_due <= 1_000 + int(interval * (1 + jitter))
    )

    # A restart keeps the schedule: the stored due time remains in force.
    kept = node.canary_next_due
    await _dispatch(ai_env)
    assert len(await ai_env.store.list_canary_runs(limit=10)) == 1
    node = await ai_env.store.get_node(node_id)
    assert node is not None and node.canary_next_due == kept
