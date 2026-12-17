#!/usr/bin/env python3
"""Shadow corpus runner: canonical count vs the engine's own count.

Phase B2 records the pinned tokenizer's count next to the billed number but
never enforces it. This script is how the decision to enforce gets made: run a
broad corpus through a real engine, compare the two counts per request, and
report the distribution. It refuses to declare go/no-go below the agreed bar
(2000 requests, outputs to ``max_tokens`` 4096, multi-turn, system prompts,
non-English, whitespace-heavy and code), because a small sample of easy prompts
is exactly how an incompatible counter looks correct.

Targets
-------
* ``--mode ollama`` — a local Ollama (``/api/chat``), which reports
  ``prompt_eval_count`` and ``eval_count`` per response.
* ``--mode openai`` — any OpenAI-compatible endpoint, which reports ``usage`` in
  the response body. Against staging that is the TCDN-AI gateway itself, so the
  comparison is canonical-vs-gateway rather than canonical-vs-engine.

Nothing is persisted beyond the JSON report the caller asks for, and prompts are
never written to it — only ids, counts and timings.

Usage
-----
    python scripts/tokenizer_shadow_corpus.py \\
        --mode ollama --endpoint http://127.0.0.1:11434 \\
        --model qwen2.5:0.5b \\
        --tokenizer /path/to/tokenizer.json \\
        --limit 200 --output /tmp/shadow-corpus.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from app.ai.tokenizer_count import (
    TokenCounter,
    TokenizerArtifactStore,
)
from app.ai.tokenizer_profiles import TokenProfile

#: The agreed bar. Not a suggestion: below it the script says INSUFFICIENT.
GO_BAR_REQUESTS = 2_000
GO_BAR_OUTPUT_TOLERANCE = 1
GO_BAR_MAX_RATE_BEYOND_ONE_PERCENT = 0.0


@dataclass(frozen=True)
class Case:
    name: str
    category: str
    messages: list[dict[str, str]]
    max_tokens: int = 256


def corpus() -> list[Case]:
    """A deliberately unkind corpus, in fixed order (reproducible runs)."""
    system = {"role": "system", "content": "You are a terse assistant."}
    cases: list[Case] = [
        Case(
            "plain",
            "plain",
            [{"role": "user", "content": "Name three ocean currents."}],
        ),
        Case(
            "system",
            "system",
            [system, {"role": "user", "content": "Why is the sky blue?"}],
        ),
        Case(
            "multi_turn",
            "multi_turn",
            [
                system,
                {"role": "user", "content": "What is a magnet link?"},
                {"role": "assistant", "content": "A URI that names content by hash."},
                {"role": "user", "content": "How does a DHT find peers for one?"},
            ],
        ),
        Case(
            "multi_turn_long",
            "multi_turn",
            [
                {"role": "user", "content": "Explain BitTorrent piece selection."},
                {
                    "role": "assistant",
                    "content": "Rarest-first picks the piece with fewest copies.",
                },
                {"role": "user", "content": "And endgame mode?"},
                {
                    "role": "assistant",
                    "content": "It requests the last blocks from several peers.",
                },
                {"role": "user", "content": "Summarise both in one sentence."},
            ],
        ),
        Case(
            "non_english_fr",
            "non_english",
            [{"role": "user", "content": "Expliquez la différence entre TCP et UDP."}],
        ),
        Case(
            "non_english_sw",
            "non_english",
            [
                {
                    "role": "user",
                    "content": "Eleza kwa ufupi jinsi mtandao wa torrent unavyofanya kazi.",
                }
            ],
        ),
        Case(
            "non_english_ja",
            "non_english",
            [
                {
                    "role": "user",
                    "content": "磁気リンクとは何ですか。簡単に説明してください。",
                }
            ],
        ),
        Case(
            "non_english_ar",
            "non_english",
            [
                {
                    "role": "user",
                    "content": "اشرح الفرق بين التشفير المتماثل وغير المتماثل.",
                }
            ],
        ),
        Case(
            "whitespace",
            "whitespace",
            [{"role": "user", "content": "a\n\n\n   b\t\tc     d\n  \n e"}],
        ),
        Case(
            "whitespace_code",
            "whitespace",
            [
                {
                    "role": "user",
                    "content": "def  f( x ):\n\n\treturn   x+1\n\n\nprint( f( 2 ) )\n",
                }
            ],
        ),
        Case(
            "code_python",
            "code",
            [
                {
                    "role": "user",
                    "content": (
                        "Fix this function:\n\n"
                        "def median(xs):\n"
                        "    xs.sort()\n"
                        "    n = len(xs)\n"
                        "    return xs[n // 2]\n"
                    ),
                }
            ],
        ),
        Case(
            "code_sql",
            "code",
            [
                {
                    "role": "user",
                    "content": "SELECT account_id, sum(amount_micro) FROM ai_ledger_entries GROUP BY 1 ORDER BY 2 DESC LIMIT 5; -- explain",
                }
            ],
        ),
        Case(
            "unicode_emoji",
            "unicode",
            [
                {
                    "role": "user",
                    "content": "Rate these: 🙂 🚀 ✅ — and explain the last one.",
                }
            ],
        ),
        Case(
            "empty_content",
            "edge",
            [{"role": "user", "content": ""}],
        ),
        Case(
            "long_prompt",
            "long",
            [
                {
                    "role": "user",
                    "content": " ".join(
                        f"Fact {index}: the network stores shards by hash."
                        for index in range(1, 61)
                    ),
                }
            ],
            512,
        ),
        Case(
            "forced_length",
            "length",
            [
                {
                    "role": "user",
                    "content": "Write an essay about distributed hash tables.",
                }
            ],
            8,
        ),
        Case(
            "forced_length_code",
            "length",
            [{"role": "user", "content": "Write a 200-line Python HTTP server."}],
            16,
        ),
        Case(
            "max_output",
            "max_tokens_4096",
            [
                {
                    "role": "user",
                    "content": "Write a numbered list of 100 networking terms.",
                }
            ],
            4096,
        ),
    ]
    return cases


def build_profile(tokenizer_path: Path, model_id: str) -> tuple[TokenProfile, Path]:
    """Content-address the tokenizer into a temp artifact dir (never committed)."""
    body = tokenizer_path.read_bytes()
    sha = hashlib.sha256(body).hexdigest()
    directory = Path(tempfile.mkdtemp(prefix="tcdn-shadow-corpus-"))
    (directory / f"{sha}.json").write_bytes(body)
    profile = TokenProfile(
        model_id=model_id,
        manifest_hash="0" * 64,
        tokenizer_id=f"{model_id}:{sha[:12]}",
        tokenizer_sha256=sha,
        chat_template_id="qwen2.5-chatml",
        chat_template_sha256="0" * 64,
        max_context=32_768,
    )
    return profile, directory


async def call_ollama(
    client: httpx.AsyncClient, endpoint: str, model: str, case: Case
) -> dict[str, Any]:
    response = await client.post(
        endpoint.rstrip("/") + "/api/chat",
        json={
            "model": model,
            "messages": case.messages,
            "stream": False,
            "options": {"num_predict": case.max_tokens, "temperature": 0},
        },
    )
    response.raise_for_status()
    body = response.json()
    return {
        "prompt_tokens": int(body.get("prompt_eval_count") or 0),
        "output_tokens": int(body.get("eval_count") or 0),
        "text": (body.get("message") or {}).get("content") or "",
        "finish_reason": body.get("done_reason") or "unknown",
    }


async def call_openai(
    client: httpx.AsyncClient, endpoint: str, model: str, case: Case
) -> dict[str, Any]:
    response = await client.post(
        endpoint.rstrip("/") + "/chat/completions",
        json={
            "model": model,
            "messages": case.messages,
            "max_tokens": case.max_tokens,
            "temperature": 0,
        },
    )
    response.raise_for_status()
    body = response.json()
    usage = body.get("usage") or {}
    return {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
        "text": (body.get("choices") or [{}])[0].get("message", {}).get("content")
        or "",
    }


async def run(args: argparse.Namespace) -> dict[str, Any]:
    profile, directory = build_profile(Path(args.tokenizer), args.model)
    counter = TokenCounter(TokenizerArtifactStore(directory))
    tokenizer = counter.artifacts.load(profile)
    eos_id = tokenizer.token_to_id("<|im_end|>")
    cases = corpus()
    if args.limit:
        cases = cases[: args.limit]
    if args.repeat > 1:
        heavy = [case for case in cases if case.max_tokens >= 4096]
        light = [case for case in cases if case.max_tokens < 4096]
        cases = [
            Case(f"{case.name}#{round_}", case.category, case.messages, case.max_tokens)
            for round_ in range(1, args.repeat + 1)
            for case in light
        ] + heavy

    call = call_ollama if args.mode == "ollama" else call_openai
    headers = {"Authorization": f"Bearer {args.api_key}"} if args.api_key else {}
    rows: list[dict[str, Any]] = []
    latencies: list[float] = []

    async with httpx.AsyncClient(timeout=args.timeout, headers=headers) as client:
        for index, case in enumerate(cases, start=1):
            started = time.monotonic()
            try:
                engine = await call(client, args.endpoint, args.model, case)
            except Exception as exc:  # report and continue: one bad case is data
                rows.append(
                    {
                        "name": case.name,
                        "category": case.category,
                        "error": type(exc).__name__,
                    }
                )
                continue
            latencies.append(time.monotonic() - started)
            canonical_prompt = (
                await counter.count_prompt(profile, case.messages)
            ).tokens
            canonical_output = await counter.count_text(profile, engine["text"])
            delivered_ids = tokenizer.encode(
                engine["text"], add_special_tokens=False
            ).ids
            rows.append(
                {
                    "name": case.name,
                    "category": case.category,
                    "max_tokens": case.max_tokens,
                    "engine_prompt_tokens": engine["prompt_tokens"],
                    "canonical_prompt_tokens": canonical_prompt,
                    "delta_prompt": canonical_prompt - engine["prompt_tokens"],
                    "engine_output_tokens": engine["output_tokens"],
                    "canonical_output_tokens": canonical_output,
                    "delta_output": canonical_output - engine["output_tokens"],
                    "finish_reason": engine["finish_reason"],
                    "ends_at_eos": bool(delivered_ids) and delivered_ids[-1] == eos_id,
                    # The hypothesis under test: the engine bills the EOS it
                    # emitted, which is not part of the delivered text.
                    "delta_if_eos_counted": (
                        canonical_output + 1 - engine["output_tokens"]
                    ),
                }
            )
            if index % 25 == 0:
                print(f"  {index}/{len(cases)} requests", file=sys.stderr)

    return summarise(rows, latencies, args)


def summarise(
    rows: list[dict[str, Any]], latencies: list[float], args: argparse.Namespace
) -> dict[str, Any]:
    measured = [row for row in rows if "error" not in row]
    prompt_deltas = [row["delta_prompt"] for row in measured]
    output_deltas = [row["delta_output"] for row in measured]
    # Past the tolerance AND past 1 % of the canonical count. A +1 token on a
    # 10-token answer is 10 %, but it is inside the tolerance, so it is not the
    # failure the bar describes.
    beyond = [
        row
        for row in measured
        if abs(row["delta_output"]) > GO_BAR_OUTPUT_TOLERANCE
        and row["canonical_output_tokens"] > 0
        and abs(row["delta_output"]) * 100 > row["canonical_output_tokens"]
    ]
    distribution: dict[str, int] = {}
    for delta in output_deltas:
        distribution[str(delta)] = distribution.get(str(delta), 0) + 1

    def group(name: str, predicate) -> dict:
        subset = [row for row in measured if predicate(row)]
        deltas = [row["delta_output"] for row in subset]
        dist: dict[str, int] = {}
        for delta in deltas:
            dist[str(delta)] = dist.get(str(delta), 0) + 1
        return {
            "count": len(subset),
            "mean_delta": round(statistics.mean(deltas), 3) if deltas else None,
            "distribution": dict(sorted(dist.items(), key=lambda i: abs(int(i[0])))),
            "delta_if_eos_counted_mean": (
                round(
                    statistics.mean([row["delta_if_eos_counted"] for row in subset]), 3
                )
                if subset
                else None
            ),
        }

    by_finish = {
        reason: group(reason, lambda row, r=reason: row["finish_reason"] == r)
        for reason in sorted({row["finish_reason"] for row in measured})
    }
    eos_groups = {
        f"{reason}/{'ends_at_eos' if flag else 'no_eos'}": group(
            reason,
            lambda row, r=reason, f=flag: (
                row["finish_reason"] == r and row["ends_at_eos"] is f
            ),
        )
        for reason in by_finish
        for flag in (True, False)
    }
    eos_groups = {name: value for name, value in eos_groups.items() if value["count"]}

    categories = {row["category"] for row in measured}
    coverage = {
        "multi_turn": "multi_turn" in categories,
        "system": "system" in categories,
        "non_english": "non_english" in categories,
        "whitespace": "whitespace" in categories,
        "code": "code" in categories,
        "max_tokens_4096": any(row["max_tokens"] == 4096 for row in measured),
    }
    requests = len(measured)
    within = sum(1 for delta in output_deltas if abs(delta) <= GO_BAR_OUTPUT_TOLERANCE)
    rate_within = within / requests if requests else 0.0
    bar_met = (
        requests >= GO_BAR_REQUESTS
        and all(coverage.values())
        and rate_within >= 0.99
        and len(beyond) / requests <= GO_BAR_MAX_RATE_BEYOND_ONE_PERCENT
        if requests
        else False
    )
    return {
        "mode": args.mode,
        "endpoint": args.endpoint,
        "model": args.model,
        "requests_attempted": len(rows),
        "requests_measured": requests,
        "errors": [row for row in rows if "error" in row],
        "prompt": {
            "exact": sum(1 for delta in prompt_deltas if delta == 0),
            "mean_delta": round(statistics.mean(prompt_deltas), 3)
            if prompt_deltas
            else None,
            "max_abs_delta": max((abs(d) for d in prompt_deltas), default=None),
        },
        "output": {
            "within_tolerance": within,
            "rate_within_tolerance": round(rate_within, 4),
            "beyond_tolerance_and_one_percent": len(beyond),
            "mean_delta": round(statistics.mean(output_deltas), 3)
            if output_deltas
            else None,
            "max_abs_delta": max((abs(d) for d in output_deltas), default=None),
            "distribution": dict(
                sorted(distribution.items(), key=lambda item: abs(int(item[0])))
            ),
        },
        "latency_seconds": {
            "median": round(statistics.median(latencies), 3) if latencies else None,
            "p95": (
                round(sorted(latencies)[int(len(latencies) * 0.95) - 1], 3)
                if latencies
                else None
            ),
        },
        "output_by_finish_reason": by_finish,
        "output_by_finish_reason_and_eos": eos_groups,
        "coverage": coverage,
        "go_bar": {
            "min_requests": GO_BAR_REQUESTS,
            "output_tolerance_tokens": GO_BAR_OUTPUT_TOLERANCE,
            "max_rate_beyond_one_percent": GO_BAR_MAX_RATE_BEYOND_ONE_PERCENT,
            "met": bar_met,
            "verdict": (
                "GO"
                if bar_met
                else "INSUFFICIENT SAMPLE — do not read this as go/no-go"
                if requests < GO_BAR_REQUESTS
                else "NO-GO on the stated bar"
            ),
        },
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("ollama", "openai"), default="ollama")
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--tokenizer", required=True, help="path to tokenizer.json")
    parser.add_argument("--api-key", default="", help="bearer token (openai mode)")
    parser.add_argument("--limit", type=int, default=0, help="first N corpus cases")
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="repeat each non-4096 case N times to grow the sample (the 4096-token "
        "case runs once, because it costs minutes per call on a small CPU model)",
    )
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--output", help="write the JSON report here")
    args = parser.parse_args()

    report = asyncio.run(run(args))
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    summary = {
        "requests_measured": report["requests_measured"],
        "prompt": report["prompt"],
        "output": report["output"],
        "output_by_finish_reason": report["output_by_finish_reason"],
        "output_by_finish_reason_and_eos": report["output_by_finish_reason_and_eos"],
        "coverage": report["coverage"],
        "go_bar": report["go_bar"],
        "latency_seconds": report["latency_seconds"],
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
