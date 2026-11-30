"""The soak's cheater mode really cheats, and pairs collude identically (C7/C1)."""

from __future__ import annotations

import argparse

import pytest

from scripts.pull_soak import CheatingBackend, _worker_plan


def _args(**overrides) -> argparse.Namespace:
    base = {
        "workers": 20,
        "cheaters": 3,
        "cheat_prob": 0.2,
        "cheat_probs": "",
        "cheat_shared_salt": False,
        "colluding_pairs": 1,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_cheaters_get_their_own_owner_and_a_pair_shares_one() -> None:
    keys = [f"key-{index}" for index in range(5)]
    plan = _worker_plan(_args(), keys)

    assert len(plan) == 20
    solo = plan[:3]
    assert [spot["owner"] for spot in solo] == [1, 2, 3]
    assert {spot["key"] for spot in solo} == {"key-1", "key-2", "key-3"}
    assert all(spot["cheat"] == 0.2 for spot in solo)

    pair = plan[3:5]
    assert {spot["owner"] for spot in pair} == {4}
    assert {spot["key"] for spot in pair} == {"key-4"}
    assert pair[0]["salt"] == pair[1]["salt"] == "pair-0"

    honest = plan[5:]
    assert all(spot["cheat"] == 0.0 for spot in honest)
    assert {spot["owner"] for spot in honest} == {0}


def test_too_few_owners_is_refused_rather_than_silently_collapsed() -> None:
    with pytest.raises(SystemExit):
        _worker_plan(_args(colluding_pairs=2), ["only", "two"])


@pytest.mark.asyncio
async def _collect(backend: CheatingBackend) -> tuple[str, tuple[int, ...]]:
    chunks = []
    async for chunk in backend.stream(
        model="m",
        messages=[{"role": "user", "content": "hello world"}],
        max_tokens=8,
        temperature=0.0,
        top_p=1.0,
        stop=[],
    ):
        chunks.append(chunk)
    return "".join(chunks), tuple(r.token_id for r in backend.last_transcript)


@pytest.mark.asyncio
async def test_a_full_cheater_forges_text_and_commitment() -> None:
    backend = CheatingBackend(probability=1.0, salt="sole-0")
    text, tokens = await _collect(backend)

    from app.ai.worker import EchoBackend

    honest = EchoBackend(allow=True)
    honest_text = "".join(
        [
            chunk
            async for chunk in honest.stream(
                model="m",
                messages=[{"role": "user", "content": "hello world"}],
                max_tokens=8,
                temperature=0.0,
                top_p=1.0,
                stop=[],
            )
        ]
    )
    assert text != honest_text
    assert text.startswith("forged[m]:")
    assert tokens != tuple(r.token_id for r in honest.last_transcript)
    assert backend.forgeries == 1


@pytest.mark.asyncio
async def test_an_honest_probability_never_forges() -> None:
    backend = CheatingBackend(probability=0.0, salt="sole-1")
    text, _tokens = await _collect(backend)

    assert not text.startswith("forged[")
    assert backend.forgeries == 0


@pytest.mark.asyncio
async def test_a_colluding_pair_forges_in_lockstep() -> None:
    left = CheatingBackend(probability=0.5, salt="pair-0")
    right = CheatingBackend(probability=0.5, salt="pair-0")
    for _ in range(6):
        assert await _collect(left) == await _collect(right)
    assert left.forgeries == right.forgeries > 0


def test_per_cheater_probabilities_mix_full_and_intermittent() -> None:
    plan = _worker_plan(
        _args(cheat_probs="1.0,0.2,1.0"), [f"key-{i}" for i in range(5)]
    )
    assert [spot["cheat"] for spot in plan[:3]] == [1.0, 0.2, 1.0]
