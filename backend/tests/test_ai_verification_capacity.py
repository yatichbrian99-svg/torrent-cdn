"""C10/D2: customer placement cannot take the last parked slots.

Verification and canary runs need a parked slot to land on. Under saturation
every terminal slot went to a customer job, so samples were lost with
``lost_sample`` and detection degraded exactly when the fleet was busiest. The
floor is a share of the free parked pull slots (default 10%, at least one) that
customer placement must leave alone.

The two directions are tested together: the floor must always leave capacity
for customers too (it never reserves the only free slot), and a push worker,
which holds no park slot, is never held back.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.ai.models import NodeType
from app.ai.scheduler import WorkerCandidate


def _candidate(node_id: str, *, transport: str = "pull", parked: bool = True):
    return WorkerCandidate(
        node_id=node_id,
        owner_id=f"owner_{node_id}",
        node_type=NodeType.COMPUTE,
        models=frozenset({"llama-3.1-8b-instruct"}),
        vram_gb=24,
        region="eu-west",
        price_micro_per_mtok=1_000_000,
        endpoint="https://worker.invalid",
        transport=transport,
        parked=parked,
    )


class _Pull:
    """Just the reservation lookup the floor needs."""

    def __init__(self, busy: set[str] | None = None) -> None:
        self.busy = busy or set()

    async def park_reservation(self, node_id: str):
        return ("job", "park") if node_id in self.busy else None


@pytest.mark.parametrize(
    ("free", "fraction", "expected"),
    [
        (0, 0.1, 0),
        (1, 0.1, 0),  # the only slot: reserving it would starve customers
        (2, 0.1, 1),
        (5, 0.1, 1),
        (10, 0.1, 1),
        (20, 0.1, 2),
        (10, 0.0, 0),  # disabled
    ],
)
def test_the_floor_is_a_share_with_a_minimum_and_a_cap(
    ai_env, free, fraction, expected
):
    ai_env.settings.verification_reserved_slots_fraction = fraction
    assert ai_env.coordinator._reserved_pull_slots(free) == expected


@pytest.mark.asyncio
async def test_customer_placement_cannot_take_the_reserved_slots(ai_env):
    ai_env.coordinator.pull = _Pull()
    candidates = [_candidate(f"node_{index}") for index in range(10)]
    kept = await ai_env.coordinator._hold_verification_floor(candidates)
    assert ai_env.coordinator._verification_floor_held == 1
    assert len(kept) == 9
    # Deterministic: the last node id by sort order is the reserved one.
    assert "node_9" not in {candidate.node_id for candidate in kept}


@pytest.mark.asyncio
async def test_a_busy_park_is_not_counted_and_push_workers_are_never_held(ai_env):
    ai_env.coordinator.pull = _Pull(busy={"node_0", "node_1"})
    candidates = [_candidate(f"node_{index}") for index in range(4)]
    candidates.append(_candidate("node_push", transport="push"))
    kept = await ai_env.coordinator._hold_verification_floor(candidates)
    # Two of the four pull nodes are already reserved, so two are free and the
    # floor is one of those; the push worker stays selectable either way.
    assert ai_env.coordinator._verification_floor_held == 1
    assert "node_push" in {candidate.node_id for candidate in kept}
    assert len(kept) == 4


@pytest.mark.asyncio
async def test_the_floor_never_consumes_all_parking(ai_env):
    ai_env.coordinator.pull = _Pull()
    for free in (1, 2, 3, 7, 25):
        candidates = [_candidate(f"node_{index:02d}") for index in range(free)]
        kept = await ai_env.coordinator._hold_verification_floor(candidates)
        assert len(kept) >= 1, free
        assert len(kept) == free - ai_env.coordinator._reserved_pull_slots(free)


@pytest.mark.asyncio
async def test_without_a_pull_store_nothing_is_reserved(ai_env):
    ai_env.coordinator.pull = None
    candidates = [_candidate(f"node_{index}") for index in range(3)]
    kept = await ai_env.coordinator._hold_verification_floor(candidates)
    assert kept == candidates
    assert ai_env.coordinator._verification_floor_held == 0


@pytest.mark.asyncio
async def test_a_reserved_node_is_still_available_to_verification(ai_env):
    """The floor exists to keep the node for verification, not to idle it."""
    ai_env.coordinator.pull = _Pull()
    candidates = [_candidate(f"node_{index}") for index in range(4)]
    held = [
        candidate
        for candidate in candidates
        if candidate.node_id
        not in {
            c.node_id
            for c in await ai_env.coordinator._hold_verification_floor(candidates)
        }
    ]
    assert len(held) == 1
    verified = await ai_env.coordinator._verification_candidates(candidates)
    assert {c.node_id for c in verified} == {c.node_id for c in candidates}
    assert replace(verified[0], parked=True).parked is True
