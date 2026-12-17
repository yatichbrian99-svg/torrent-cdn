"""C8/X: attacks that try to turn evidence against an honest node.

Every attack here targets the new evidence paths (canaries, strikes) rather than
the majority path, which C7 already covered. The property under test is the
same in all four: a refused attack changes nothing -- no pass, no strike, no
reputation, no suspension.
"""

from __future__ import annotations

import pytest

from app.ai import crypto
from app.ai.errors import AIError
from app.ai.models import SignedEnvelope
from app.ai.receipts import RECEIPT_DOMAIN

MODEL = "llama-3.1-8b-instruct"
PROBE = [{"role": "user", "content": "Reply with exactly: blue"}]


def _receipt(agent, payload: dict) -> SignedEnvelope:
    signed = crypto.sign(RECEIPT_DOMAIN, payload, agent.identity.identity_private_key)
    return SignedEnvelope(
        payload=payload,
        key_id=agent.identity.identity_key_id,
        alg="Ed25519",
        sig=signed,
    )


async def _probe(ai_env) -> None:
    await ai_env.coordinator.register_canary_probe(
        model_id=MODEL, probe_id="canary-1", messages=PROBE
    )
    for source in ("engine-a", "engine-b"):
        await ai_env.coordinator.record_canary_observation(
            model_id=MODEL,
            probe_id="canary-1",
            output_sha256="1" * 64,
            source=source,
        )


async def _assigned(ai_env, ai_worker_factory):
    await _probe(ai_env)
    agent = await ai_worker_factory()
    ai_env.store.nodes[agent.identity.node_id].models = [MODEL]
    assignment = await ai_env.coordinator.schedule_canary(agent.identity.node_id)
    assert assignment is not None
    return agent, assignment


async def _state(ai_env, node_id: str) -> tuple[int, bool, int]:
    node = await ai_env.store.get_node(node_id)
    assert node is not None
    strikes = await ai_env.store.list_verification_penalties(node_id)
    return node.reputation, node.suspended, len(strikes)


class TestCanaryAttacks:
    @pytest.mark.asyncio
    async def test_x1_replaying_a_different_answer_is_refused(
        self, ai_env, ai_worker_factory
    ):
        """X1: replay a canary receipt with a hash that was never accepted.

        A late or mutated replay must not overwrite the recorded answer (a
        second, attacker-chosen hash would turn a fail into a pass), and the
        refusal must not be mistaken for a failed canary.
        """
        agent, assignment = await _assigned(ai_env, ai_worker_factory)
        accepted = await ai_env.coordinator.submit_canary_receipt(
            _receipt(
                agent,
                {"job_id": assignment["job_id"], "output_sha256": "1" * 64},
            )
        )
        assert accepted["status"] == "passed"

        with pytest.raises(AIError):
            await ai_env.coordinator.submit_canary_receipt(
                _receipt(
                    agent,
                    {"job_id": assignment["job_id"], "output_sha256": "2" * 64},
                )
            )

        assert await _state(ai_env, agent.identity.node_id) == (50, False, 0)
        run = await ai_env.store.get_canary_run(assignment["job_id"])
        assert run is not None and run.status == "passed"

    @pytest.mark.asyncio
    async def test_x2_another_node_cannot_claim_the_answer(
        self, ai_env, ai_worker_factory
    ):
        """X2: a colluder signs the victim's canary job with its own key.

        The receipt is verified against the *assigned* node's key, so the pass
        is refused before it is compared, and no strike is minted either.
        """
        agent, assignment = await _assigned(ai_env, ai_worker_factory)
        other = await ai_worker_factory()

        with pytest.raises(AIError):
            await ai_env.coordinator.submit_canary_receipt(
                _receipt(
                    other,
                    {"job_id": assignment["job_id"], "output_sha256": "1" * 64},
                )
            )

        assert await _state(ai_env, agent.identity.node_id) == (50, False, 0)
        assert await _state(ai_env, other.identity.node_id) == (50, False, 0)
        run = await ai_env.store.get_canary_run(assignment["job_id"])
        assert run is not None and run.status in {"scheduled", "dispatched"}

    @pytest.mark.asyncio
    async def test_x3_an_invented_canary_job_penalises_nobody(
        self, ai_env, ai_worker_factory
    ):
        """X3: submit a well-formed receipt for a run that was never issued."""
        agent = await ai_worker_factory()

        with pytest.raises(AIError):
            await ai_env.coordinator.submit_canary_receipt(
                _receipt(
                    agent,
                    {"job_id": "f" * 32, "output_sha256": "1" * 64},
                )
            )

        assert await _state(ai_env, agent.identity.node_id) == (50, False, 0)


class TestTheSuspendThresholdIsReachable:
    @pytest.mark.asyncio
    async def test_three_confirmed_failures_spread_over_seconds_suspend(
        self, ai_env, ai_worker_factory
    ):
        """A cheater confirmed three times is suspended, whatever the clock.

        Found by the C10 lane: three confirmed canary failures one second
        apart left the node serving traffic, because the suspension gate summed
        *decayed* strike weights and compared them to exactly 3.0. Each second
        of age costs a strike 1 - 0.5**(1/86400) ~= 1.2e-5, so the sum was
        2.99998: three confirmed failures only suspend when they all land in
        the same wall-clock second. The threshold is a count of confirmed
        failures inside the clean-history window; the decayed weight stays in
        the audit as the measure of how stale they are.
        """
        agent, _assignment = await _assigned(ai_env, ai_worker_factory)
        node_id = agent.identity.node_id
        base = 1_700_000_000
        weights = []
        for offset in (0, 1, 2):
            ai_env.coordinator.clock = lambda offset=offset: base + offset
            weights.append(
                await ai_env.coordinator._record_verification_failure(
                    node_id,
                    kind="canary",
                    reason="canary_mismatch",
                    job_id=None,
                    model_id=MODEL,
                )
            )
        print("decayed weights:", weights)
        node = await ai_env.store.get_node(node_id)
        assert node is not None
        assert node.suspended is True, (
            f"three confirmed failures (weights {weights}) did not suspend"
        )
