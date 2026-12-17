"""C9/L2: a majority convicts, a canary confirms.

Three agreeing owners are evidence that a fourth output is wrong -- but they can
also be three accounts of one operator. A majority therefore no longer strikes
on its own: it queues a known-answer canary for the disagreeing node, and the
strike lands only when that canary (accepted by two independent trusted engines)
confirms the node cannot reproduce a known answer. A model with no confirmed
probe keeps the lower-confidence majority strike, because there is no ground
truth to appeal to.
"""

from __future__ import annotations

import uuid

import pytest

from app.ai import crypto
from app.ai.models import SignedEnvelope
from app.ai.receipts import RECEIPT_DOMAIN
from tests.test_ai_redundant_execution import _own

MODEL = "llama-3.1-8b-instruct"
PROBE = [{"role": "user", "content": "Reply with exactly: blue"}]
PROBE_TWO = [{"role": "user", "content": "Reply with exactly: green"}]
HONEST = "a" * 64
FORGED = "b" * 64


async def _probes(ai_env) -> None:
    await ai_env.coordinator.register_canary_probe(
        model_id=MODEL, probe_id="canary-1", messages=PROBE
    )
    await ai_env.coordinator.register_canary_probe(
        model_id=MODEL, probe_id="canary-2", messages=PROBE_TWO
    )
    for probe_id in ("canary-1", "canary-2"):
        for source in ("engine-a", "engine-b"):
            await ai_env.coordinator.record_canary_observation(
                model_id=MODEL,
                probe_id=probe_id,
                output_sha256=f"{probe_id[-1]}" * 64,
                source=source,
            )


async def _operators(ai_env, ai_worker_factory, count: int = 4) -> dict[str, object]:
    agents: dict[str, object] = {}
    for index in range(count):
        agent = await ai_worker_factory()
        node = ai_env.store.nodes[agent.identity.node_id]
        node.endpoint = f"http://worker-{index}"
        node.models = [MODEL]
        _own(ai_env, node.node_id, f"owner-{index}")
        agents[node.node_id] = agent
    return agents


def _receipt(agent, payload: dict) -> SignedEnvelope:
    return SignedEnvelope(
        payload=payload,
        key_id=agent.identity.identity_key_id,
        sig=crypto.sign(RECEIPT_DOMAIN, payload, agent.identity.identity_private_key),
    )


async def _state(ai_env, node_id: str) -> tuple[int, bool, int]:
    node = await ai_env.store.get_node(node_id)
    assert node is not None
    strikes = await ai_env.store.list_verification_penalties(node_id)
    return node.reputation, node.suspended, len(strikes)


def _split(nodes: list[str]) -> tuple[dict[str, str], str]:
    honest = nodes[:-1]
    odd_one = nodes[-1]
    outputs = {node_id: HONEST for node_id in honest}
    outputs[odd_one] = FORGED
    return outputs, odd_one


@pytest.mark.asyncio
async def test_a_majority_queues_a_canary_and_withholds_the_strike(
    ai_env, ai_worker_factory
):
    await _probes(ai_env)
    agents = await _operators(ai_env, ai_worker_factory)
    outputs, odd_one = _split(list(agents))

    job_id = uuid.uuid4().hex
    outcome = await ai_env.coordinator.record_verification(
        job_id, outputs, model_id=MODEL
    )

    assert outcome.status == "majority"
    assert await _state(ai_env, odd_one) == (50, False, 0)
    queued = await _conviction_run(ai_env, odd_one, job_id)
    assert queued is not None and queued.model_id == MODEL
    audit = [
        row
        for row in ai_env.store.audit_log
        if row["event"] == "canary.conviction_queued"
    ]
    assert odd_one in [row["subject"] for row in audit]


async def _conviction_run(ai_env, node_id: str, job_id: str):
    """The probe queued by a verdict, ignoring the registration-time probes."""
    runs = await ai_env.store.list_canary_runs(status="scheduled", node_id=node_id)
    for run in runs:
        if run.parent_job_id == job_id:
            return run
    return None


@pytest.mark.asyncio
async def test_a_majority_without_a_probe_keeps_the_lower_confidence_strike(
    ai_env, ai_worker_factory
):
    agents = await _operators(ai_env, ai_worker_factory)
    outputs, odd_one = _split(list(agents))
    job_id = uuid.uuid4().hex

    outcome = await ai_env.coordinator.record_verification(
        job_id, outputs, model_id=MODEL
    )

    assert outcome.status == "majority"
    reputation, suspended, strikes = await _state(ai_env, odd_one)
    assert reputation < 50 and strikes == 1 and suspended is False
    assert await _conviction_run(ai_env, odd_one, job_id) is None


@pytest.mark.asyncio
async def test_a_canary_pass_after_conviction_punishes_nobody(
    ai_env, ai_worker_factory
):
    await _probes(ai_env)
    agents = await _operators(ai_env, ai_worker_factory)
    outputs, odd_one = _split(list(agents))
    job_id = uuid.uuid4().hex
    await ai_env.coordinator.record_verification(job_id, outputs, model_id=MODEL)
    run = await _conviction_run(ai_env, odd_one, job_id)
    assert run is not None
    assert await ai_env.coordinator.take_canary_assignment(run.job_id) is not None

    result = await ai_env.coordinator.submit_canary_receipt(
        _receipt(
            agents[odd_one],
            {"job_id": run.job_id, "output_sha256": run.probe_id[-1] * 64},
        )
    )

    assert result["status"] == "passed"
    assert await _state(ai_env, odd_one) == (50, False, 0)
