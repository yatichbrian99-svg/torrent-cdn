"""C10: a confirmation re-probe is an obligation, not a best-effort handoff.

The 50-canary burst found the hole this module pins: when a cheater's first
canary mismatch produced a re-probe, ``_issue_canary_run`` needed a parked
worker *at that instant*. A worker between parks (the normal case after posting
a receipt) made it return ``None``, and the re-probe was dropped -- audited as
``canary.deferred`` / ``not_parked`` and never retried with a different probe.
The cheater therefore collected first failures forever and was never convicted;
the node only ever reached 1-2 confirmed failures where three are required.

The replacement: the mismatch persists an attempt-2 run row with ``due_at`` and
``expires_at`` (a different probe than the failed one, via the existing
``replays`` selection), no ticket. The periodic dispatch hands it over at the
node's next park. If the window elapses first, the obligation is closed as
``expired``, audited ``canary.unverifiable_for_confirmation`` and penalises
nobody -- a deferred or expired obligation is never evidence of cheating.
"""

from __future__ import annotations

import pytest

from app.ai import crypto
from app.ai.models import SignedEnvelope
from app.ai.receipts import RECEIPT_DOMAIN

MODEL = "llama-3.1-8b-instruct"

PROBE_ONE = [{"role": "user", "content": "Reply with exactly: blue"}]
PROBE_TWO = [{"role": "user", "content": "Reply with exactly: green"}]

#: Not either probe's accepted hash: a mismatch on any confirmed probe.
WRONG = "f" * 64


class _Pull:
    """A pull store with one slot the test parks and unparks by hand."""

    def __init__(self) -> None:
        self.park: dict[str, str] | None = None
        self.reserved: tuple[str, str] | None = None

    async def current_park(self, node_id: str, *, raise_on_error: bool = False):
        return self.park

    async def reserve_park(
        self, node_id: str, park_id: str, job_id: str, ttl_seconds: int
    ) -> bool:
        if self.reserved is not None:
            return False
        self.reserved = (job_id, park_id)
        return True

    async def park_reservation(self, node_id: str):
        return self.reserved

    async def release_park_reservation(self, job_id: str) -> bool:
        if self.reserved is not None and self.reserved[0] == job_id:
            self.reserved = None
            return True
        return False


def _receipt(agent, payload: dict) -> SignedEnvelope:
    signed = crypto.sign(RECEIPT_DOMAIN, payload, agent.identity.identity_private_key)
    return SignedEnvelope(
        payload=payload,
        key_id=agent.identity.identity_key_id,
        alg="Ed25519",
        sig=signed,
    )


async def _probes(ai_env) -> None:
    for probe_id, messages in (("canary-1", PROBE_ONE), ("canary-2", PROBE_TWO)):
        await ai_env.coordinator.register_canary_probe(
            model_id=MODEL, probe_id=probe_id, messages=messages
        )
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


async def _deferred_confirmation(ai_env, ai_worker_factory):
    """Drive one canary mismatch while the node is between parks.

    Returns ``(agent, first_run, pull)``. The first run is issued over push so
    the test does not need a park to get a canary; the node is switched to pull
    with no park before the receipt, which is exactly the burst's race.
    """
    await _probes(ai_env)
    agent = await ai_worker_factory()
    node_id = agent.identity.node_id
    ai_env.store.nodes[node_id].models = [MODEL]
    ai_env.store.nodes[node_id].transport = "push"

    now = [1_000]
    ai_env.coordinator.clock = lambda: now[0]

    # Registration queues its own canary before the probes existed; clear it so
    # the run rows this test reads belong only to the scenario.
    for stale in await ai_env.store.list_canary_runs(node_id=node_id, limit=10):
        await ai_env.store.update_canary_run(
            stale.job_id, status="failed", reason="test_setup"
        )

    first = await ai_env.coordinator.schedule_canary(node_id)
    assert first is not None

    ai_env.store.nodes[node_id].transport = "pull"
    pull = _Pull()
    ai_env.coordinator.pull = pull

    result = await ai_env.coordinator.submit_canary_receipt(
        _receipt(agent, {"job_id": first["job_id"], "output_sha256": WRONG})
    )
    return agent, first, pull, result, now


