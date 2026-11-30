"""C8/V2b-V2c: known-answer canaries and the strike ladder.

A canary is the only verification evidence that does not need a majority, so it
is also the only evidence two independent colluders cannot forge: the accepted
output was recorded from two trusted engines before the node existed. These
tests pin the whole path -- registry confirmation, pass/fail, re-probe with a
different canary, single-source refusal, the decaying strike ladder, and the
property that the envelope a node receives carries no canary marker.
"""

from __future__ import annotations

import json
import re

import pytest

from app.ai import crypto
from app.ai.gateway import ChatRequest, Gateway
from app.ai.models import PlacementRequest, SignedEnvelope
from app.ai.receipts import RECEIPT_DOMAIN

MODEL = "llama-3.1-8b-instruct"
JOB_ID = re.compile(r"^[0-9a-f]{32}$")

PROBE_ONE = [{"role": "user", "content": "Reply with exactly: blue"}]
PROBE_TWO = [{"role": "user", "content": "Reply with exactly: green"}]


def _receipt(agent, payload: dict) -> SignedEnvelope:
    signed = crypto.sign(RECEIPT_DOMAIN, payload, agent.identity.identity_private_key)
    return SignedEnvelope(
        payload=payload,
        key_id=agent.identity.identity_key_id,
        alg="Ed25519",
        sig=signed,
    )


