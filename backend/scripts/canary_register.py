#!/usr/bin/env python3
"""Load the private canary bank into the registry (C10/C-PRIV).

Two modes, both operating on the private bank path outside the repository
(``TCDN_AI_CANARY_BANK_FILE`` or ``--bank-file``; default
``<repo-parent>/.tcdn-canary/canary_bank.json``):

``--load`` (default)
    Validate the bank file, register its probes, record every accepted output
    hash under its trusted-engine sources, and retire the probes the file no
    longer contains. Prints counts only.

``--generate``
    Build a fresh parametric bank from a secret seed, ask two independent
    trusted engines every probe at temperature 0, require each answer to equal
    the *locally derived* answer (the kinds are documented in
    ``app/ai/canaries.py``), and write the resulting bank file. The seed and the
    prompts are never printed.

The prompts and hashes never enter the repository: the file path is gitignored
and refused by ``backend/scripts/secret_scan.sh``.

Usage::

    export TCDN_AI_CANARY_BANK_FILE=../.tcdn-canary/canary_bank.json
    python scripts/canary_register.py --generate --model qwen2.5:0.5b \\
        --seed-file ../.tcdn-canary/seed --count 40 \\
        --engine http://127.0.0.1:11434 --engine http://127.0.0.1:11435
    python scripts/canary_register.py --load

The database URL comes from ``--database-url`` or ``TEST_POSTGRES_URL``; it is
never printed. Nothing here reads or writes a customer prompt.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import asyncpg
import httpx

from app.ai.canaries import ParametricProbe, generate_parametric_probes
from app.ai.canary_bank import (
    BANK_PATH_ENV,
    ensure_outside_repository,
    install_from_path,
    parse_bank,
    private_bank_path,
)
from app.ai.store import PostgresStore


async def _ask(
    client: httpx.AsyncClient, base_url: str, model: str, probe: ParametricProbe
) -> str:
    response = await client.post(
        f"{base_url.rstrip('/')}/api/chat",
        json={
            "model": model,
            "messages": list(probe.messages),
            "stream": False,
            "options": {
                "temperature": 0,
                "top_p": 1,
                "num_predict": probe.max_tokens,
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


def _read_seed(path: Path) -> str:
    seed_path = ensure_outside_repository(path)
    if not seed_path.is_file():
        raise SystemExit("the canary seed file is missing")
    seed = seed_path.read_text(encoding="utf-8").strip()
    if len(seed) < 16:
        raise SystemExit("the canary seed must be at least 16 characters")
    return seed


async def _generate(args: argparse.Namespace) -> int:
    engines = list(dict.fromkeys(args.engine))
    if not engines and not args.offline:
        raise SystemExit("--generate needs at least one --engine (or --offline)")
    if len(engines) < 2 and not args.offline:
        print(
            "warning: fewer than two --engine values; probes will stay "
            "single_source and can never penalise a node",
            file=sys.stderr,
        )
    seed = os.environ.get("TCDN_AI_CANARY_SEED")
    if not seed:
        if not args.seed_file:
            raise SystemExit("--generate needs --seed-file or TCDN_AI_CANARY_SEED")
        seed = _read_seed(Path(args.seed_file))
    probes = generate_parametric_probes(seed, args.count)
    accepted: dict[str, dict[str, list[str]]] = {}
    if args.offline:
        # Measurement/staging only: the parametric answer is derivable, but the
        # registry still requires two independent engines before a probe may
        # penalise anyone. These probes load as single_source and cannot punish.
        print(
            "warning: --offline records one local source per probe; they load "
            "single_source and can never penalise a node",
            file=sys.stderr,
        )
        for probe in probes:
            digest = hashlib.sha256(probe.expected_output.encode()).hexdigest()
            accepted[probe.probe_id] = {digest: ["derived-local"]}
    else:
        async with httpx.AsyncClient(timeout=120.0) as client:
            for probe in probes:
                outcomes: dict[str, list[str]] = {}
                for engine in engines:
                    text = await _ask(client, engine, args.model, probe)
                    if text.strip() != probe.expected_output.strip():
                        raise SystemExit(
                            f"probe {probe.probe_id}: engine {engine} disagreed "
                            "with the derived expected output"
                        )
                    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    outcomes.setdefault(digest, []).append(engine)
                accepted[probe.probe_id] = outcomes
    document = {
        "model_id": args.model,
        "probes": [
            {
                "probe_id": probe.probe_id,
                "messages": [dict(message) for message in probe.messages],
                "max_tokens": probe.max_tokens,
                "accepted": accepted[probe.probe_id],
            }
            for probe in probes
        ],
    }
    bank = parse_bank(document)
    bank_path = ensure_outside_repository(
        Path(args.bank_file) if args.bank_file else private_bank_path()
    )
    bank_path.parent.mkdir(parents=True, exist_ok=True)
    bank_path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    os.chmod(bank_path, 0o600)
    confirmed = sum(
        1
        for probe in bank.probes
        if any(len(sources) >= 2 for sources in probe.accepted.values())
    )
    print(
        f"model={args.model} generated={len(bank.probes)} confirmed={confirmed} "
        f"path={bank_path.name} (contents not printed)"
    )
    return 0


async def _load(args: argparse.Namespace) -> int:
    dsn = args.database_url or os.environ.get("TEST_POSTGRES_URL")
    if not dsn:
        raise SystemExit("--database-url or TEST_POSTGRES_URL is required")
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    try:
        from app.ai.config import AISettings

        settings = AISettings(
            environment="development", api_key_pepper="canary-register-script"
        )
        coordinator_store = PostgresStore(pool, settings)
        await coordinator_store.init()
        from app.ai.keyring import KeyRing
        from app.ai.service import Coordinator

        coordinator = Coordinator(
            store=coordinator_store,
            keyring=KeyRing.generate("canary-register"),
            settings=settings,
        )
        result = await install_from_path(
            coordinator,
            Path(args.bank_file) if args.bank_file else None,
            retire_missing=not args.no_retire,
        )
        print(
            f"model={result['model_id']} loaded={result['loaded']} "
            f"confirmed={result['confirmed']} retired={result['retired']} "
            f"live={result['total_registered']}"
        )
        return 0
    finally:
        await pool.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--load", action="store_true", help="load the bank (default)")
    parser.add_argument("--generate", action="store_true", help="generate a bank")
    parser.add_argument("--model", default=None)
    parser.add_argument("--engine", action="append", default=[])
    parser.add_argument("--seed-file", default=None)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="derive answers locally (single_source; measurement/staging only)",
    )
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--bank-file", default=None, help=f"default: ${BANK_PATH_ENV}")
    parser.add_argument("--database-url", default=None)
    parser.add_argument(
        "--no-retire",
        action="store_true",
        help="do not retire registry probes missing from the loaded file",
    )
    args = parser.parse_args()
    if args.generate:
        if not args.model:
            raise SystemExit("--generate needs --model")
        return asyncio.run(_generate(args))
    if not args.model:
        # The model is read from the file itself; --model stays optional here.
        pass
    return asyncio.run(_load(args))


if __name__ == "__main__":
    raise SystemExit(main())
