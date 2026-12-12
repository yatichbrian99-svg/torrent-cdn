# ruff: noqa: F811 — fixtures are imported from test_ai_pull for reuse.
"""C6b/S-c: a pull verification run can start even though it has no job row.

S-c sampled 20 % of a below-capacity load for twenty minutes and produced zero
completed comparisons: every sample was recorded ``dispatch_failed`` with
``verification_transport_failed``. The parked worker was handed each run, then
the start-ack answered 404 ``unknown job`` and the supervisor restarted it —
468 times in one run.

A verification run deliberately has no ``ai_jobs`` row (no hold, never billed,
never settles), so the start-ack and the frame upload cannot look it up in
``ai_jobs``. The verification record plus the node it was handed to is the
authority; a made-up id still reads as an unknown job.
"""

from __future__ import annotations

import uuid

import pytest

from app.ai import crypto
from app.ai.errors import NotFoundError
from app.ai.pull_frames import PullFrameStream
from app.ai.service import PULL_START_DOMAIN
from app.ai.store import VerificationRecord
from tests.test_ai_pull import (  # noqa: F401
    FakeRedis,
    _put_park,
    pull_env,
)
from tests.test_ai_pull_ack import _proof


async def _sampled_run(env) -> tuple[VerificationRecord, str]:
    """Save a dispatched sample and hand it to the parked node over pull."""
    record = VerificationRecord(
        job_id=uuid.uuid4().hex,
        account_id=env.ai.auth.account_id,
        primary_node_id="node_primary",
        verification_job_id=uuid.uuid4().hex,
        verification_node_id=env.node_id,
        status="dispatched",
    )
    await env.ai.store.save_verification(record)
    await _put_park(env)
    # C9/L1: the handoff is only accepted against the slot its scheduling held.
    assert await env.pull.reserve_park(
        env.node_id, "p1", record.verification_job_id, 60
    )
    claimed = await env.ai.coordinator.claim_pull_job(
        env.node_id,
        record.verification_job_id,
        {"ciphertext": "sealed"},
        verification=True,
    )
    assert claimed
    claim = await env.pull.claim_record(record.verification_job_id)
    assert claim is not None and claim.get("claim_id")
    return record, str(claim["claim_id"])


@pytest.mark.asyncio
async def test_a_sampled_run_can_ack_its_start_without_a_job_row(pull_env):
    env = pull_env
    record, claim_id = await _sampled_run(env)
    assert await env.ai.store.get_job(record.verification_job_id) is None

    result = await env.ai.coordinator.ack_pull_started(
        env.ai.auth,
        record.verification_job_id,
        _proof(env.agent, record.verification_job_id, claim_id),
    )

    assert result["job_id"] == record.verification_job_id
    assert result["already_started"] is False
    assert await env.pull.started(record.verification_job_id)


@pytest.mark.asyncio
async def test_a_sampled_run_can_upload_frames_without_a_job_row(pull_env):
    env = pull_env
    record, claim_id = await _sampled_run(env)
    env.ai.coordinator.pull_frames = PullFrameStream(FakeRedis(), env.ai.settings)
    envelope = _proof(env.agent, record.verification_job_id, claim_id)
    await env.ai.coordinator.ack_pull_started(
        env.ai.auth, record.verification_job_id, envelope
    )
    sent_at = int(envelope.payload["sent_at"])
    signature = crypto.sign(
        PULL_START_DOMAIN,
        {
            "node_id": env.node_id,
            "job_id": record.verification_job_id,
            "claim_id": claim_id,
            "sent_at": sent_at,
        },
        env.agent.identity.identity_private_key,
    )

    job = await env.ai.coordinator.authorize_pull_upload(
        env.ai.auth,
        record.verification_job_id,
        node_id=env.node_id,
        claim_id=claim_id,
        sent_at=sent_at,
        signature=signature,
    )

    assert job is None


@pytest.mark.asyncio
async def test_an_unknown_id_is_still_an_unknown_job(pull_env):
    env = pull_env
    unknown = uuid.uuid4().hex
    with pytest.raises(NotFoundError):
        await env.ai.coordinator.ack_pull_started(
            env.ai.auth, unknown, _proof(env.agent, unknown, uuid.uuid4().hex)
        )
