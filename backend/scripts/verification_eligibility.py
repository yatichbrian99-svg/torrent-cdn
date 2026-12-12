"""C6b/Part 3: what share of a realistic request mix can be verified at all?

Only a deterministic request (``temperature == 0``) is sample-eligible, and the
gateway refuses ``seed``. This probe runs the real request parser over a
realistic mix and reports, per shape, whether the gateway accepts it and
whether the verification gate would consider it. Nothing is sent to a worker.

    .venv/bin/python scripts/verification_eligibility.py

The output is JSON plus one summary line; every number comes from the parser
in ``app.ai.gateway``, so the eligibility rule in the report cannot drift from
the one in production.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

#: A realistic mix: most traffic is creative or unopinionated chat (the gateway
#: defaults temperature to 1.0), a slice of extraction/classification work pins
#: temperature 0, and some of that also tries a seed.
MIX = [
    ("creative", {"temperature": 1.0, "presence_penalty": 0.2, "top_p": 0.95}),
    ("unopinionated", {"temperature": 0.8}),
    ("gateway_default", {}),
    ("extraction_temp0", {"temperature": 0}),
    ("classification_temp0", {"temperature": 0.0}),
    ("seeded_temp0", {"temperature": 0, "seed": 42}),
]
COUNTS = {
    "creative": 40,
    "unopinionated": 20,
    "gateway_default": 25,
    "extraction_temp0": 10,
    "classification_temp0": 3,
    "seeded_temp0": 2,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sample-pct", type=int, default=None)
    args = parser.parse_args(argv)

    from app.ai.config import get_ai_settings
    from app.ai.errors import AIError
    from app.ai.gateway import parse_chat_request

    settings = get_ai_settings()
    sample_pct = (
        args.sample_pct
        if args.sample_pct is not None
        else int(settings.verification_sample_pct)
    )
    rows = []
    total = 0
    eligible = 0
    for name, extra in MIX:
        body = {
            "model": "probe-model",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 8,
            "stream": True,
            **extra,
        }
        verdict: dict[str, object] = {"shape": name, "count": COUNTS[name]}
        try:
            parsed = parse_chat_request(body, settings)
            verdict["accepted"] = True
            verdict["temperature"] = parsed.temperature
            verdict["deterministic"] = parsed.temperature == 0.0
        except AIError as exc:
            verdict["accepted"] = False
            verdict["code"] = exc.code
            verdict["deterministic"] = False
        total += COUNTS[name]
        if verdict["deterministic"]:
            eligible += COUNTS[name]
        rows.append(verdict)

    report = {
        "requests": total,
        "deterministic_eligible": eligible,
        "eligible_fraction": round(eligible / total, 4),
        "sample_pct": sample_pct,
        "sampled_fraction_of_all_requests": round(
            (eligible / total) * (sample_pct / 100), 4
        ),
        "shapes": rows,
    }
    print(json.dumps(report, indent=1))
    print(
        f"eligibility probe: {eligible}/{total} requests deterministic "
        f"({report['eligible_fraction']:.2%}), sample {sample_pct}% -> "
        f"{report['sampled_fraction_of_all_requests']:.2%} of all requests "
        f"get a comparison attempt"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
