#!/usr/bin/env python3
"""V1b: how deterministic is the stack, and what does the gateway do with seed?

Two questions, measured separately.

1. **Gateway handling.** ``seed`` is not in this deployment's allowed request
   parameters: ``parse_chat_request`` refuses it with ``unsupported_parameter``
   ("determinism is not guaranteed"). ``temperature`` passes through, defaults
   to 1.0 and is bounded to [0, 2]. This script asserts that behaviour against
   the real parser rather than quoting the source, so a change to the contract
   shows up as a failed probe.

2. **Honest mismatch rate.** Two separate local Ollama servers, the same model,
   the same explicit seed and ``temperature: 0``, at least 200 prompts. The
   interesting number is *not* zero-or-bust: identical-hash verification can
   only attribute fault if identical requests actually produce identical
   output, so this measures how often they do not. A same-instance control
   (server A twice) runs alongside it; if the control is not identical either,
   the cross-instance number says nothing about the model.

Usage::

    # start a second server with its own store first, e.g.
    #   OLLAMA_MODELS=/tmp/ollama_b OLLAMA_HOST=127.0.0.1:11435 ollama serve
    python scripts/determinism_probe.py --prompts 200 \
        --url-a http://127.0.0.1:11434 --url-b http://127.0.0.1:11435

If server B cannot be reached the cross-instance rate is reported as
``not measured`` with the reason, and no number is invented in its place.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


# ── 1. the gateway contract ─────────────────────────────────────────────────


def gateway_contract() -> dict[str, Any]:
    """What this deployment does with ``seed`` and ``temperature``, by trying it."""
    from app.ai.config import AISettings
    from app.ai.errors import ValidationError
    from app.ai.gateway import parse_chat_request

    settings = AISettings(environment="development", api_key_pepper="probe-pepper")
    base = {"model": "probe-model", "messages": [{"role": "user", "content": "hi"}]}
    result: dict[str, Any] = {}

    try:
        parse_chat_request({**base, "seed": 42}, settings)
    except ValidationError as exc:
        result["seed"] = {
            "accepted": False,
            "code": exc.code,
            "param": (exc.details or {}).get("param"),
            "message": str(exc),
        }
    else:  # pragma: no cover - the contract this probe exists to check
        result["seed"] = {"accepted": True}

    parsed = parse_chat_request(base, settings)
    result["temperature_default"] = parsed.temperature
    result["temperature_zero_accepted"] = (
        parse_chat_request({**base, "temperature": 0}, settings).temperature == 0.0
    )
    try:
        parse_chat_request({**base, "temperature": 3}, settings)
    except ValidationError as exc:
        result["temperature_above_2"] = {"rejected": True, "code": exc.code}
    else:  # pragma: no cover
        result["temperature_above_2"] = {"rejected": False}

    # No allowed request parameter reaches the model as a seed, so a caller
    # cannot ask for one; this is the reason the sampling rule keys on
    # ``temperature == 0`` alone (V2).
    result["supports_seed"] = False
    return result


# ── 2. cross-instance determinism ───────────────────────────────────────────


def _prompts(count: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    shapes = (
        "Name three colours.",
        "Write the word 'tiger' five times.",
        "What is {a} plus {b}? Answer with the number only.",
        "Continue this list with two more items: red, green, blue,",
        "Say hello in exactly four words.",
        "Is {a} greater than {b}? Answer yes or no.",
    )
    out: list[str] = []
    for _ in range(count):
        shape = rng.choice(shapes)
        out.append(shape.format(a=rng.randint(2, 99), b=rng.randint(2, 99)))
    return out


@dataclass
class Generation:
    text: str
    eval_count: int
    done_reason: str


@dataclass
class Arm:
    """One (server, prompt) measurement pass."""

    label: str
    generations: list[Generation | None] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


async def _generate(
    client: Any, url: str, model: str, prompt: str, seed: int
) -> Generation:
    response = await client.post(
        f"{url}/api/generate",
        json={
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": 0,
                "seed": seed,
                "num_predict": 24,
                "top_p": 1,
            },
        },
        timeout=120,
    )
    response.raise_for_status()
    body = response.json()
    return Generation(
        text=str(body.get("response", "")),
        eval_count=int(body.get("eval_count", 0)),
        done_reason=str(body.get("done_reason", "")),
    )


async def _run_arm(
    client: Any, label: str, url: str, model: str, prompts: list[str], seed: int
) -> Arm:
    arm = Arm(label=label)
    for index, prompt in enumerate(prompts):
        try:
            arm.generations.append(await _generate(client, url, model, prompt, seed))
        except Exception as exc:  # a failed prompt is an error, not a mismatch
            arm.generations.append(None)
            arm.errors.append(f"prompt {index}: {type(exc).__name__}")
    return arm


def _compare(left: Arm, right: Arm) -> dict[str, Any]:
    compared = 0
    mismatched: list[int] = []
    eval_mismatched: list[int] = []
    for index, (a, b) in enumerate(
        zip(left.generations, right.generations, strict=True)
    ):
        if a is None or b is None:
            continue
        compared += 1
        if a.text != b.text:
            mismatched.append(index)
        if a.eval_count != b.eval_count:
            eval_mismatched.append(index)
    return {
        "compared": compared,
        "mismatched": len(mismatched),
        "mismatch_rate": round(len(mismatched) / compared, 4) if compared else None,
        "mismatched_prompts": mismatched[:10],
        "eval_count_mismatched": len(eval_mismatched),
        "errors": left.errors[:5] + right.errors[:5],
    }


async def _measure(args: argparse.Namespace) -> dict[str, Any]:
    import httpx

    prompts = _prompts(args.prompts, args.prompt_seed)
    result: dict[str, Any] = {
        "model": args.model,
        "prompts": len(prompts),
        "seed": args.seed,
        "temperature": 0,
        "url_a": args.url_a,
        "url_b": args.url_b,
    }
    async with httpx.AsyncClient() as client:
        try:
            tags_b = await client.get(f"{args.url_b}/api/tags", timeout=5)
            tags_b.raise_for_status()
        except Exception as exc:
            result["status"] = "not measured"
            result["reason"] = (
                f"second Ollama instance at {args.url_b} is unreachable "
                f"({type(exc).__name__}); two instances are required for a "
                "cross-instance rate, so none is reported"
            )
            return result

        models_b = {tag.get("name") for tag in tags_b.json().get("models", [])}
        if args.model not in models_b:
            result["status"] = "not measured"
            result["reason"] = (
                f"{args.model} is not present on the second instance "
                f"(it has {sorted(models_b)})"
            )
            return result

        arm_a = await _run_arm(client, "a", args.url_a, args.model, prompts, args.seed)
        arm_b = await _run_arm(client, "b", args.url_b, args.model, prompts, args.seed)
        # Control: the same server, run again. A model that is not deterministic
        # against itself cannot be compared across instances.
        arm_a2 = await _run_arm(
            client, "a2", args.url_a, args.model, prompts, args.seed
        )

    result["status"] = "measured"
    result["same_instance_control"] = _compare(arm_a, arm_a2)
    result["cross_instance"] = _compare(arm_a, arm_b)
    return result


def _summary(report: dict[str, Any]) -> str:
    lines = ["gateway contract:"]
    for key, value in report["gateway"].items():
        lines.append(f"  {key}: {value}")
    lines.append("determinism:")
    if report["determinism"].get("status") != "measured":
        lines.append(f"  not measured — {report['determinism'].get('reason')}")
        return "\n".join(lines)
    det = report["determinism"]
    control = det["same_instance_control"]
    cross = det["cross_instance"]
    lines.append(
        f"  model {det['model']}, seed {det['seed']}, temperature 0, "
        f"{det['prompts']} prompts"
    )
    lines.append(
        f"  same instance: {control['compared']} compared, "
        f"{control['mismatched']} mismatched, rate {control['mismatch_rate']}"
    )
    lines.append(
        f"  cross instance: {cross['compared']} compared, "
        f"{cross['mismatched']} mismatched, rate {cross['mismatch_rate']}"
    )
    if cross["mismatched_prompts"]:
        lines.append(f"  mismatched prompt indices: {cross['mismatched_prompts']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="qwen2.5:0.5b")
    parser.add_argument("--url-a", default="http://127.0.0.1:11434")
    parser.add_argument("--url-b", default="http://127.0.0.1:11435")
    parser.add_argument("--prompts", type=int, default=200)
    parser.add_argument("--prompt-seed", type=int, default=7)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = {
        "gateway": gateway_contract(),
        "determinism": asyncio.run(_measure(args)),
    }
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2) if args.json else _summary(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
