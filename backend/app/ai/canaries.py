"""Known-answer canary probes (C8/V2b).

A probe is a temperature-0 prompt whose output hash is recorded from at least
two independent trusted engine instances before it is used against a worker.
Because the accepted answer is ground truth, a failing canary needs no majority
and can therefore never be manufactured by colluding workers.

The prompts are deliberately short and self-contained so a small instruct model
answers them deterministically. The *expected* text is not stored here: the
registry stores the hash each trusted engine produced, which is what a worker's
receipt is compared with.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CanaryProbeSpec:
    probe_id: str
    messages: tuple[dict[str, str], ...]
    max_tokens: int = 8


CANARY_PROBES: tuple[CanaryProbeSpec, ...] = (
    CanaryProbeSpec(
        probe_id="canary-colour",
        messages=(
            {
                "role": "user",
                "content": "Answer with one word only, no punctuation: blue",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-number",
        messages=(
            {
                "role": "user",
                "content": "What is two plus three? Answer with the digit only.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-weekday",
        messages=(
            {
                "role": "user",
                "content": "What day comes immediately after Monday? One word only.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-reverse",
        messages=(
            {
                "role": "user",
                "content": "Write the word 'stressed' backwards. Output only that word.",
            },
        ),
    ),
)
