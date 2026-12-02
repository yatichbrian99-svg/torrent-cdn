"""Known-answer canary probes (C8/V2b).

A probe is a temperature-0 prompt whose output hash is recorded from at least
two independent trusted engine instances before it is used against a worker.
Because the accepted answer is ground truth, a failing canary needs no majority
and can therefore never be manufactured by colluding workers.

The *expected* text is not stored here: the registry stores the hash each
trusted engine produced, which is what a worker's receipt is compared with.

C10/X4: the bank is deliberately wide. A probe has to be answerable by a small
instruct model, but it must not be *recognisable*: the first four probes were
all 47-59 characters long and three of the four contained an explicit "one word
only" instruction, which is a style a worker can match with one regex without
ever seeing the bank. Probes now span short factoids, arithmetic, rewriting,
extraction, formatting and ordering, with different lengths and openings. The
residual (a worker holding this public bank can hash prompts against it) is
recorded in LIMITATIONS.md; rotating the bank per deployment is the
operational answer, and selection is already uniform over the registered
probes.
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
    CanaryProbeSpec(
        probe_id="canary-capital-fr",
        messages=(
            {
                "role": "user",
                "content": "Name the capital city of France.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-capital-jp",
        messages=(
            {
                "role": "user",
                "content": "What is the capital of Japan?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-sum-small",
        messages=(
            {
                "role": "user",
                "content": "Compute 17 + 25.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-product",
        messages=(
            {
                "role": "user",
                "content": "What is 6 times 7?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-difference",
        messages=(
            {
                "role": "user",
                "content": "What is 40 minus 9?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-alphabet",
        messages=(
            {
                "role": "user",
                "content": "Which letter follows K in the English alphabet?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-planet",
        messages=(
            {
                "role": "user",
                "content": "What is the largest planet in our solar system?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-element",
        messages=(
            {
                "role": "user",
                "content": "What is the chemical symbol for gold?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-sorted",
        messages=(
            {
                "role": "user",
                "content": "Put 4, 1 and 3 in order from smallest to largest.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-upper",
        messages=(
            {
                "role": "user",
                "content": "Write the word 'lamp' in uppercase letters.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-lower",
        messages=(
            {
                "role": "user",
                "content": "Change the text HELLO to lowercase.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-plural",
        messages=(
            {
                "role": "user",
                "content": "What is the plural of the word 'mouse'?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-past",
        messages=(
            {
                "role": "user",
                "content": "Write the past tense of the verb 'go'.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-json",
        messages=(
            {
                "role": "user",
                "content": "Write the JSON object with a single key ok set to true.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-join",
        messages=(
            {
                "role": "user",
                "content": "Put a hyphen between the words red and fox.",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-count-letters",
        messages=(
            {
                "role": "user",
                "content": "How many letters are in the word 'banana'?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-opposite",
        messages=(
            {
                "role": "user",
                "content": "What word means the opposite of 'early'?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-unit",
        messages=(
            {
                "role": "user",
                "content": "How many minutes are there in one hour?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-first-letter",
        messages=(
            {
                "role": "user",
                "content": "What is the first letter of the word 'quartz'?",
            },
        ),
    ),
    CanaryProbeSpec(
        probe_id="canary-month",
        messages=(
            {
                "role": "user",
                "content": "Which month is the third one of the calendar year?",
            },
        ),
    ),
)
