# ruff: noqa: F811 — fixtures are imported from test_ai_pull for reuse.
"""C4/G4: repeated start-window failures back a pull node off, then suspend it.

Below the threshold the suppression is a Redis key, so every replica stops
offering the node immediately and the pause expires on its own. At the threshold
the node is suspended through the existing ``penalize_node(suspend=True)``
machinery, the same persisted flag placement and the admin health counts use.
"""

from __future__ import annotations

import pytest

from app.ai.status import admin_worker_health
from tests.test_ai_pull import (  # noqa: F401
    _place,
    _put_park,
    pull_env,
)


async def _claim(env, *, delivered: bool = True) -> str:
    await _put_park(env)
    placement = await _place(env)
    assert await env.ai.coordinator.claim_pull_job(
        env.node_id, placement.job_id, {"ciphertext": "sealed"}
    )
    if delivered:
        # A real worker's blocking pop writes this marker before it can start
        # the job. Without it a start timeout is not provably the worker's.
        claim = await env.pull.claim_record(placement.job_id)
        assert claim is not None
        await env.pull.mark_delivered(placement.job_id, env.node_id, claim["claim_id"])
    return placement.job_id


@pytest.mark.asyncio
async def test_a_start_window_failure_backs_the_node_off(pull_env):
    env = pull_env
    job_id = await _claim(env)

    assert await env.ai.coordinator.fail_pull_job(job_id, "pull_start_timeout")

    assert await env.pull.strike_count(env.node_id) == 1
    assert await env.pull.in_backoff(env.node_id) is True
    # The park key is still there; readiness is what the scheduler reads.
    assert await env.pull.is_parked(env.node_id) is True
    assert await env.pull.is_ready(env.node_id) is False


@pytest.mark.asyncio
async def test_backoff_doubles_up_to_the_cap(pull_env):
    env = pull_env
    settings = env.ai.settings
    delays = []
    for _ in range(4):
        await env.ai.coordinator._record_pull_strike(env.node_id)
        delays.append(env.pull.redis.expiry[f"ai:pull:backoff:{env.node_id}"])

    assert delays == [
        settings.pull_strike_backoff_base_seconds,
        settings.pull_strike_backoff_base_seconds * 2,
        settings.pull_strike_backoff_base_seconds * 4,
        settings.pull_strike_backoff_base_seconds * 8,
    ]


@pytest.mark.asyncio
async def test_the_cap_bounds_the_backoff(pull_env):
    env = pull_env
    env.ai.coordinator.settings = env.ai.settings.model_copy(
        update={
            "pull_strike_backoff_base_seconds": 100.0,
            "pull_strike_backoff_max_seconds": 150.0,
        }
    )
    for _ in range(3):
        await env.ai.coordinator._record_pull_strike(env.node_id)

    assert env.pull.redis.expiry[f"ai:pull:backoff:{env.node_id}"] == 150


@pytest.mark.asyncio
async def test_the_threshold_suspends_through_the_existing_flag(pull_env):
    env = pull_env
    threshold = env.ai.settings.pull_strike_suspend_threshold
    for _ in range(threshold):
        await env.ai.coordinator._record_pull_strike(env.node_id)

    node = await env.ai.store.get_node(env.node_id)
    assert node is not None and node.suspended is True
    report = await admin_worker_health(env.ai.coordinator)
    assert report["transports"]["pull"]["healthy"] == 0


@pytest.mark.asyncio
async def test_an_undelivered_handoff_never_strikes(pull_env):
    """C8/W2: no delivery proof means no worker fault, so no strike."""
    env = pull_env
    job_id = await _claim(env, delivered=False)

    assert await env.ai.coordinator.fail_pull_job(job_id, "pull_start_timeout")

    assert await env.pull.strike_count(env.node_id) == 0
    assert await env.pull.in_backoff(env.node_id) is False
    events = [entry["event"] for entry in env.ai.store.audit_log]
    assert "pull.start_timeout_no_strike" in events
    assert "pull.start_timeout_strike" not in events
    node = await env.ai.store.get_node(env.node_id)
    assert node is not None and node.suspended is False


@pytest.mark.asyncio
async def test_x4_a_storm_of_undelivered_timeouts_cannot_suspend(pull_env):
    """X4: burn an honest node's start windows without ever delivering a job.

    Ten misses, twice the suspension threshold, and nothing happens: without a
    delivery marker none of them is a worker fault, so the node keeps its
    reputation, its readiness and its slot (C8/W2, X4).
    """
    env = pull_env
    for _ in range(10):
        job_id = await _claim(env, delivered=False)
        assert await env.ai.coordinator.fail_pull_job(job_id, "pull_start_timeout")

    assert await env.pull.strike_count(env.node_id) == 0
    assert await env.pull.in_backoff(env.node_id) is False
    node = await env.ai.store.get_node(env.node_id)
    assert node is not None and node.suspended is False


@pytest.mark.asyncio
async def test_a_delivered_handoff_that_never_started_strikes(pull_env):
    env = pull_env
    job_id = await _claim(env)

    assert await env.ai.coordinator.fail_pull_job(job_id, "pull_start_timeout")

    assert await env.pull.strike_count(env.node_id) == 1
    events = [entry["event"] for entry in env.ai.store.audit_log]
    assert "pull.start_timeout_strike" in events


@pytest.mark.asyncio
async def test_only_start_window_failures_strike(pull_env):
    env = pull_env
    job_id = await _claim(env)

    assert await env.ai.coordinator.fail_pull_job(job_id, "pull_worker_failed")

    assert await env.pull.strike_count(env.node_id) == 0
    assert await env.pull.in_backoff(env.node_id) is False


@pytest.mark.asyncio
async def test_the_admin_report_shows_strikes_and_backoff(pull_env):
    env = pull_env
    await env.ai.coordinator._record_pull_strike(env.node_id)
    await env.ai.coordinator._record_pull_strike(env.node_id)

    report = await admin_worker_health(env.ai.coordinator)
    runtime = report["pull_runtime"]
    assert runtime["strikes"] == {env.node_id: 2}
    assert runtime["backoff_seconds"][env.node_id] == 10
    assert runtime["dispatch"]["strikes_recorded"] == 2
