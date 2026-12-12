# ruff: noqa: F811 — fixtures are imported from test_ai_pull for reuse.
"""C4/G3: starting and failing a pull job needs the claiming node's proof.

The park response carries a random ``claim_id``. Both the start-ack and the
early-failure call sign ``{node_id, job_id, claim_id, sent_at}`` with the node's
identity key, and the coordinator checks the signature against the registered
key *and* the claim record it wrote. A bare API key, a different node, a stale
claim or a terminal job is refused.
"""

from __future__ import annotations

import secrets

import pytest

from app.ai import crypto
from app.ai.clock import now_unix
from app.ai.errors import (
    AuthorizationError,
    ConflictError,
    ReceiptError,
    ValidationError,
)
from app.ai.models import PullStartPayload, SignedEnvelope
from app.ai.service import PULL_START_DOMAIN
from tests.test_ai_pull import (  # noqa: F401
    _place,
    _put_park,
    _wait,
    pull_env,
)


def _proof(
    agent,
    job_id: str,
    claim_id: str,
    *,
    node_id: str | None = None,
    sent_at: int | None = None,
    signer=None,
) -> SignedEnvelope:
    payload = PullStartPayload(
        node_id=node_id or agent.identity.node_id,
        job_id=job_id,
        claim_id=claim_id,
        sent_at=int(now_unix()) if sent_at is None else sent_at,
    ).model_dump(mode="json")
    signer = signer or agent
    return SignedEnvelope(
        payload=payload,
        key_id=signer.identity.identity_key_id,
        sig=crypto.sign(
            PULL_START_DOMAIN, payload, signer.identity.identity_private_key
        ),
    )


async def _claimed_job(env) -> tuple[str, str]:
    await _put_park(env)
    placement = await _place(env)
    assert await env.ai.coordinator.claim_pull_job(
        env.node_id, placement.job_id, {"ciphertext": "sealed"}
    )
    record = await env.pull.claim_record(placement.job_id)
    assert record is not None and record.get("claim_id")
    return placement.job_id, record["claim_id"]


@pytest.mark.asyncio
async def test_the_claiming_node_can_ack_and_the_marker_is_set(pull_env):
    env = pull_env
    job_id, claim_id = await _claimed_job(env)

    result = await env.ai.coordinator.ack_pull_started(
        env.ai.auth, job_id, _proof(env.agent, job_id, claim_id)
    )

    assert result["job_id"] == job_id
    assert result["already_started"] is False
    assert await env.pull.started(job_id)


@pytest.mark.asyncio
async def test_another_node_cannot_ack(pull_env, ai_worker_factory):
    env = pull_env
    job_id, claim_id = await _claimed_job(env)
    other = await ai_worker_factory()

    with pytest.raises(AuthorizationError):
        await env.ai.coordinator.ack_pull_started(
            env.ai.auth,
            job_id,
            _proof(other, job_id, claim_id, node_id=env.node_id, signer=other),
        )
    assert not await env.pull.started(job_id)


@pytest.mark.asyncio
async def test_a_bare_api_key_cannot_ack(pull_env):
    env = pull_env
    job_id, claim_id = await _claimed_job(env)
    envelope = _proof(env.agent, job_id, claim_id)
    forged = SignedEnvelope(
        payload=envelope.payload,
        key_id=envelope.key_id,
        alg=envelope.alg,
        sig=secrets.token_urlsafe(64),
    )

    with pytest.raises(AuthorizationError):
        await env.ai.coordinator.ack_pull_started(env.ai.auth, job_id, forged)
    assert not await env.pull.started(job_id)


@pytest.mark.asyncio
async def test_a_proof_for_a_different_job_is_refused(pull_env):
    env = pull_env
    job_id, claim_id = await _claimed_job(env)

    with pytest.raises(ValidationError):
        await env.ai.coordinator.ack_pull_started(
            env.ai.auth, job_id, _proof(env.agent, "another_job", claim_id)
        )


@pytest.mark.asyncio
async def test_a_stale_claim_id_is_refused(pull_env):
    env = pull_env
    job_id, _claim_id = await _claimed_job(env)

    with pytest.raises(AuthorizationError):
        await env.ai.coordinator.ack_pull_started(
            env.ai.auth, job_id, _proof(env.agent, job_id, secrets.token_hex(16))
        )


@pytest.mark.asyncio
async def test_a_replayed_ack_is_idempotent(pull_env):
    env = pull_env
    job_id, claim_id = await _claimed_job(env)
    envelope = _proof(env.agent, job_id, claim_id)

    first = await env.ai.coordinator.ack_pull_started(env.ai.auth, job_id, envelope)
    second = await env.ai.coordinator.ack_pull_started(env.ai.auth, job_id, envelope)

    assert first["already_started"] is False
    assert second["already_started"] is True
    assert await env.pull.started(job_id)


@pytest.mark.asyncio
async def test_an_ack_after_early_failure_is_refused(pull_env):
    env = pull_env
    job_id, claim_id = await _claimed_job(env)
    assert await env.ai.coordinator.fail_pull_job(job_id, "test_early_fail")

    with pytest.raises(ReceiptError):
        await env.ai.coordinator.ack_pull_started(
            env.ai.auth, job_id, _proof(env.agent, job_id, claim_id)
        )


@pytest.mark.asyncio
async def test_the_claimed_node_can_fail_but_another_node_cannot(
    pull_env, ai_worker_factory
):
    env = pull_env
    job_id, claim_id = await _claimed_job(env)
    other = await ai_worker_factory()

    with pytest.raises(AuthorizationError):
        await env.ai.coordinator.fail_pull_from_node(
            env.ai.auth,
            job_id,
            _proof(other, job_id, claim_id, node_id=env.node_id, signer=other),
        )

    result = await env.ai.coordinator.fail_pull_from_node(
        env.ai.auth, job_id, _proof(env.agent, job_id, claim_id)
    )
    assert result["failed"] is True
    job = await env.ai.store.get_job(job_id)
    assert job is not None and job.status == "failed"

    # A second fail finds nothing left to fail.
    with pytest.raises(ReceiptError):
        await env.ai.coordinator.fail_pull_from_node(
            env.ai.auth, job_id, _proof(env.agent, job_id, claim_id)
        )


@pytest.mark.asyncio
async def test_a_proof_with_no_claim_record_is_refused(pull_env):
    env = pull_env
    job_id, claim_id = await _claimed_job(env)
    await env.pull.forget(job_id)

    with pytest.raises(ConflictError):
        await env.ai.coordinator.ack_pull_started(
            env.ai.auth, job_id, _proof(env.agent, job_id, claim_id)
        )
