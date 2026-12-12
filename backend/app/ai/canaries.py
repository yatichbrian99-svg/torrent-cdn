"""Known-answer canary probes: the MECHANISM, not the bank (C8/V2b, C10/C-PRIV).

A probe is a temperature-0 prompt whose output hash is recorded from at least
two independent trusted engine instances before it is used against a worker.
Because the accepted answer is ground truth, a failing canary needs no majority
and can therefore never be manufactured by colluding workers.

C10/C-PRIV moved the *bank* out of the repository. A public repository cannot
hold the prompts: a worker that knows them can answer every probe correctly and
cheat on customer traffic. This module therefore contains only:

* :class:`CanaryProbeSpec`, the wire shape of one probe;
* :data:`SYNTHETIC_CANARY_PROBES`, deliberately trivial fixtures for tests and
  for the fake engines those tests use -- never registered by the loader;
* :func:`generate_parametric_probes`, a generator whose prompts are exact
  transformations of random secret-seeded tokens. For those kinds the expected
  answer is derived locally (:func:`derive_expected`), so a leaked prompt is
  worth little: the next deployment generates a different bank.

The real bank (prompts plus accepted output hashes per model) lives only in the
database registry, loaded from a file outside the repository by
``scripts/canary_register.py`` or ``POST /api/ai/v1/admin/canaries/load``.
See ``app/ai/canary_bank.py`` for the loader and the file schema.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass


@dataclass(frozen=True)
class CanaryProbeSpec:
    probe_id: str
    messages: tuple[dict[str, str], ...]
    max_tokens: int = 8


#: Tiny synthetic fixtures. They exist so tests and the stub-engine soak have a
#: probe to register; they are not a production bank and the private loader is
#: never pointed at them. The prompt text carries no secret: knowing it buys a
#: cheater nothing, because these probes are only used against fake engines.
SYNTHETIC_CANARY_PROBES: tuple[CanaryProbeSpec, ...] = (
    CanaryProbeSpec(
        probe_id="synthetic-blue",
        messages=({"role": "user", "content": "Reply with exactly: blue"},),
    ),
    CanaryProbeSpec(
        probe_id="synthetic-green",
        messages=({"role": "user", "content": "Reply with exactly: green"},),
    ),
)


#: Parametric kinds whose expected output is a deterministic function of the
#: generated token. Each entry is documented because the registration path
#: compares the trusted engines' output with the locally derived answer: a
#: mismatch there is a misconfigured engine, not a bad probe.
#:
#: ``reverse``      -- the token written backwards
#: ``upper``        -- the token in uppercase
#: ``count_letters``-- the number of letters in the token, as digits
#: ``nth_letter``   -- letter number N of the token (1-based)
#: ``first_letter`` -- the token's first letter
#: ``sorted_letters`` -- the token's letters in alphabetical order
#: ``hyphenate``    -- the token's letters separated by hyphens
PARAMETRIC_KINDS: tuple[str, ...] = (
    "reverse",
    "upper",
    "count_letters",
    "nth_letter",
    "first_letter",
    "sorted_letters",
    "hyphenate",
)

#: No ``l``: it is easy to confuse with ``1``/``I`` in a tiny model's output.
_ALPHABET = "abcdefghijkmnopqrstuvwxyz"


@dataclass(frozen=True)
class ParametricProbe:
    """A generated probe and the answer derived from its token."""

    probe_id: str
    kind: str
    token: str
    messages: tuple[dict[str, str], ...]
    max_tokens: int
    expected_output: str


def _token(seed: str, index: int) -> tuple[str, int]:
    """A stable token for ``index``; the int is the token's declared position."""
    digest = hmac.new(
        seed.encode("utf-8"), f"canary-token:{index}".encode(), hashlib.sha256
    ).digest()
    length = 5 + digest[0] % 4
    token = "".join(_ALPHABET[byte % len(_ALPHABET)] for byte in digest[1 : 1 + length])
    return token, index


