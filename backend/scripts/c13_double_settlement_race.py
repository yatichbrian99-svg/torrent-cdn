"""C13/Y1: two-process settlement races, 200 runs per pair, on real Postgres.

Each pair runs in two OS processes against a fresh temporary database. Both
processes settle the same job with stale snapshots at the same time. The parent
then checks: at most one set of settlement postings per job, posting sum equals
the job total, and one compute payee. It prints ledger_invariants.py per pair.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import multiprocessing as mp
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.environ.setdefault("TCDN_AI_ENVIRONMENT", "development")
os.environ.setdefault("ENABLE_TCDN_AI", "true")
os.environ.setdefault("APP_ENV", "development")

from app.ai.config import AISettings
from app.ai.keyring import KeyRing
from app.ai.receipts import ReceiptPayload
from app.ai.service import Coordinator
from app.ai.store import (
    AI_TABLES_DDL,
    JobRecord,
    PostgresStore,
    Split,
)

PAIRS = (
    "store",
    "receipt_vs_close",
    "deferred_vs_measurement",
    "abort_vs_receipt",
    "sweep_vs_close",
)


def _settings() -> AISettings:
    return AISettings(
        environment="development",
        api_key_pepper="c13-race-not-a-real-secret",
        coordinator_key_file=None,
        gateway_billing_authority=True,
        gateway_measurement_wait_seconds=0.05,
    )


def _dsn(name: str) -> str:
    base = os.environ["TEST_POSTGRES_URL"]
    parts = urlsplit(base)
    return urlunsplit(parts._replace(path=f"/{name}"))


async def _create_db() -> tuple[str, str]:
    name = f"c13_race_{uuid.uuid4().hex[:10]}"
    conn = await asyncpg.connect(_dsn("postgres"))
    try:
        await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()
    return name, _dsn(name)


async def _drop_db(name: str) -> None:
    conn = await asyncpg.connect(_dsn("postgres"))
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await conn.close()


async def _seed_jobs(pair: str, runs: int) -> tuple[str, list[str]]:
    from app.database import USERS_TABLE_DDL

    pool = await asyncpg.create_pool(os.environ["C13_RACE_DSN"], min_size=2, max_size=4)
    async with pool.acquire() as conn:
        await conn.execute(USERS_TABLE_DDL)
        await conn.execute(AI_TABLES_DDL)
        await conn.execute(
            """INSERT INTO ai_nodes (node_id, identity_public_key, identity_key_id,
                   session_public_key, models)
               VALUES ('node-c13','pub','kid','sess', ARRAY['llama-3.1-8b-instruct'])"""
        )
    account_id = str(uuid.uuid4())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO users (id, email, password_hash, verified, is_admin)
               VALUES ($1, $2, 'x', TRUE, FALSE)""",
            uuid.UUID(account_id),
            f"race-{account_id}@example.test",
        )
        await conn.execute(
            "INSERT INTO ai_accounts (account_id) VALUES ($1)", uuid.UUID(account_id)
        )
        await conn.execute(
            """INSERT INTO ai_ledger_entries (debit_account, credit_account,
                   amount_micro, idempotency_key, kind, created_at)
               VALUES ('test:race', $1, 100000000, $2, 'purchase', $3)""",
            f"account:{account_id}:credits",
            f"c13-race-credit:{account_id}",
            int(time.time()),
        )
    job_ids = []
    for index in range(runs):
        job_id = f"race-{uuid.uuid4().hex[:24]}"
        job = JobRecord(
            job_id=job_id,
            account_id=account_id,
            node_id="node-c13",
            model="llama-3.1-8b-instruct",
            manifest_hash="a" * 64,
            status="placed",
            tier="standard",
            confidentiality="none",
            max_tokens=32,
            max_price_micro=1000,
            prompt_tokens_estimate=40,
            hold_micro=500,
            ticket_hash="b" * 64,
            price_effective_from=0,
            split=Split(),
            input_micro_per_mtok=3_000_000,
            output_micro_per_mtok=6_000_000,
            via_gateway=True,
        )
        await PostgresStore(pool, _settings()).create_job(job)
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO ai_holds (job_id, account_id, amount_micro) VALUES ($1,$2,$3)",
                job_id,
                uuid.UUID(account_id),
                job.hold_micro,
            )
            if pair in (
                "receipt_vs_close",
                "deferred_vs_measurement",
                "abort_vs_receipt",
                "sweep_vs_close",
            ):
                payload = {
                    "job_id": job_id,
                    "node_id": job.node_id,
                    "account_id": account_id,
                    "model": job.model,
                    "manifest_hash": job.manifest_hash,
                    "input_tokens": 40,
                    "output_tokens": 8,
                    "output_sha256": hashlib.sha256(b"c13-output").hexdigest(),
                    "started_at": int(time.time()) - 2,
                    "finished_at": int(time.time()) - 1,
                }
                await conn.execute(
                    """INSERT INTO ai_receipts (job_id, kind, node_id, body)
                       VALUES ($1, 'worker', $2, $3::jsonb)""",
                    job_id,
                    job.node_id,
                    json.dumps({"payload": payload}),
                )
            if pair == "deferred_vs_measurement":
                await conn.execute(
                    """INSERT INTO ai_receipts (job_id, kind, node_id, body)
                       VALUES ($1, 'gateway', $2, $3::jsonb)""",
                    job_id,
                    job.node_id,
                    json.dumps(
                        {
                            "job_id": job_id,
                            "prompt_tokens": 40,
                            "completion_tokens": 8,
                            "token_frames": 8,
                            "output_sha256": "e" * 64,
                            "measured_at": 1,
                        }
                    ),
                )
            if pair == "sweep_vs_close":
                await conn.execute(
                    "UPDATE ai_jobs SET created_at = NOW() - interval '950 seconds' WHERE job_id = $1",
                    job_id,
                )
        job_ids.append(job_id)
    await pool.close()
    return account_id, job_ids


