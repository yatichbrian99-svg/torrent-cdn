"""C4/F3: the money path is the transport's only difference.

For an identical job — same model, estimate, measurement, receipt — a pull
placement must settle to the same ledger entries and the same 70/10/20 split as
a push placement. The lower-count-wins rule is unchanged: overclaiming is
billed at the gateway's count, underclaiming at the worker's lower count, in
both transports.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from app.ai.clock import now_unix
from app.ai.models import GatewayMeasurement, PlacementRequest, SignedEnvelope
from app.ai.pull import PARK_KEY, PullStore
from app.ai.receipts import sign_receipt
from app.ai.service import Coordinator
from tests.test_ai_pull import FakeRedis


def _pull_coordinator(env) -> Coordinator:
    settings = env.settings.model_copy(
        update={
            "pull_transport_enabled": True,
            "pull_park_pool_size": 2,
            "pull_start_timeout_seconds": 60.0,
        }
    )
    coordinator = env.coordinator
    coordinator.settings = settings
    coordinator.pull = PullStore(FakeRedis(), settings)
    return coordinator


async def _park(coordinator, node_id: str) -> None:
    await coordinator.pull._set_park(
        PARK_KEY.format(node_id=node_id),
        json.dumps({"park_id": "settle", "instance_id": "t", "parked_at": 1}),
    )


def _receipt(env, job, agent, *, input_tokens: int, output_tokens: int):
    payload = {
        "job_id": job.job_id,
        "node_id": job.node_id,
        "account_id": job.account_id,
        "model": job.model,
        "manifest_hash": job.manifest_hash,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "output_sha256": hashlib.sha256(b"delivered").hexdigest(),
        "started_at": job.created_at,
        "finished_at": job.created_at + 1,
    }
    document = sign_receipt(payload, agent.identity.identity_private_key)
    return SignedEnvelope(
        payload=document["payload"],
        key_id=document["key_id"],
        alg=document["alg"],
        sig=document["sig"],
    )


def _account(name: str) -> str:
    # The two runs use different nodes by construction; every other account and
    # amount must be identical.
    return "node:*" if name.startswith("node:") else name


async def _ledger_for(env, job_id: str):
    return sorted(
        (
            _account(entry.debit),
            _account(entry.credit),
            entry.amount_micro,
            entry.kind,
        )
        for entry in env.store.ledger.entries
        if entry.job_id == job_id
    )


async def _run(env, agent, other, *, pull: bool, claimed_output: int):
    coordinator = env.coordinator
    node = await env.store.get_node(agent.identity.node_id)
    other_node = await env.store.get_node(other.identity.node_id)
    node.transport = "pull" if pull else "push"
    # Health is server-derived from the heartbeat; suspension is the stored
    # state placement actually filters on, so use it to pick the node.
    other_node.suspended = True
    try:
        if pull:
            await _park(coordinator, node.node_id)
        placement = await coordinator.place(
            env.auth,
            PlacementRequest(
                model=env.model.model_id, max_tokens=4096, prompt_tokens_estimate=5
            ),
            via_gateway=True,
        )
        sealed = {"ciphertext": "sealed"}
        if pull:
            assert await coordinator.claim_pull_job(
                node.node_id, placement.job_id, sealed
            )
        else:
            assert await coordinator.mark_dispatched(placement.job_id)

        job = await env.store.get_job(placement.job_id)
        assert job is not None
        await coordinator.submit_gateway_measurement(
            job.job_id,
            GatewayMeasurement(
                job_id=job.job_id,
                prompt_tokens=40,
                completion_tokens=100,
                token_frames=100,
                output_sha256=hashlib.sha256(b"delivered").hexdigest(),
                measured_at=int(now_unix()),
            ),
        )
        settled = await coordinator.submit_receipt(
            _receipt(env, job, agent, input_tokens=40, output_tokens=claimed_output)
        )
        job = await env.store.get_job(job.job_id)
    finally:
        other_node.suspended = False
        node.transport = "push"
    return {
        "status": settled.status.value,
        "reason": settled.reason,
        "billable_input": settled.billable_input_tokens,
        "billable_output": settled.billable_output_tokens,
        "total_micro": job.total_micro,
        "compute_micro": job.compute_micro,
        "seeder_micro": job.seeder_micro,
        "platform_micro": job.platform_micro,
        "ledger": await _ledger_for(env, job.job_id),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "claimed_output"),
    [("equal", 100), ("overclaim", 3_000), ("underclaim", 50)],
)
async def test_push_and_pull_settle_identically(
    ai_env, ai_worker_factory, case, claimed_output
):
    env = ai_env
    _pull_coordinator(env)
    push_agent = await ai_worker_factory()
    pull_agent = await ai_worker_factory()

    push = await _run(
        env, push_agent, pull_agent, pull=False, claimed_output=claimed_output
    )
    pull = await _run(
        env, pull_agent, push_agent, pull=True, claimed_output=claimed_output
    )

    assert push == pull, case
    assert push["status"] == "settled"
    # The split still sums to the total and is 70/10/20 of it.
    assert (
        push["compute_micro"] + push["seeder_micro"] + push["platform_micro"]
        == push["total_micro"]
    )
    assert push["compute_micro"] == push["total_micro"] * 70 // 100
    assert push["seeder_micro"] == push["total_micro"] * 10 // 100
    assert push["platform_micro"] == push["total_micro"] * 20 // 100
    if case == "overclaim":
        assert push["billable_output"] == 100
        assert "node_overclaim" in (push["reason"] or "")
    elif case == "underclaim":
        assert push["billable_output"] == 50
    else:
        assert push["billable_output"] == 100
