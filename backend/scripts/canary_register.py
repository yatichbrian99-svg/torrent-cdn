#!/usr/bin/env python3
"""Register known-answer canary ground truth from independent trusted engines.

C8/V2b: a canary probe can penalise a node only when its accepted output hash
was produced by **two independent** engine instances. This script asks each
configured engine every probe at temperature 0 and records the hash under that
engine's URL as its source. One engine leaves the probe ``single_source`` and it
will never penalise anyone; two distinct engines confirm it.

Usage::

    python scripts/canary_register.py --model qwen2.5:0.5b \\
        --engine http://127.0.0.1:11434 --engine http://127.0.0.1:11435

The database URL comes from ``--database-url`` or ``TEST_POSTGRES_URL``; it is
never printed. Nothing here reads or writes a customer prompt.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import asyncpg
import httpx

from app.ai.canaries import CANARY_PROBES, CanaryProbeSpec
from app.ai.store import CanaryProbeRecord, PostgresStore


async def _ask(
    client: httpx.AsyncClient, base_url: str, model: str, spec: CanaryProbeSpec
) -> str:
    response = await client.post(
        f"{base_url.rstrip('/')}/api/chat",
        json={
            "model": model,
            "messages": list(spec.messages),
            "stream": False,
            "options": {
                "temperature": 0,
                "top_p": 1,
                "num_predict": spec.max_tokens,
            },
        },
    )
    response.raise_for_status()
    body = response.json()
    message = body.get("message") or {}
    text = message.get("content")
    if not isinstance(text, str):
        raise SystemExit(f"engine {base_url} returned no message content")
    return text


async def _run(args: argparse.Namespace) -> int:
    dsn = args.database_url or os.environ.get("TEST_POSTGRES_URL")
    if not dsn:
        raise SystemExit("--database-url or TEST_POSTGRES_URL is required")
    engines = list(dict.fromkeys(args.engine))
    if len(engines) < 2:
        print(
            "warning: fewer than two --engine values; probes will stay "
            "single_source and can never penalise a node",
            file=sys.stderr,
        )
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    try:
        from app.ai.config import AISettings

        settings = AISettings(
            environment="development", api_key_pepper="canary-register-script"
        )
        store = PostgresStore(pool, settings)
        await store.init()
        confirmed = 0
        async with httpx.AsyncClient(timeout=120.0) as client:
            for spec in CANARY_PROBES:
                await store.save_canary_probe(
                    CanaryProbeRecord(
                        model_id=args.model,
                        probe_id=spec.probe_id,
                        messages=list(spec.messages),
                        max_tokens=spec.max_tokens,
                        created_at=int(time.time()),
                    )
                )
                for engine in engines:
                    text = await _ask(client, engine, args.model, spec)
                    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    sources = await store.add_canary_observation(
                        args.model, spec.probe_id, digest, engine
                    )
                    print(
                        f"{spec.probe_id} engine={engine} "
                        f"sha256={digest[:16]}… sources={sources}"
                    )
                probe = await store.get_canary_probe(args.model, spec.probe_id)
                if probe is not None and probe.confirmed:
                    confirmed += 1
                print(
                    f"{spec.probe_id} confirmed={bool(probe and probe.confirmed)} "
                    f"sources={probe.sources if probe else 0}"
                )
        print(
            f"model={args.model} probes={len(CANARY_PROBES)} "
            f"confirmed={confirmed} single_source={len(CANARY_PROBES) - confirmed}"
        )
        return 0
    finally:
        await pool.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--engine", action="append", default=[])
    parser.add_argument("--database-url", default=None)
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