async def _worker(
    pair: str, side: int, account_id: str, job_ids: list[str], barrier
) -> dict:
    settings = _settings()
    pool = await asyncpg.create_pool(os.environ["C13_RACE_DSN"], min_size=2, max_size=4)
    store = PostgresStore(pool, settings)
    keyring = KeyRing.generate("c13-race")

    class _BeforeMeasurement(PostgresStore):
        async def get_gateway_measurement(self, job_id: str):
            return None

    coordinator = Coordinator(
        store=_BeforeMeasurement(pool, settings)
        if (pair == "deferred_vs_measurement" and side == 0)
        else store,
        keyring=keyring,
        settings=settings,
    )
    errors = 0
    for job_id in job_ids:
        job = await store.get_job(job_id)
        assert job is not None
        receipt_doc = await store.get_receipt(job_id)
        receipt = ReceiptPayload(**receipt_doc["payload"]) if receipt_doc else None
        barrier.wait(timeout=60)
        try:
            if pair == "store":
                await store.settle_job(
                    copy.deepcopy(job),
                    input_tokens=40,
                    output_tokens=0 if side == 0 else 8,
                    total_micro=120 if side == 0 else 168,
                    dispute_reason=None,
                )
            elif pair == "receipt_vs_close" or pair == "deferred_vs_measurement":
                assert receipt is not None
                await coordinator._reconcile_and_settle(
                    copy.deepcopy(job), receipt, allow_wait=False
                )
            elif pair == "abort_vs_receipt":
                assert receipt is not None
                if side == 0:
                    await coordinator._reconcile_and_settle(
                        copy.deepcopy(job), receipt, allow_wait=False
                    )
                else:
                    payload = receipt.model_dump()
                    payload["output_tokens"] = 4
                    payload["output_sha256"] = hashlib.sha256(b"c13-abort").hexdigest()
                    abort = ReceiptPayload(**payload)
                    await coordinator._reconcile_and_settle(
                        copy.deepcopy(job), abort, allow_wait=False
                    )
            elif pair == "sweep_vs_close":
                if side == 0:
                    await coordinator.expire_stale_jobs()
                else:
                    assert receipt is not None
                    await coordinator._reconcile_and_settle(
                        copy.deepcopy(job), receipt, allow_wait=False
                    )
        except Exception as exc:
            errors += 1
            print(
                f"worker error pair={pair} side={side} job={job_id}: {type(exc).__name__}: {exc}",
                flush=True,
            )
    await pool.close()
    return {"errors": errors}


