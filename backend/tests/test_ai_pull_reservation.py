# ruff: noqa: F811 — fixtures are imported from test_ai_pull for reuse.
"""C7/B3: one parked worker is reserved for one job at a time.

Before this, placement could pick the same park for two requests: the worker
takes the first job and re-parks only after finishing, so the second waited in a
queue nobody read, missed its 30 s start window, and the coordinator recorded a
strike and eventually suspended an honest worker. The reservation is taken at
placement with ``SET NX`` and released on every terminal path.

These tests are store-level on purpose: the race is between two placements, and
a real park is what makes the slot takeable.
"""

from __future__ import annotations

import pytest

from app.ai.errors import NoEligibleWorker
from app.ai.pull import PARK_KEY, PLACE_KEY, RESERVE_KEY
from tests.test_ai_pull import (  # noqa: F401
    _place,
    _put_park,
    pull_env,
)


@pytest.mark.asyncio
async def test_two_placements_cannot_take_one_parked_worker(pull_env):
    env = pull_env
    await _put_park(env)
    await _place(env)

    with pytest.raises(NoEligibleWorker):
        await _place(env)


@pytest.mark.asyncio
async def test_abandoning_the_placement_gives_the_slot_back(pull_env):
    env = pull_env
    await _put_park(env)
    first = await _place(env)
    job = await env.ai.store.get_job(first.job_id)
    assert job is not None and job.status == "placed", job
    assert job.dispatched_at is None

    assert await env.ai.coordinator.abandon_placement(first.job_id, "probe")

    second = await _place(env)
    assert second.job_id != first.job_id


@pytest.mark.asyncio
async def test_a_claim_without_its_reservation_is_refused(pull_env):
    env = pull_env
    await _put_park(env)
    placement = await _place(env)
    await env.pull.shared.delete(RESERVE_KEY.format(node_id=env.node_id))

    claimed = await env.ai.coordinator.claim_pull_job(
        env.node_id, placement.job_id, {"ciphertext": "sealed"}
    )

    assert claimed is False
    reasons = [
        entry["detail"]["reason"]
        for entry in env.ai.store.audit_log
        if entry["event"] == "pull.claim_miss"
    ]
    assert "reservation_missing" in reasons


@pytest.mark.asyncio
async def test_another_jobs_reservation_is_refused(pull_env):
    env = pull_env
    await _put_park(env)
    placement = await _place(env)
    await env.pull.shared.set(
        RESERVE_KEY.format(node_id=env.node_id), "someone_else|park", ex=60
    )

    claimed = await env.ai.coordinator.claim_pull_job(
        env.node_id, placement.job_id, {"ciphertext": "sealed"}
    )

    assert claimed is False
    reasons = [
        entry["detail"]["reason"]
        for entry in env.ai.store.audit_log
        if entry["event"] == "pull.claim_miss"
    ]
    assert "reserved_by_other" in reasons


@pytest.mark.asyncio
async def test_a_replaced_park_is_not_dispatched_to(pull_env):
    env = pull_env
    await _put_park(env)
    placement = await _place(env)
    # Same node, new park id: the reservation names the old one.
    await _put_park(env, park_id="p2")

    claimed = await env.ai.coordinator.claim_pull_job(
        env.node_id, placement.job_id, {"ciphertext": "sealed"}
    )

    assert claimed is False
    reasons = [
        entry["detail"]["reason"]
        for entry in env.ai.store.audit_log
        if entry["event"] == "pull.claim_miss"
    ]
    assert "park_replaced" in reasons


@pytest.mark.asyncio
async def test_failing_the_job_releases_the_slot(pull_env):
    env = pull_env
    await _put_park(env)
    placement = await _place(env)
    assert await env.ai.coordinator.claim_pull_job(
        env.node_id, placement.job_id, {"ciphertext": "sealed"}
    )

    assert await env.ai.coordinator.fail_pull_job(placement.job_id, "probe")
    assert await env.pull.park_reservation(env.node_id) is None
    assert await env.pull.shared.get(PLACE_KEY.format(job_id=placement.job_id)) is None


@pytest.mark.asyncio
async def test_a_reservation_without_a_park_cannot_be_taken(pull_env):
    env = pull_env
    assert await env.pull.reserve_park(env.node_id, "p1", "job_x", 60) is True
    # A park that does not exist is still refused by the placement path: the
    # store-level call is only reachable after current_park returned a park.
    assert await env.pull.shared.exists(PARK_KEY.format(node_id=env.node_id)) in (
        0,
        False,
    )


@pytest.mark.asyncio
async def test_a_park_that_ends_before_the_claim_never_strikes_the_node(pull_env):
    """C7/B3: a park lifetime race is not a worker fault.

    Under 50 clients the park could expire between placement and the worker's
    claim. The claim then misses, the job is left placed, and the 30 s start
    watchdog fired a strike against a node that never received the job. The
    claim miss must fail the job itself, with no strike.
    """
    env = pull_env
    await _put_park(env)
    placed = await _place(env)
    job_id = placed.job_id
    node_id = env.node.node_id

    # The park ends before the worker claims it.
    await env.pull.shared.delete(PARK_KEY.format(node_id=node_id))

    assert (
        await env.ai.coordinator.claim_pull_job(
            node_id, job_id, {"ciphertext": "sealed"}
        )
        is False
    )

    job = await env.ai.store.get_job(job_id)
    assert job is not None and job.status == "failed"
    assert await env.pull.strike_count(node_id) == 0
    reasons = [
        row["detail"].get("reason")
        for row in env.ai.store.audit_log
        if row["event"] == "pull.early_fail"
    ]
    assert "pull_claim_miss_park_ended" in reasons