async def _probes(ai_env) -> None:
    await ai_env.coordinator.register_canary_probe(
        model_id=MODEL, probe_id="canary-1", messages=PROBE_ONE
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


async def _status(ai_env, node_id: str) -> tuple[int, bool, int]:
    node = await ai_env.store.get_node(node_id)
    assert node is not None
    strikes = await ai_env.store.list_verification_penalties(node_id)
    return node.reputation, node.suspended, len(strikes)


class TestRegistry:
    @pytest.mark.asyncio
    async def test_a_probe_is_confirmed_by_two_distinct_sources(self, ai_env):
        await ai_env.coordinator.register_canary_probe(
            model_id=MODEL, probe_id="canary-1", messages=PROBE_ONE
        )
        first = await ai_env.coordinator.record_canary_observation(
            model_id=MODEL,
            probe_id="canary-1",
            output_sha256="a" * 64,
            source="engine-a",
        )
        again = await ai_env.coordinator.record_canary_observation(
            model_id=MODEL,
            probe_id="canary-1",
            output_sha256="a" * 64,
            source="engine-a",
        )
        second = await ai_env.coordinator.record_canary_observation(
            model_id=MODEL,
            probe_id="canary-1",
            output_sha256="a" * 64,
            source="engine-b",
        )
        assert first["confirmed"] is False
        assert again["sources"] == 1  # the same engine is still one source
        assert second["sources"] == 2
        assert second["confirmed"] is True


class TestCanaryPath:
    @pytest.mark.asyncio
    async def test_a_passing_canary_penalises_nobody(self, ai_env, ai_worker_factory):
        await _probes(ai_env)
        agent = await ai_worker_factory()
        ai_env.store.nodes[agent.identity.node_id].models = [MODEL]
        assignment = await ai_env.coordinator.schedule_canary(agent.identity.node_id)
        assert assignment is not None
        probe_id = assignment["probe_id"]
        accepted = f"{probe_id[-1]}" * 64
        result = await ai_env.coordinator.submit_canary_receipt(
            _receipt(agent, {"job_id": assignment["job_id"], "output_sha256": accepted})
        )
        assert result["status"] == "passed"
        assert await _status(ai_env, agent.identity.node_id) == (50, False, 0)

    @pytest.mark.asyncio
    async def test_single_source_failure_never_penalises(
        self, ai_env, ai_worker_factory
    ):
        await ai_env.coordinator.register_canary_probe(
            model_id=MODEL, probe_id="canary-1", messages=PROBE_ONE
        )
        await ai_env.coordinator.record_canary_observation(
            model_id=MODEL,
            probe_id="canary-1",
            output_sha256="a" * 64,
            source="engine-a",  # one engine only: not confirmed
        )
        agent = await ai_worker_factory()
        ai_env.store.nodes[agent.identity.node_id].models = [MODEL]
        assignment = await ai_env.coordinator.schedule_canary(agent.identity.node_id)
        assert assignment is not None
        for _ in range(3):
            run = await ai_env.store.get_canary_run(assignment["job_id"])
            assert run is not None
            result = await ai_env.coordinator.submit_canary_receipt(
                _receipt(
                    agent,
                    {"job_id": run.job_id, "output_sha256": "b" * 64},
                )
            )
            assert result["status"] == "single_source"
            break
        assert await _status(ai_env, agent.identity.node_id) == (50, False, 0)
        events = [entry["event"] for entry in ai_env.store.audit_log]
        assert "canary.single_source_unconfirmed" in events

    @pytest.mark.asyncio
    async def test_reprobe_uses_a_different_canary_then_confirms(
        self, ai_env, ai_worker_factory
    ):
        await _probes(ai_env)
        agent = await ai_worker_factory()
        ai_env.store.nodes[agent.identity.node_id].models = [MODEL]
        assignment = await ai_env.coordinator.schedule_canary(agent.identity.node_id)
        assert assignment is not None
        first_probe = assignment["probe_id"]
        result = await ai_env.coordinator.submit_canary_receipt(
            _receipt(
                agent,
                {"job_id": assignment["job_id"], "output_sha256": "f" * 64},
            )
        )
        assert result["status"] == "reprobe"
        reprobe = result["assignment"]
        assert reprobe["job_id"] != assignment["job_id"]
        assert reprobe["probe_id"] != first_probe
        assert reprobe["node_id"] == agent.identity.node_id

        # The re-probe is a *different* canary, so a node that only memorised
        # one prompt's answer still fails.
        result = await ai_env.coordinator.submit_canary_receipt(
            _receipt(
                agent,
                {"job_id": reprobe["job_id"], "output_sha256": "e" * 64},
            )
        )
        assert result["status"] == "confirmed"
        assert await _status(ai_env, agent.identity.node_id) == (30, False, 1)
        events = [entry["event"] for entry in ai_env.store.audit_log]
        assert "canary.failed" in events
        assert "canary.confirmed_failure" in events
        assert "node.verification_failed" in events

    @pytest.mark.asyncio
    async def test_a_single_confirmed_failure_never_suspends(
        self, ai_env, ai_worker_factory
    ):
        await _probes(ai_env)
        agent = await ai_worker_factory()
        ai_env.store.nodes[agent.identity.node_id].models = [MODEL]
        await self._fail_twice(ai_env, agent)
        reputation, suspended, strikes = await _status(ai_env, agent.identity.node_id)
        assert (reputation, suspended, strikes) == (30, False, 1)

    @pytest.mark.asyncio
    async def test_repeated_confirmed_failures_reach_the_suspension_threshold(
        self, ai_env, ai_worker_factory
    ):
        await _probes(ai_env)
        agent = await ai_worker_factory()
        ai_env.store.nodes[agent.identity.node_id].models = [MODEL]
        for _ in range(3):
            await self._fail_twice(ai_env, agent)
        reputation, suspended, strikes = await _status(ai_env, agent.identity.node_id)
        assert strikes == 3
        assert reputation == 10  # 50 - 20, - 20, - 20
        assert suspended is True  # threshold 3.0 reached
        events = [entry["event"] for entry in ai_env.store.audit_log]
        assert "node.verification_suspended" in events

    @pytest.mark.asyncio
    async def test_the_daily_reputation_cap_bounds_a_burst(
        self, ai_env, ai_worker_factory
    ):
        await _probes(ai_env)
        ai_env.settings.verification_reputation_daily_cap = 20
        agent = await ai_worker_factory()
        ai_env.store.nodes[agent.identity.node_id].models = [MODEL]
        for _ in range(3):
            await self._fail_twice(ai_env, agent)
        reputation, _suspended, strikes = await _status(ai_env, agent.identity.node_id)
        assert strikes == 3
        # Only one 20-point loss lands today; the others record a strike with
        # zero delta until the cap resets.
        assert reputation == 30

    @staticmethod
    async def _fail_twice(ai_env, agent) -> None:
        assignment = await ai_env.coordinator.schedule_canary(agent.identity.node_id)
        assert assignment is not None
        result = await ai_env.coordinator.submit_canary_receipt(
            _receipt(
                agent,
                {"job_id": assignment["job_id"], "output_sha256": "f" * 64},
            )
        )
        assert result["status"] == "reprobe"
        reprobe = result["assignment"]
        result = await ai_env.coordinator.submit_canary_receipt(
            _receipt(
                agent,
                {"job_id": reprobe["job_id"], "output_sha256": "e" * 64},
            )
        )
        assert result["status"] == "confirmed"


class TestIndistinguishability:
    @pytest.mark.asyncio
    async def test_a_canary_envelope_carries_no_canary_marker(
        self, ai_env, ai_worker_factory
    ):
        await _probes(ai_env)
        agent = await ai_worker_factory()
        node_id = agent.identity.node_id
        ai_env.store.nodes[node_id].models = [MODEL]
        ai_env.store.nodes[node_id].endpoint = "http://worker-a"
        assignment = await ai_env.coordinator.schedule_canary(node_id)
        assert assignment is not None
        gateway = Gateway(ai_env.coordinator)
        payload, _w2c = gateway._verification_payload(
            assignment, assignment["plaintext"]
        )

        # Same shape as a customer job's payload, and the same ticket fields.
        request = ChatRequest(
            model=MODEL,
            messages=[{"role": "user", "content": "hello"}],
            max_tokens=16,
            temperature=0.0,
            top_p=1.0,
            stop=[],
            stream=False,
            include_usage=False,
        )
        placement = await ai_env.coordinator.place(
            ai_env.auth,
            PlacementRequest(
                model=request.model,
                max_tokens=request.max_tokens,
                prompt_tokens_estimate=3,
            ),
            sampling_deterministic=False,
        )
        customer_payload, _ = gateway._verification_payload(
            {
                "verification_job_id": placement.job_id,
                "node_id": placement.ticket["payload"]["node_id"],
                "ticket": placement.ticket,
            },
            b"{}",
        )
        assert set(payload) == set(customer_payload)
        assert set(payload["ticket"]) == set(customer_payload["ticket"])
        assert set(payload["ticket"]["payload"]) == set(
            customer_payload["ticket"]["payload"]
        )
        assert JOB_ID.match(payload["job_id"])
        blob = json.dumps(payload, default=str).lower()
        for marker in ("canary", "probe", "known-answer", "known_answer"):
            assert marker not in blob
