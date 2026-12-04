"""C8/V1-V3: a verification verdict must never penalise an honest node.

The C7 soak attributed 103 ``node.verification_failed`` events to nodes that
were honest. The cause was structural, not statistical: the owner-collapse fix
made one owner one vote, but two *independent* owners that forge the same text
still formed a 2-of-3 majority against the single honest execution. These tests
state the rule that replaces it -- a majority needs three agreeing owners, and
anything weaker is inconclusive -- and the canary ground truth that can penalise
a node without a majority at all.
"""

from __future__ import annotations

import pytest

from app.ai.store import NodeRecord

FORGED = "a" * 64
HONEST = "b" * 64
OTHER = "c" * 64


def _node(node_id: str, owner: str, *, reputation: int = 50) -> NodeRecord:
    return NodeRecord(
        node_id=node_id,
        owner_id=owner,
        identity_public_key="11" * 32,
        identity_key_id=f"key-{node_id}",
        session_public_key="22" * 32,
        reputation=reputation,
    )


async def _register(ai_env, nodes: dict[str, str]) -> None:
    for node_id, owner in nodes.items():
        ai_env.store.nodes[node_id] = _node(node_id, owner)


async def _reputation(ai_env, node_id: str) -> tuple[int, bool]:
    node = await ai_env.store.get_node(node_id)
    assert node is not None
    return node.reputation, node.suspended


class TestNoMajorityWithoutThreeOwners:
    @pytest.mark.asyncio
    async def test_two_independent_cheaters_cannot_frame_an_honest_node(self, ai_env):
        """The C7 shape: A and B (different owners) forge X, C is honest (Y).

        Desired: no verdict, no penalty, and the honest node keeps its
        reputation. The pre-C8 rule returned ``majority`` and took 20 reputation
        from C, which is the 103-event finding this phase closes.
        """
        await _register(
            ai_env, {"node-a": "owner-a", "node-b": "owner-b", "node-c": "owner-c"}
        )
        outcome = await ai_env.coordinator.record_verification(
            "job-framing", {"node-a": FORGED, "node-b": FORGED, "node-c": HONEST}
        )
        assert outcome.status == "inconclusive"
        assert outcome.faulty_nodes == ()
        assert await _reputation(ai_env, "node-c") == (50, False)

    @pytest.mark.asyncio
    async def test_same_owner_pair_is_one_vote(self, ai_env):
        await _register(
            ai_env,
            {"node-a": "owner-a", "node-b": "owner-a", "node-c": "owner-c"},
        )
        outcome = await ai_env.coordinator.record_verification(
            "job-pair", {"node-a": FORGED, "node-b": FORGED, "node-c": HONEST}
        )
        assert outcome.status == "inconclusive"
        assert outcome.faulty_nodes == ()

    @pytest.mark.asyncio
    async def test_three_way_disagreement_is_inconclusive(self, ai_env):
        await _register(
            ai_env, {"node-a": "owner-a", "node-b": "owner-b", "node-c": "owner-c"}
        )
        outcome = await ai_env.coordinator.record_verification(
            "job-three", {"node-a": FORGED, "node-b": HONEST, "node-c": OTHER}
        )
        assert outcome.status == "inconclusive"
        assert outcome.faulty_nodes == ()