@pytest.mark.asyncio
async def test_a_deferred_confirmation_is_persisted_with_a_window(
    ai_env, ai_worker_factory
):
    agent, first, _pull, result, _now = await _deferred_confirmation(
        ai_env, ai_worker_factory
    )
    node_id = agent.identity.node_id

    # The old drop path (canary.deferred / not_parked with no run row) must not
    # be what recorded this.
    dropped = [
        entry["detail"]
        for entry in ai_env.store.audit_log
        if entry["event"] == "canary.deferred"
        and (entry.get("detail") or {}).get("reason") == "not_parked"
    ]
    assert dropped == [], dropped
    # The handoff cannot happen now (no park), but the obligation must exist.
    assert result["status"] == "deferred", result
    runs = await ai_env.store.list_canary_runs(node_id=node_id, limit=10)
    attempts = {run.attempt: run for run in runs}
    assert 2 in attempts, [(run.attempt, run.status) for run in runs]
    obligation = attempts[2]
    window = int(ai_env.settings.canary_confirmation_window_seconds)
    assert window >= 3 * int(ai_env.settings.canary_interval_seconds)
    assert obligation.status == "scheduled"
    assert obligation.parent_job_id == first["job_id"]
    assert obligation.probe_id != first["probe_id"]
    assert obligation.ticket is None  # issued at dispatch, never stale
    assert obligation.due_at == 1_000
    assert obligation.expires_at == 1_000 + window

    events = [entry["event"] for entry in ai_env.store.audit_log]
    assert "canary.confirmation_pending" in events
    assert await _status(ai_env, node_id) == (50, False, 0)


@pytest.mark.asyncio
async def test_the_next_park_confirms_a_cheater(ai_env, ai_worker_factory):
    agent, first, pull, result, _now = await _deferred_confirmation(
        ai_env, ai_worker_factory
    )
    node_id = agent.identity.node_id
    assert result["status"] == "deferred"
    runs = await ai_env.store.list_canary_runs(node_id=node_id, limit=10)
    obligation = next(run for run in runs if run.attempt == 2)

    # The worker re-parks: the sweep hands the obligation over with a fresh
    # ticket (the one issued at mismatch time would have expired).
    pull.park = {"park_id": "park-1"}
    assignment = await ai_env.coordinator.take_canary_assignment(obligation.job_id)
    assert assignment is not None
    assert assignment["ticket"] is not None
    dispatched = await ai_env.store.get_canary_run(obligation.job_id)
    assert dispatched is not None and dispatched.status == "dispatched"

    confirmed = await ai_env.coordinator.submit_canary_receipt(
        _receipt(agent, {"job_id": obligation.job_id, "output_sha256": WRONG})
    )
    assert confirmed["status"] == "confirmed", confirmed
    run = await ai_env.store.get_canary_run(obligation.job_id)
    assert run is not None and run.status == "confirmed"
    assert await _status(ai_env, node_id) == (30, False, 1)
    assert first["probe_id"] != obligation.probe_id


@pytest.mark.asyncio
async def test_an_honest_reprobe_passes_and_penalises_nobody(ai_env, ai_worker_factory):
    agent, _first, pull, result, _now = await _deferred_confirmation(
        ai_env, ai_worker_factory
    )
    node_id = agent.identity.node_id
    assert result["status"] == "deferred"
    runs = await ai_env.store.list_canary_runs(node_id=node_id, limit=10)
    obligation = next(run for run in runs if run.attempt == 2)

    pull.park = {"park_id": "park-1"}
    assert await ai_env.coordinator.take_canary_assignment(obligation.job_id)

    # The second probe is answered correctly, so the first mismatch was noise.
    passed = await ai_env.coordinator.submit_canary_receipt(
        _receipt(
            agent,
            {
                "job_id": obligation.job_id,
                "output_sha256": obligation.probe_id[-1] * 64,
            },
        )
    )
    assert passed["status"] == "passed", passed
    assert await _status(ai_env, node_id) == (50, False, 0)


@pytest.mark.asyncio
async def test_an_expired_obligation_penalises_nobody(ai_env, ai_worker_factory):
    agent, _first, _pull, result, now = await _deferred_confirmation(
        ai_env, ai_worker_factory
    )
    node_id = agent.identity.node_id
    assert result["status"] == "deferred"
    runs = await ai_env.store.list_canary_runs(node_id=node_id, limit=10)
    obligation = next(run for run in runs if run.attempt == 2)
    assert obligation.expires_at is not None

    # The worker stays between parks past the window.
    now[0] = int(obligation.expires_at)
    expired = await ai_env.coordinator.expire_canary_obligations()
    assert expired == 1

    run = await ai_env.store.get_canary_run(obligation.job_id)
    assert run is not None
    assert run.status == "expired"
    assert run.reason == "confirmation_window_elapsed"
    assert await _status(ai_env, node_id) == (50, False, 0)
    events = [entry["event"] for entry in ai_env.store.audit_log]
    assert "canary.unverifiable_for_confirmation" in events

    # Nothing left to dispatch, and a later sweep does not resurrect it.
    assert await ai_env.store.list_canary_runs(status="scheduled", limit=10) == []
    assert await ai_env.coordinator.expire_canary_obligations() == 0


@pytest.mark.asyncio
async def test_the_window_defaults_to_several_canary_intervals(ai_env):
    settings = ai_env.settings
    window = int(settings.canary_confirmation_window_seconds)
    interval = int(settings.canary_interval_seconds)
    assert window == 3 * interval
