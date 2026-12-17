"""C2/P2: heartbeat health is derived by the coordinator, not claimed by the node.

`relay_reachable` used to be copied straight into `ai_nodes.healthy`, and then
into the scheduler's `healthy` bit. A worker could therefore mark itself
unplaceable (or placeable) with a boolean it sends — a client-supplied field
deciding routing. Now the field is accepted (old workers still send it) and
ignored: health is heartbeat age, measured from the coordinator's own clock.

These tests pin both halves: the scheduler mapping ignores the stored bit, and a
signed heartbeat carrying either value leaves placement unchanged.
"""

from __future__ import annotations

import pytest

from app.ai import crypto
from app.ai.clock import now_unix
from app.ai.models import (
    HeartbeatPayload,
    PlacementRequest,
    SignedEnvelope,
)
from app.ai.service import HEARTBEAT_DOMAIN, HEARTBEAT_TIMEOUT_SECONDS, Coordinator
from app.ai.store import NodeRecord


def _node(*, healthy: bool, heartbeat_age: int) -> NodeRecord:
    now = int(now_unix())
    return NodeRecord(
        node_id="node_health",
        owner_id=None,
        identity_public_key="pub",
        identity_key_id="key",
        session_public_key="session",
        models=["llama-3.1-8b-instruct"],
        healthy=healthy,
        last_heartbeat=now - heartbeat_age,
    )


def test_candidate_health_is_heartbeat_age_not_the_stored_bit():
    now = int(now_unix())
    fresh = _node(healthy=False, heartbeat_age=1)
    stale = _node(healthy=True, heartbeat_age=HEARTBEAT_TIMEOUT_SECONDS + 1)

    assert Coordinator._candidate(fresh, now=now).healthy is True
    assert Coordinator._candidate(stale, now=now).healthy is False


async def _send_heartbeat(env, agent, *, relay_reachable: bool) -> None:
    payload = HeartbeatPayload(
        node_id=agent.identity.node_id,
        free_vram_gb=80,
        loaded_models=[env.model.model_id],
        queue_depth=0,
        relay_reachable=relay_reachable,
        sent_at=int(now_unix()),
    ).model_dump(mode="json")
    envelope = SignedEnvelope(
        payload=payload,
        key_id=agent.identity.identity_key_id,
        sig=crypto.sign(
            HEARTBEAT_DOMAIN, payload, agent.identity.identity_private_key
        ),
    )
    await env.coordinator.heartbeat(envelope)


async def _place(env):
    return await env.coordinator.place(
        env.auth,
        PlacementRequest(
            model=env.model.model_id,
            max_tokens=8,
            prompt_tokens_estimate=5,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("relay_reachable", [False, True])
async def test_relay_reachable_cannot_change_placeability(
    ai_env, ai_worker_factory, relay_reachable
):
    agent = await ai_worker_factory()
    await _send_heartbeat(ai_env, agent, relay_reachable=relay_reachable)

    node = await ai_env.store.get_node(agent.identity.node_id)
    assert node is not None
    # The stored bit is no longer the worker's claim.
    assert node.healthy is True

    placed = await _place(ai_env)
    assert placed.job_id

    # And the candidate the scheduler sees agrees, whatever was sent.
    candidate = Coordinator._candidate(node, now=int(now_unix()))
    assert candidate.healthy is True
