# ruff: noqa: F811 — fixtures are imported from test_ai_pull for reuse.
"""C9/L1: a verification sample has its own lane on the pull transport.

The C8 soak measured 489 scheduled samples against 134 completions: 309 were
recorded ``dispatch_failed`` with ``verification_transport_failed`` and 109
``no_alternate_node``. The sample was scheduled against a parked worker but
nothing held that worker's slot until the gateway could hand it over, so by the
time the primary had finished the chosen verifier had taken a customer job or
re-parked, and the handoff was refused.

These tests pin the lane down:

* the chosen pull verifier's single park slot is held for the sample, both when
  it is scheduled and again at the moment it is dispatched;
* a sample that cannot hold a slot is ``lost_sample`` with a reason -- never a
  transport failure and never a penalty;
* a handoff is only accepted against that hold, and the hold is given back on
  dispatch and on failure.
"""

from __future__ import annotations

import json
import uuid

import pytest

from app.ai.pull import PARK_KEY
from app.ai.store import VerificationRecord
from tests.test_ai_pull import (  # noqa: F401
    _put_park,
    pull_env,
)


async def _scheduled(env, *, status: str = "scheduled") -> VerificationRecord:
    record = VerificationRecord(
        job_id=uuid.uuid4().hex,
        account_id=env.ai.auth.account_id,
        primary_node_id="node_primary",
        verification_job_id=uuid.uuid4().hex,
        verification_node_id=env.node_id,
        status=status,
        ticket={"payload": {"job_id": "placeholder"}},
    )
    await env.ai.store.save_verification(record)
    return record


async def _reserved_by(env, job_id: str, *, park_id: str = "p1") -> None:
    await env.pull._set_park(
        PARK_KEY.format(node_id=env.node_id),
        json.dumps({"park_id": park_id, "instance_id": "test", "parked_at": 1}),
    )
    assert await env.pull.reserve_park(env.node_id, park_id, job_id, 60)


@pytest.mark.asyncio
async def test_dispatch_holds_the_parked_verifier_until_the_handoff(pull_env):
    env = pull_env
    await _put_park(env)
    record = await _scheduled(env)

    assignment = await env.ai.coordinator.verification_assignment(record.job_id)

    assert assignment is not None
    assert assignment["transport"] == "pull"
    assert await env.pull.park_reservation(env.node_id) == (
        record.verification_job_id,
        "p1",
    )
    claimed = await env.ai.coordinator.claim_pull_job(
        env.node_id,
        record.verification_job_id,
        {"ciphertext": "sealed"},
        verification=True,
    )
    assert claimed is True
    # The worker has the handoff; the slot is no longer held for this sample.
    assert await env.pull.park_reservation(env.node_id) is None


@pytest.mark.asyncio
async def test_a_sample_with_no_park_is_lost_not_failed_on_transport(pull_env):
    env = pull_env
    record = await _scheduled(env)

    assert await env.ai.coordinator.verification_assignment(record.job_id) is None

    current = await env.ai.store.get_verification(record.job_id)
    assert current is not None
    assert current.status == "lost_sample"
    assert current.reason == "verification_no_park"


@pytest.mark.asyncio
async def test_a_slot_already_taken_loses_the_sample_not_the_node(pull_env):
    env = pull_env
    await _reserved_by(env, uuid.uuid4().hex)
    record = await _scheduled(env)

    assert await env.ai.coordinator.verification_assignment(record.job_id) is None

    current = await env.ai.store.get_verification(record.job_id)
    assert current is not None
    assert current.status == "lost_sample"
    assert current.reason == "verification_slot_busy"


@pytest.mark.asyncio
async def test_a_handoff_is_refused_without_the_sample_hold(pull_env):
    env = pull_env
    await _put_park(env)
    record = await _scheduled(env, status="dispatched")

    claimed = await env.ai.coordinator.claim_pull_job(
        env.node_id,
        record.verification_job_id,
        {"ciphertext": "sealed"},
        verification=True,
    )

    assert claimed is False


@pytest.mark.asyncio
async def test_a_failed_sample_gives_its_slot_back(pull_env):
    env = pull_env
    await _put_park(env)
    record = await _scheduled(env)
    assert await env.ai.coordinator.verification_assignment(record.job_id) is not None
    assert await env.pull.park_reservation(env.node_id) is not None

    await env.ai.coordinator.fail_verification(
        record.job_id, "verification_transport_failed"
    )

    assert await env.pull.park_reservation(env.node_id) is None