async def _verify(pair: str, job_ids: list[str]) -> dict:
    pool = await asyncpg.create_pool(os.environ["C13_RACE_DSN"], min_size=1, max_size=2)
    rows = await pool.fetch(
        "SELECT job_id, status, total_micro FROM ai_jobs WHERE job_id = ANY($1::text[])",
        job_ids,
    )
    by_id = {row["job_id"]: row for row in rows}
    legs = await pool.fetch(
        """SELECT job_id, kind, amount_micro, credit_account
           FROM ai_ledger_entries
           WHERE job_id = ANY($1::text[])
             AND kind IN ('job_compute','job_seeder','job_platform')""",
        job_ids,
    )
    await pool.close()
    double_postings = 0
    mismatch = 0
    multipayee = 0
    max_legs = 0
    for job_id in job_ids:
        job_legs = [leg for leg in legs if leg["job_id"] == job_id]
        max_legs = max(max_legs, len(job_legs))
        kinds = [leg["kind"] for leg in job_legs]
        if len(kinds) != len(set(kinds)):
            double_postings += 1
        if job_legs:
            total = sum(int(leg["amount_micro"]) for leg in job_legs)
            if total != int(by_id[job_id]["total_micro"]):
                mismatch += 1
            compute = [leg for leg in job_legs if leg["kind"] == "job_compute"]
            if len({leg["credit_account"] for leg in compute}) > 1:
                multipayee += 1
    ledger = subprocess.run(  # noqa: ASYNC221
        [  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
            sys.executable,
            "scripts/ledger_invariants.py",
            "--database-url",
            os.environ["C13_RACE_DSN"],
        ],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=False,
    )
    print(f"\n=== pair {pair}: {len(job_ids)} runs ===")
    print(
        f"double_postings={double_postings} totals_mismatch={mismatch} "
        f"jobs_paid_to_more_than_one_worker={multipayee} max_legs={max_legs}"
    )
    print(ledger.stdout.strip())
    return {
        "runs": len(job_ids),
        "double_postings": double_postings,
        "totals_mismatch": mismatch,
        "jobs_paid_to_more_than_one_worker": multipayee,
        "max_legs": max_legs,
        "ledger_ok": ledger.returncode == 0,
        "ledger_output": ledger.stdout.strip().splitlines()[-3:],
    }


def _run_pair(pair: str, runs: int) -> dict:
    name, dsn = asyncio.run(_create_db())
    os.environ["C13_RACE_DSN"] = dsn
    try:
        account_id, job_ids = asyncio.run(_seed_jobs(pair, runs))
        ctx = mp.get_context("spawn")
        barrier = ctx.Barrier(2)
        out_files = [f"/tmp/c13-race-{uuid.uuid4().hex}-{side}.json" for side in (0, 1)]
        procs = [
            ctx.Process(
                target=_worker_main,
                args=(pair, side, account_id, job_ids, barrier, out_files[side]),
            )
            for side in (0, 1)
        ]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=600)
        worker_results = [json.loads(Path(path).read_text()) for path in out_files]
        verified = asyncio.run(_verify(pair, job_ids))
        verified["worker_errors"] = sum(item["errors"] for item in worker_results)
        return verified
    finally:
        asyncio.run(_drop_db(name))


def _worker_main(pair, side, account_id, job_ids, barrier, out_file):
    result = asyncio.run(_worker(pair, side, account_id, job_ids, barrier))
    Path(out_file).write_text(json.dumps(result))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=200)
    parser.add_argument("--pair", action="append", choices=PAIRS)
    parser.add_argument("--out")
    args = parser.parse_args()
    pairs = args.pair or list(PAIRS)
    report = {}
    for pair in pairs:
        report[pair] = _run_pair(pair, args.runs)
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2))
    return (
        0
        if all(
            item["double_postings"] == 0
            and item["totals_mismatch"] == 0
            and item["jobs_paid_to_more_than_one_worker"] == 0
            and item["ledger_ok"]
            and item["worker_errors"] == 0
            for item in report.values()
        )
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