#: Several phrasings per kind, chosen by index. One fixed sentence per kind
#: would itself be a fingerprint: a worker could match the template without
#: knowing the token (X4's finding). Openings are distinct across variants.
_TEMPLATES: dict[str, tuple[tuple[str, str, int], ...]] = {
    "reverse": (
        ("Write the word '{token}' backwards. Output only that word.", "reverse", 16),
        (
            "Spell '{token}' in reverse. Reply using the reversed word alone.",
            "reverse",
            16,
        ),
        ("Reverse the characters in '{token}'. Output only the result.", "reverse", 16),
    ),
    "upper": (
        (
            "Write the word '{token}' in uppercase letters. Output only that word.",
            "upper",
            16,
        ),
        (
            "Convert '{token}' to capital letters. Return just the converted word.",
            "upper",
            16,
        ),
        ("Type '{token}' in all caps. Nothing else in the reply.", "upper", 16),
    ),
    "count_letters": (
        (
            "How many letters are in the word '{token}'? Reply with the digit alone.",
            "count",
            8,
        ),
        ("Count the characters of '{token}'. Reply with the number alone.", "count", 8),
        ("Tell me the length of '{token}' as a digit and nothing more.", "count", 8),
    ),
    "nth_letter": (
        (
            (
                "What is letter number {position} of the word '{token}'? "
                "One letter only, no other words."
            ),
            "nth",
            8,
        ),
        (
            "Name the letter at position {position} in '{token}'. One letter only.",
            "nth",
            8,
        ),
        (
            "Give me the {position}th character of '{token}'. Output that character.",
            "nth",
            8,
        ),
    ),
    "first_letter": (
        (
            (
                "What is the first letter of the word '{token}'? "
                "One letter only, no other words."
            ),
            "first",
            8,
        ),
        ("Which character starts '{token}'? Reply with one character.", "first", 8),
        (
            "Identify the initial letter of '{token}'. Only the letter, no punctuation.",
            "first",
            8,
        ),
    ),
    "sorted_letters": (
        (
            (
                "Put the letters of the word '{token}' in alphabetical order. "
                "Output only the letters."
            ),
            "sorted",
            16,
        ),
        (
            (
                "Arrange the characters of '{token}' from a to z. Reply with the "
                "arranged letters alone."
            ),
            "sorted",
            16,
        ),
        (
            "Sort the letters in '{token}' alphabetically. Output just the sorted string.",
            "sorted",
            16,
        ),
    ),
    "hyphenate": (
        (
            (
                "Put a hyphen between every letter of the word '{token}'. "
                "Output only the result."
            ),
            "hyphenate",
            32,
        ),
        (
            (
                "Separate each character of '{token}' with a dash. Answer with the "
                "dashed string only."
            ),
            "hyphenate",
            32,
        ),
        (
            "Insert a '-' between the letters of '{token}'. Return only the joined text.",
            "hyphenate",
            32,
        ),
    ),
}


def _expected_for(kind: str, token: str, position: int) -> str:
    if kind == "reverse":
        return token[::-1]
    if kind == "upper":
        return token.upper()
    if kind == "count_letters":
        return str(len(token))
    if kind == "nth_letter":
        return token[position - 1]
    if kind == "first_letter":
        return token[0]
    if kind == "sorted_letters":
        return "".join(sorted(token))
    if kind == "hyphenate":
        return "-".join(token)
    raise ValueError(f"unknown parametric canary kind {kind!r}")


def _prompt_for(kind: str, token: str, index: int) -> tuple[str, str, int]:
    """(prompt, expected output, max_tokens) for one kind and variant."""
    position = 1 + index % len(token)
    templates = _TEMPLATES.get(kind)
    if not templates:
        raise ValueError(f"unknown parametric canary kind {kind!r}")
    template, _expected_kind, max_tokens = templates[
        (index // len(PARAMETRIC_KINDS)) % len(templates)
    ]
    return (
        template.format(token=token, position=position),
        _expected_for(kind, token, position),
        max_tokens,
    )


def derive_expected(kind: str, token: str, index: int = 0) -> str:
    """The locally derivable answer for a generated probe (documented above)."""
    return _prompt_for(kind, token, index)[1]


def generate_parametric_probes(seed: str, count: int) -> tuple[ParametricProbe, ...]:
    """Generate ``count`` distinct probes from a secret seed.

    The seed must never be committed (the loader and the generator both refuse a
    seed file inside the repository). Same seed and count give the same bank,
    which makes the registry reproducible; a different seed gives a different
    bank, which is what makes a leaked bank expire at the next rotation.
    """
    if not seed:
        raise ValueError("a canary seed is required")
    if count < 1:
        raise ValueError("count must be at least 1")
    probes: list[ParametricProbe] = []
    seen: set[str] = set()
    index = 0
    while len(probes) < count:
        token, position = _token(seed, index)
        if token in seen:
            index += 1
            continue
        seen.add(token)
        kind = PARAMETRIC_KINDS[index % len(PARAMETRIC_KINDS)]
        prompt, expected, max_tokens = _prompt_for(kind, token, position)
        probes.append(
            ParametricProbe(
                probe_id=f"param-{kind.replace('_', '-')}-{position:03d}",
                kind=kind,
                token=token,
                messages=({"role": "user", "content": prompt},),
                max_tokens=max_tokens,
                expected_output=expected,
            )
        )
        index += 1
    return tuple(probes)
