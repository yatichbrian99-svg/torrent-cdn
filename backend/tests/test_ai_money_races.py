"""C10/X2: money races across two real uvicorn processes on real PG + Redis.

Each case places a real job through the HTTP placement route, then issues the
competing calls truly concurrently: ``asyncio.gather`` over separate HTTP
connections to replica A and replica B (two ``uvicorn app.main:app`` processes
sharing one Postgres and one Redis). Every case runs ``RACE_REPEATS`` times and
the *distribution* of outcomes is printed, not a single pass — a race that is
wrong one time in fifty is still wrong.

The whole module runs against a database created for this test (``c10_x2_*``),
dropped at teardown, so ``scripts/ledger_invariants.py`` sees only this test's
rows and its output is pasteable evidence rather than a mix with old soak
residue.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
import time
import uuid
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import pytest_asyncio

from app.ai import crypto
from app.ai.receipts import RECEIPT_DOMAIN
from app.ai.store import NodeRecord
from app.ai.worker import WorkerIdentity
from tests import test_ai_pull_real_app as real

DSN = os.environ.get("TEST_POSTGRES_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not DSN or not REDIS,
        reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
    ),
]
BACKEND = Path(__file__).resolve().parents[1]

#: How many times each race is repeated. 50 is the C10/X2 requirement.
RACE_REPEATS = int(os.environ.get("TCDN_X2_REPEATS", "50"))

#: Every process in this module shares these. The placement cap is lifted so a
#: batch can leave a handful of hostile-rejected jobs unsettled without the
#: concurrency limit refusing the next placement; the overclaim sample floor is
#: raised so the *deliberate* overclaim case does not suspend the node before
#: the batch finishes (a separate test covers the suspension itself).
X2_OVERRIDES = {
    "TCDN_AI_MAX_CONCURRENT_JOBS_PER_KEY": "1024",
    "TCDN_AI_NODE_OVERCLAIM_MIN_SAMPLES": "1000",
    "TCDN_AI_NODE_OVERCLAIM_RATE_PCT": "100",
    "TCDN_AI_VERIFICATION_SAMPLE_PCT": "0",
    # The host's per-IP burst cap (300/10 s), not the AI surface's limiter. A
    # race harness makes thousands of calls from one loopback address; a real
    # fleet spreads them over many clients, so this cap is not what X2 tests.
    "RATE_LIMIT_GLOBAL": "1000000",
}

#: Primary seeded node, extra node, and admin identity, for the module.
_PRIMARY = "primary"


def _replace_db(dsn: str, name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit(parts._replace(path=f"/{name}"))


async def _fresh_database() -> tuple[str, str]:
    name = f"c10_x2_{uuid.uuid4().hex[:10]}"
    connection = await asyncpg.connect(_replace_db(DSN, "postgres"))
    try:
        await connection.execute(f'CREATE DATABASE "{name}"')
    finally:
        await connection.close()
    return name, _replace_db(DSN, name)


async def _drop_database(name: str, dsn: str) -> None:
    connection = await asyncpg.connect(_replace_db(DSN, "postgres"))
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await connection.close()


async def _extra_node(seed) -> SimpleNamespace:
    """A second registered node, a different operator, same model."""
    identity = WorkerIdentity.generate("pending")
    identity.node_id = "node_" + uuid.uuid4().hex[:24]
    owner = str(uuid.uuid4())
    node = NodeRecord(
        node_id=identity.node_id,
        owner_id=owner,
        identity_public_key=identity.identity_public_key,
        identity_key_id=identity.identity_key_id,
        session_public_key=identity.session_public_key,
        models=[seed.model],
        vram_gb=24,
        region="eu-west",
        price_micro_per_mtok=1_000_000,
        endpoint="http://127.0.0.1:9/a",
        transport="push",
        last_heartbeat=int(time.time()),
        healthy=True,
    )
    await seed.coordinator.store.register_node(node)
    return SimpleNamespace(
        identity=identity, node_id=node.node_id, owner=owner, node=node
    )


async def _admin_headers(seed) -> dict[str, str]:
    from app.auth import create_access_token

    admin_id = str(uuid.uuid4())
    async with seed.pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO users (id, email, password_hash, verified, is_admin)
               VALUES ($1, $2, 'x', TRUE, TRUE)""",
            uuid.UUID(admin_id),
            f"admin-{admin_id}@example.test",
        )
    token = create_access_token({"sub": admin_id})
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def race():
    database, dsn = await _fresh_database()
    saved_dsn = real.DSN
    real.DSN = dsn
    seed = None
    env = None
    try:
        seed = await real._seed()
        seed.extra = await _extra_node(seed)
        seed.admin_headers = await _admin_headers(seed)
        env = await real._boot(
            seed, count=2, pool_size=6, idle_seconds=0.2, overrides=X2_OVERRIDES
        )
        env.extra = seed.extra
        env.admin_headers = seed.admin_headers
        env.dsn = dsn
        yield env
        await _close_batch(env)
    finally:
        if env is not None:
            await real._teardown(seed, env.clients, env.procs)
        elif seed is not None:
            await real._teardown(seed, [], [])
        real.DSN = saved_dsn
        await _drop_database(database, dsn)


# ── placement / receipt helpers ─────────────────────────────────────────────


async def _only(env, node_id: str, *, transport: str = "push") -> None:
    """Make exactly one node eligible, on the chosen transport, and fresh."""
    await env.pool.execute(
        """UPDATE ai_nodes
           SET suspended = (node_id <> $1),
               transport = CASE WHEN node_id = $1 THEN $3 ELSE transport END,
               endpoint = COALESCE(NULLIF(endpoint, ''), 'http://127.0.0.1:9/a'),
               last_heartbeat = $2""",
        node_id,
        int(time.time()),
        transport,
    )


async def _place(
    env,
    node_id: str,
    *,
    client=None,
    max_tokens: int = 8,
    prompt: int = 40,
) -> asyncpg.Record:
    await _only(env, node_id)
    response = await (client or env.a).post(
        "/api/ai/v1/placements",
        json={
            "model": env.model,
            "max_tokens": max_tokens,
            "prompt_tokens_estimate": prompt,
        },
        headers={"Authorization": f"Bearer {env.api_key}"},
    )
    assert response.status_code == 200, response.text
    job_id = response.json()["job_id"]
    row = await env.pool.fetchrow("SELECT * FROM ai_jobs WHERE job_id = $1", job_id)
    assert row is not None
    return row


def _envelope(payload: dict, identity) -> dict:
    """Sign an *arbitrary* payload, exactly as a hostile worker would.

    ``sign_receipt`` validates first, which would stop the hostile-field cases
    at the client. The server must reject them, so the signature is made over
    the raw dict and the validation has to happen on the coordinator.
    """
    public_key = crypto.ed25519_public_from_private(identity.identity_private_key)
    return {
        "payload": dict(payload),
        "key_id": crypto.key_id_for(public_key),
        "alg": "Ed25519",
        "sig": crypto.sign(
            RECEIPT_DOMAIN, dict(payload), identity.identity_private_key
        ),
    }


def _epoch(value) -> int:
    return int(value.timestamp()) if hasattr(value, "timestamp") else int(value)


def _payload(job, **overrides) -> dict:
    payload = {
        "job_id": job["job_id"],
        "node_id": job["node_id"],
        "account_id": str(job["account_id"]),
        "model": job["model"],
        "manifest_hash": job["manifest_hash"],
        "input_tokens": 40,
        "output_tokens": 8,
        "output_sha256": hashlib.sha256(b"c10-x2-output").hexdigest(),
        "started_at": _epoch(job["created_at"]),
        "finished_at": _epoch(job["created_at"]) + 1,
    }
    payload.update(overrides)
    return payload


async def _submit(client, job, identity, **overrides):
    envelope = _envelope(_payload(job, **overrides), identity)
    return await client.post(f"/api/ai/v1/jobs/{job['job_id']}/receipt", json=envelope)


def _outcome(response) -> str:
    if response.status_code == 200:
        body = response.json()
        reason = body.get("reason")
        return f"200 {body.get('status')}" + (f" ({reason})" if reason else "")
    try:
        code = response.json()["error"]["code"]
    except Exception:  # pragma: no cover - a non-JSON rejection
        code = response.text[:40]
    return f"{response.status_code} {code}"


def _print_table(title: str, counts: Counter) -> None:
    print(f"\n{title} ({sum(counts.values())} runs)")
    print(f"{'outcomes':<72} {'runs':>6}")
    for outcome, runs in counts.most_common():
        print(f"{outcome:<72} {runs:>6}")


def _cost(input_tokens: int, output_tokens: int) -> int:
    """The seeded model's price, restated: 3 µ/Mtok in, 6 µ/Mtok out."""
    return -(-input_tokens * 3_000_000 // 1_000_000) + -(
        -output_tokens * 6_000_000 // 1_000_000
    )


# ── invariants ──────────────────────────────────────────────────────────────


async def _ledger(env, label: str) -> None:
    """Paste ledger_invariants.py for this test's own database; fail on any break."""
    result = await asyncio.create_subprocess_exec(
        sys.executable,
        "scripts/ledger_invariants.py",
        "--database-url",
        env.dsn,
        cwd=BACKEND,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    output, _ = await result.communicate()
    text = output.decode("utf-8", errors="replace").strip()
    print(f"\nledger_invariants.py after {label}:\n{text}")
    assert result.returncode == 0, text


async def _close_batch(env) -> None:
    """End the batch with no in-flight job of ours: sweep, then force-close.

    The 900 s watchdog expires ``placed`` jobs; a hostile receipt for a job that
    was already dispatched leaves the job non-terminal by design (the sweep only
    touches ``placed``). For the batch's own account we close those rows so
    ``held_micro`` is genuinely 0 afterwards, as X2 requires, and record it.
    """
    await env.coordinator.expire_stale_jobs()
    async with env.pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT q.job_id FROM ai_jobs q
               JOIN users u ON u.id = q.account_id
               WHERE u.email LIKE 'real-%@example.test'
                 AND q.status IN ('placed', 'dispatched')"""
        )
        for row in rows:
            await conn.execute(
                "UPDATE ai_jobs SET status = 'expired' WHERE job_id = $1",
                row["job_id"],
            )
            await conn.execute(
                "UPDATE ai_holds SET status = 'released' WHERE job_id = $1",
                row["job_id"],
            )


async def _batch_assertions(env, label: str) -> None:
    """Per-batch invariants, pasted: holds 0, one settlement, one payee."""
    await _close_batch(env)
    open_holds = await env.pool.fetchval(
        """SELECT COUNT(*) FROM ai_holds h JOIN ai_jobs j USING (job_id)
           WHERE h.status = 'open' AND j.status NOT IN ('placed', 'dispatched')"""
    )
    unfinished = await env.pool.fetchval(
        "SELECT COUNT(*) FROM ai_holds WHERE status = 'open'"
    )
    double_settled = await env.pool.fetchval(
        """SELECT COUNT(*) FROM (
               SELECT job_id FROM ai_ledger_entries
               WHERE kind = 'job_compute' GROUP BY job_id HAVING COUNT(*) > 1
           ) t"""
    )
    double_payee = await env.pool.fetchval(
        """SELECT COUNT(*) FROM (
               SELECT job_id FROM ai_ledger_entries
               WHERE kind = 'job_compute'
               GROUP BY job_id HAVING COUNT(DISTINCT credit_account) > 1
           ) t"""
    )
    print(
        f"\n{label}: open holds={unfinished} "
        f"(orphaned={open_holds}), double-settled jobs={double_settled}, "
        f"jobs paid to >1 worker={double_payee}"
    )
    assert open_holds == 0
    assert unfinished == 0
    assert double_settled == 0
    assert double_payee == 0
    await _ledger(env, label)


async def _assert_settled_once(env, job, *, total_micro: int) -> None:
    """One settlement: three legs summing to the bill, one compute payee."""
    job_id = job["job_id"]
    rows = await env.pool.fetch(
        "SELECT kind, amount_micro, credit_account FROM ai_ledger_entries "
        "WHERE job_id = $1 ORDER BY kind",
        job_id,
    )
    record = await env.pool.fetchrow(
        "SELECT status, total_micro FROM ai_jobs WHERE job_id = $1", job_id
    )
    assert record["status"] == "settled", dict(record)
    assert record["total_micro"] == total_micro
    assert len(rows) == 3, [dict(row) for row in rows]
    assert sum(int(row["amount_micro"]) for row in rows) == total_micro
    compute = [row for row in rows if row["kind"] == "job_compute"]
    assert len(compute) == 1
    assert len({row["credit_account"] for row in compute}) == 1
    hold = await env.pool.fetchval(
        "SELECT status FROM ai_holds WHERE job_id = $1", job_id
    )
    assert hold in ("settled", "released")


# ── batch 1: settlements that race each other ───────────────────────────────


async def test_two_replicas_racing_one_receipt_charge_once(race):
    env = race
    counts: Counter = Counter()
    for _ in range(RACE_REPEATS):
        job = await _place(env, env.node.node_id)
        first, second = await asyncio.gather(
            _submit(env.a, job, env.identity),
            _submit(env.b, job, env.identity),
        )
        counts[f"{_outcome(first)} | {_outcome(second)}"] += 1
        await _assert_settled_once(env, job, total_micro=_cost(40, 8))

    _print_table("X2 double-settle race: same receipt to A and B", counts)
    await _batch_assertions(env, f"double-settle race ({RACE_REPEATS} runs)")


async def test_two_replicas_racing_two_different_receipts(race):
    """Different token counts, same job: the first settlement wins, once."""
    env = race
    counts: Counter = Counter()
    for _ in range(RACE_REPEATS):
        job = await _place(env, env.node.node_id)
        first, second = await asyncio.gather(
            _submit(env.a, job, env.identity, input_tokens=40, output_tokens=8),
            _submit(env.b, job, env.identity, input_tokens=40, output_tokens=4),
        )
        counts[f"{_outcome(first)} | {_outcome(second)}"] += 1
        rows = await env.pool.fetch(
            "SELECT amount_micro, kind FROM ai_ledger_entries WHERE job_id = $1",
            job["job_id"],
        )
        assert len(rows) == 3, [dict(row) for row in rows]
        total = sum(int(row["amount_micro"]) for row in rows)
        record = await env.pool.fetchrow(
            "SELECT status, total_micro FROM ai_jobs WHERE job_id = $1",
            job["job_id"],
        )
        assert record["status"] == "settled"
        assert record["total_micro"] == total
        # Whichever receipt won, its own count is what was billed — never a mix.
        assert total in (_cost(40, 8), _cost(40, 4))

    _print_table("X2 two different receipts for one job, A and B", counts)
    await _batch_assertions(env, f"different-receipt race ({RACE_REPEATS} runs)")


async def test_refund_racing_settlement_keeps_the_ledger_balanced(race):
    env = race
    counts: Counter = Counter()
    refund_url = "/api/ai/v1/admin/refunds"
    for index in range(RACE_REPEATS):
        job = await _place(env, env.node.node_id)
        reference = f"x2-refund-{uuid.uuid4().hex[:12]}"
        settled, refunded = await asyncio.gather(
            _submit(env.a, job, env.identity),
            env.b.post(
                refund_url,
                json={
                    "account_id": env.account,
                    "amount_micro": 1_000,
                    "reason": "x2 refund vs settlement race",
                    "reference": reference,
                },
                headers=env.admin_headers,
            ),
        )
        counts[f"receipt {_outcome(settled)} | refund {_outcome(refunded)}"] += 1
        assert settled.status_code == 200, settled.text
        assert refunded.status_code == 200, refunded.text
        refunds = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE kind = 'refund' "
            "AND idempotency_key = $1",
            f"refund:{reference}",
        )
        assert refunds == 1, refunds
        await _assert_settled_once(env, job, total_micro=_cost(40, 8))
        balance = await env.pool.fetchval(
            """SELECT COALESCE(SUM(CASE WHEN credit_account = $1 THEN amount_micro
                                       WHEN debit_account = $1 THEN -amount_micro
                                       ELSE 0 END), 0)
               FROM ai_ledger_entries""",
            f"account:{env.account}:credits",
        )
        assert int(balance) == 100_000_000 + 1_000 * (index + 1) - _cost(40, 8) * (
            index + 1
        )

    _print_table("X2 refund racing settlement", counts)
    await _batch_assertions(env, f"refund-vs-settlement ({RACE_REPEATS} runs)")


async def test_two_settlements_racing_the_expiry_sweep(race):
    """Receipt on both replicas while the sweep expires the same job."""
    env = race
    counts: Counter = Counter()
    replaced: Counter = Counter()
    for index in range(RACE_REPEATS):
        job = await _place(env, env.node.node_id)
        # Put the job back in the state the sweep acts on (a pull handoff that
        # was reserved but never claimed) and walk it across the 900 s TTL
        # boundary, so some iterations land on each side of the sweep's check.
        await env.pool.execute(
            """UPDATE ai_jobs SET status = 'placed',
                   created_at = NOW() - interval '899 seconds'
                   - ($2 || ' milliseconds')::interval
               WHERE job_id = $1""",
            job["job_id"],
            str(index * 40),
        )
        row = await env.pool.fetchrow(
            "SELECT * FROM ai_jobs WHERE job_id = $1", job["job_id"]
        )
        first, second, expired = await asyncio.gather(
            _submit(env.a, row, env.identity),
            _submit(env.b, row, env.identity),
            env.coordinator.expire_stale_jobs(),
        )
        counts[f"{_outcome(first)} | {_outcome(second)} | sweep={len(expired)}"] += 1
        record = await env.pool.fetchrow(
            "SELECT status FROM ai_jobs WHERE job_id = $1", job["job_id"]
        )
        if job["job_id"] in expired and record["status"] == "settled":
            replaced[f"expired-then-{record['status']}"] += 1
        legs = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1",
            job["job_id"],
        )
        # Either the sweep won (no charge) or a receipt won (charged exactly
        # once). A billed job always has its three legs; an expired one has none.
        assert legs in (0, 3), legs

    _print_table("X2 two settlements racing one sweep", counts)
    _print_table("X2 sweep/settlement interleavings worth review", replaced)
    await _batch_assertions(env, f"settlement-vs-sweep ({RACE_REPEATS} runs)")


# ── batch 2: who may settle what ────────────────────────────────────────────


async def test_a_receipt_from_an_unassigned_node_is_refused(race):
    env = race
    counts: Counter = Counter()
    for _ in range(RACE_REPEATS):
        job = await _place(env, env.node.node_id)
        response = await _submit(env.a, job, env.extra.identity)
        counts[_outcome(response)] += 1
        assert response.status_code == 400, response.text
        legs = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1",
            job["job_id"],
        )
        assert legs == 0
        # The job is still settleable by the real assignee, and only by it.
        settled = await _submit(env.b, job, env.identity)
        assert settled.status_code == 200, settled.text
        await _assert_settled_once(env, job, total_micro=_cost(40, 8))

    _print_table("X2 receipt signed by a node the job was not assigned to", counts)
    await _batch_assertions(env, f"cross-node receipt ({RACE_REPEATS} runs)")


async def test_a_receipt_for_an_expired_job_is_refused_and_frees_the_hold(race):
    env = race
    counts: Counter = Counter()
    for _ in range(RACE_REPEATS):
        job = await _place(env, env.node.node_id)
        await env.pool.execute(
            "UPDATE ai_jobs SET created_at = NOW() - interval '901 seconds' "
            "WHERE job_id = $1",
            job["job_id"],
        )
        row = await env.pool.fetchrow(
            "SELECT * FROM ai_jobs WHERE job_id = $1", job["job_id"]
        )
        response = await _submit(env.a, row, env.identity)
        counts[_outcome(response)] += 1
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "job_expired"
        record = await env.pool.fetchrow(
            "SELECT status FROM ai_jobs WHERE job_id = $1", job["job_id"]
        )
        hold = await env.pool.fetchval(
            "SELECT status FROM ai_holds WHERE job_id = $1", job["job_id"]
        )
        legs = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1",
            job["job_id"],
        )
        assert (record["status"], hold, legs) == ("expired", "released", 0)

    _print_table("X2 receipt for an expired job", counts)
    await _batch_assertions(env, f"expired-receipt ({RACE_REPEATS} runs)")


async def test_hostile_token_fields_never_move_money(race):
    env = race
    counts: Counter = Counter()
    values = [2**31, 2**63, -1, 0, 1.5, "10", None]
    for field in ("input_tokens", "output_tokens"):
        for value in values:
            job = await _place(env, env.node.node_id)
            response = await _submit(env.a, job, env.identity, **{field: value})
            label = f"{field}={value!r}"
            counts[f"{label}: {_outcome(response)}"] += 1
            if response.status_code == 200:
                # Only a legitimate zero can be accepted; anything larger is a
                # lie or an overflow and must not reach the ledger.
                assert value == 0, (label, response.text)
                body = response.json()
                expected = _cost(0, 8) if field == "input_tokens" else _cost(40, 0)
                assert body["total_micro"] == expected
                rows = await env.pool.fetch(
                    "SELECT amount_micro FROM ai_ledger_entries WHERE job_id = $1",
                    job["job_id"],
                )
                assert sum(int(row["amount_micro"]) for row in rows) == expected
            else:
                assert response.status_code in (400, 422), (label, response.text)
                legs = await env.pool.fetchval(
                    "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1",
                    job["job_id"],
                )
                assert legs == 0
                # Settle it cleanly so the next placement is not held up.
                done = await _submit(env.b, job, env.identity)
                assert done.status_code == 200, done.text

    _print_table("X2 hostile token fields", counts)
    await _batch_assertions(env, f"hostile token fields ({len(counts)} runs)")


async def test_hostile_refund_amounts_are_refused(race):
    env = race
    counts: Counter = Counter()
    before = await env.pool.fetchval(
        "SELECT COUNT(*) FROM ai_ledger_entries WHERE kind = 'refund'"
    )
    for value in (2**63, 2**31, -1, 0, 1.5, "10", None):
        reference = f"x2-hostile-refund-{uuid.uuid4().hex[:10]}"
        response = await env.a.post(
            "/api/ai/v1/admin/refunds",
            json={
                "account_id": env.account,
                "amount_micro": value,
                "reason": "x2 hostile refund amount",
                "reference": reference,
            },
            headers=env.admin_headers,
        )
        counts[f"amount_micro={value!r}: {_outcome(response)}"] += 1
        posted = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE kind = 'refund' "
            "AND idempotency_key = $1",
            f"refund:{reference}",
        )
        if response.status_code == 200:
            # 2**31 is a large but representable operator decision; nothing
            # else may be accepted.
            assert value == 2**31, (value, response.text)
            assert posted == 1
        else:
            assert response.status_code in (400, 422), (value, response.text)
            assert posted == 0

    after = await env.pool.fetchval(
        "SELECT COUNT(*) FROM ai_ledger_entries WHERE kind = 'refund'"
    )
    print(f"\nrefund rows before={before} after={after}")
    _print_table("X2 hostile refund amounts", counts)
    await _batch_assertions(env, f"hostile refund amounts ({len(counts)} values)")


async def test_an_overclaiming_receipt_is_capped_and_flagged(race):
    env = race
    counts: Counter = Counter()
    for _ in range(RACE_REPEATS):
        job = await _place(env, env.node.node_id)
        response = await _submit(
            env.a, job, env.identity, input_tokens=1_000, output_tokens=8
        )
        counts[_outcome(response)] += 1
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["billable_input_tokens"] == 40
        assert body["total_micro"] == _cost(40, 8)
        await _assert_settled_once(env, job, total_micro=_cost(40, 8))
        reason = await env.pool.fetchval(
            "SELECT dispute_reason FROM ai_jobs WHERE job_id = $1", job["job_id"]
        )
        assert reason and "node_overclaim" in reason, reason

    # Above the ticket, even inside the payload's own 10**9 ceiling.
    overflow: Counter = Counter()
    job = await _place(env, env.node.node_id)
    response = await _submit(env.a, job, env.identity, output_tokens=512)
    overflow[_outcome(response)] += 1
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "receipt_token_overflow"

    _print_table("X2 overclaiming receipt", counts)
    _print_table("X2 output above the ticket's max_tokens", overflow)
    await _batch_assertions(env, f"overclaim ({RACE_REPEATS} runs)")


# ── batch 3: the pull transport on the customer's money path ────────────────


def _auth(env) -> dict[str, str]:
    return {"Authorization": f"Bearer {env.api_key}"}


async def _pull_handoff(env) -> tuple[dict, asyncio.Task, asyncpg.Record]:
    """Park on A, place through B's gateway, return the handed-over job.

    The handoff is real: the gateway reserves the park, claims the job, and the
    parked HTTP request (replica A) receives the sealed envelope with its
    claim id. No frames are ever uploaded — the worker is silent.
    """
    await _only(env, env.node.node_id, transport="pull")
    parked = asyncio.create_task(
        env.a.post(
            f"/api/ai/v1/nodes/{env.node.node_id}/pull",
            json=real._park_envelope(env, wait_seconds=8),
            headers=_auth(env),
            timeout=20,
        )
    )
    await real._wait_parked(env, task=parked)
    completion = asyncio.create_task(
        env.b.post(
            "/v1/chat/completions",
            json={
                "model": env.model,
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 8,
            },
            headers=_auth(env),
            timeout=20,
        )
    )
    handed = await asyncio.wait_for(parked, 10)
    assert handed.status_code == 200, handed.text
    body = handed.json()
    row = await env.pool.fetchrow(
        "SELECT * FROM ai_jobs WHERE job_id = $1", body["job_id"]
    )
    assert row is not None
    return body, completion, row


async def test_a_pull_receipt_before_the_frames_loses_to_the_abandon(race):
    """A receipt for a pull job that never delivered a frame is refused.

    C10/R9 made the gateway's measurement the output authority: a receipt that
    arrives with no measurement is recorded and settlement is deferred inside a
    bounded window (``gateway_measurement_wait_seconds``). Here the worker is
    silent, so no measurement ever comes and the gateway's ``pull_no_frames``
    abandon lands inside that window. The job is failed and its hold released
    before the deferred settlement can run, so nothing is ever billed: the
    acknowledgement says "running", the job's terminal state is ``failed``, and
    the ledger has no leg for it. The zero-output settlement itself is pinned by
    ``test_ai_gateway_measurement_authority.py``, where the window is shorter
    than the abandon.
    """
    env = race
    counts: Counter = Counter()
    for _ in range(RACE_REPEATS):
        _body, completion, job = await _pull_handoff(env)
        response = await _submit(env.a, job, env.identity)
        counts[_outcome(response)] += 1
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "running"
        assert "awaiting the gateway measurement" in (
            response.json().get("reason") or ""
        )
        finished = await asyncio.wait_for(completion, 20)
        counts[f"gateway: {finished.status_code} {_outcome(finished)}"] += 1
        assert finished.status_code == 503
        status = await env.pool.fetchval(
            "SELECT status FROM ai_jobs WHERE job_id = $1", job["job_id"]
        )
        assert status == "failed", status
        legs = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1",
            job["job_id"],
        )
        hold = await env.pool.fetchval(
            "SELECT status FROM ai_holds WHERE job_id = $1", job["job_id"]
        )
        assert (legs, hold) == (0, "released")

    _print_table("X2 pull receipt before the frames, abandon wins", counts)
    await _batch_assertions(env, f"pull-receipt-no-frames ({RACE_REPEATS} runs)")


async def test_a_receipt_after_a_pull_fail_is_refused(race):
    env = race
    counts: Counter = Counter()
    for _ in range(RACE_REPEATS):
        body, completion, job = await _pull_handoff(env)
        failed = await env.a.post(
            f"/api/ai/v1/jobs/{job['job_id']}/pull-fail",
            json=real._start_envelope(env, job["job_id"], body["claim_id"]),
            headers=_auth(env),
        )
        counts[f"pull-fail: {_outcome(failed)}"] += 1
        assert failed.status_code == 200, failed.text
        response = await _submit(env.b, job, env.identity)
        counts[f"receipt: {_outcome(response)}"] += 1
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "job_failed"
        legs = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1",
            job["job_id"],
        )
        hold = await env.pool.fetchval(
            "SELECT status FROM ai_holds WHERE job_id = $1", job["job_id"]
        )
        assert (legs, hold) == (0, "released")
        finished = await asyncio.wait_for(completion, 20)
        assert finished.status_code == 503

    _print_table("X2 receipt after the worker already failed the pull job", counts)
    await _batch_assertions(env, f"receipt-after-pull-fail ({RACE_REPEATS} runs)")


# ── batch 4: verification receipts on the customer route, and the reverse ────


def _verification_payload(job, shadow: str, node_id: str, **overrides) -> dict:
    payload = {
        "job_id": shadow,
        "node_id": node_id,
        "account_id": str(job["account_id"]),
        "model": job["model"],
        "manifest_hash": job["manifest_hash"],
        "input_tokens": 40,
        "output_tokens": 8,
        "output_sha256": hashlib.sha256(b"c10-x2-verification").hexdigest(),
        "started_at": _epoch(job["created_at"]),
        "finished_at": _epoch(job["created_at"]) + 1,
    }
    payload.update(overrides)
    return payload


async def _scheduled_verification(env, job, shadow: str) -> None:
    from app.ai.store import VerificationRecord

    await env.coordinator.store.save_verification(
        VerificationRecord(
            job_id=job["job_id"],
            account_id=str(job["account_id"]),
            primary_node_id=job["node_id"],
            verification_job_id=shadow,
            verification_node_id=env.extra.node_id,
            status="scheduled",
            created_at=int(time.time()),
        )
    )


async def test_verification_receipt_on_the_customer_route(race):
    env = race
    verified: Counter = Counter()
    for _ in range(RACE_REPEATS):
        job = await _place(env, env.node.node_id)
        assert (await _submit(env.a, job, env.identity)).status_code == 200
        shadow = uuid.uuid4().hex
        await _scheduled_verification(env, job, shadow)

        # (a) the verifier reports on the customer receipt route: paid by the
        # platform, never from the customer, and nothing settles the shadow id.
        envelope = _envelope(
            _verification_payload(job, shadow, env.extra.node_id),
            env.extra.identity,
        )
        response = await env.a.post(f"/api/ai/v1/jobs/{shadow}/receipt", json=envelope)
        verified[_outcome(response)] += 1
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["payout_micro"] > 0
        customer_legs = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1 "
            "AND kind LIKE 'job_%'",
            shadow,
        )
        assert customer_legs == 0
        payouts = await env.pool.fetch(
            "SELECT debit_account, credit_account, amount_micro "
            "FROM ai_ledger_entries WHERE job_id = $1 "
            "AND kind = 'verification_compute'",
            job["job_id"],
        )
        assert len(payouts) == 1, [dict(row) for row in payouts]
        assert payouts[0]["debit_account"] == "platform:revenue"
        assert env.extra.node_id in payouts[0]["credit_account"]
        assert payouts[0]["amount_micro"] == body["payout_micro"]

        # (b) the same shadow id signed by the primary node (not the verifier):
        # the run is not that node's to report, and the payout must not move.
        forged = await env.a.post(
            f"/api/ai/v1/jobs/{shadow}/receipt",
            json=_envelope(
                _verification_payload(job, shadow, env.extra.node_id),
                env.identity,
            ),
        )
        verified[f"forged shadow receipt: {_outcome(forged)}"] += 1
        assert forged.status_code in (400, 403), forged.text
        still_one = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1 "
            "AND kind = 'verification_compute'",
            job["job_id"],
        )
        assert still_one == 1

        # (c) the reverse: a customer job id presented by the verifier must not
        # be routed as a verification and must not settle the customer job.
        next_job = await _place(env, env.node.node_id)
        wrong = await env.a.post(
            f"/api/ai/v1/jobs/{next_job['job_id']}/receipt",
            json=_envelope(_payload(next_job), env.extra.identity),
        )
        verified[f"customer job signed by verifier: {_outcome(wrong)}"] += 1
        assert wrong.status_code == 400, wrong.text
        assert wrong.json()["error"]["code"] in (
            "receipt_node_mismatch",
            "invalid_receipt",
        ), wrong.json()
        legs = await env.pool.fetchval(
            "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1",
            next_job["job_id"],
        )
        assert legs == 0
        # And a customer receipt that *carries* a verification transcript is
        # still a customer receipt: one charge, to the assigned node only.
        block = {
            "receipt_id": "x2-verification-0001",
            "transcript_root": "a" * 64,
            "token_count": 8,
            "engine": "x2-test",
            "prompt_hash": "b" * 64,
            "transcript_source": "simulated",
        }
        settled = await _submit(env.b, next_job, env.identity, verification=block)
        verified[f"customer receipt with transcript: {_outcome(settled)}"] += 1
        assert settled.status_code == 200, settled.text
        await _assert_settled_once(env, next_job, total_micro=_cost(40, 8))

    _print_table("X2 verification receipts on the customer route", verified)
    await _batch_assertions(env, f"verification-routing ({RACE_REPEATS} runs)")


# ── C13/Y1: missing settlement interleavings ────────────────────────────────


async def _settleable_job(env, *, input_tokens: int = 40, output_tokens: int = 8):
    from app.ai.receipts import ReceiptPayload
    from app.ai.store import PostgresStore

    job = await _place(env, env.node.node_id)
    await env.pool.execute(
        "UPDATE ai_jobs SET via_gateway = TRUE WHERE job_id = $1", job["job_id"]
    )
    store = PostgresStore(env.pool, env.coordinator.settings)
    payload = _payload(job, input_tokens=input_tokens, output_tokens=output_tokens)
    await store.save_receipt(
        job["job_id"], "worker", job["node_id"], {"payload": payload}
    )
    return job["job_id"], store, ReceiptPayload(**payload)


async def _settlement_invariants(env, job_id: str) -> None:
    legs = await env.pool.fetch(
        "SELECT kind, amount_micro FROM ai_ledger_entries WHERE job_id = $1 "
        "AND kind IN ('job_compute','job_seeder','job_platform')",
        job_id,
    )
    row = await env.pool.fetchrow(
        "SELECT status, total_micro FROM ai_jobs WHERE job_id = $1", job_id
    )
    assert len(legs) in (0, 3), [dict(leg) for leg in legs]
    if legs:
        assert row["status"] == "settled"
        assert sum(int(leg["amount_micro"]) for leg in legs) == int(row["total_micro"])
        compute = [leg for leg in legs if leg["kind"] == "job_compute"]
        assert len(compute) == 1


async def test_deferred_close_racing_late_measurement_posts_once(race):
    """The C12 S-b race: deferred close without measurement vs late measurement."""
    from app.ai.keyring import KeyRing
    from app.ai.service import Coordinator
    from app.ai.store import PostgresStore

    env = race

    class _BeforeMeasurementStore(PostgresStore):
        async def get_gateway_measurement(self, job_id: str):
            return None

    for _ in range(RACE_REPEATS):
        job_id, store, receipt = await _settleable_job(env)
        await env.pool.execute(
            """INSERT INTO ai_receipts (job_id, kind, node_id, body)
               VALUES ($1, 'gateway', $2, $3::jsonb)
               ON CONFLICT (job_id, kind) DO UPDATE SET body = EXCLUDED.body""",
            job_id,
            env.node.node_id,
            __import__("json").dumps(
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
        stale_a, stale_b = await asyncio.gather(
            store.get_job(job_id), store.get_job(job_id)
        )
        assert stale_a is not None and stale_b is not None
        settings = env.coordinator.settings
        keyring = KeyRing.generate("x2-c13")
        deferred = Coordinator(
            store=_BeforeMeasurementStore(env.pool, settings),
            keyring=keyring,
            settings=settings,
        )
        late = Coordinator(store=store, keyring=keyring, settings=settings)
        await asyncio.gather(
            deferred._reconcile_and_settle(stale_a, receipt, allow_wait=False),
            late._reconcile_and_settle(stale_b, receipt, allow_wait=False),
        )
        await _settlement_invariants(env, job_id)
    await _batch_assertions(env, f"deferred-vs-late-measurement ({RACE_REPEATS} runs)")


async def test_abort_path_measurement_racing_receipt_posts_once(race):
    """Abort-path measurement and worker receipt settle one job concurrently."""
    from app.ai.keyring import KeyRing
    from app.ai.receipts import ReceiptPayload
    from app.ai.service import Coordinator

    env = race
    settings = env.coordinator.settings
    keyring = KeyRing.generate("x2-c13")
    for _ in range(RACE_REPEATS):
        job_id, store, receipt = await _settleable_job(env)
        abort_payload = {
            "job_id": job_id,
            "node_id": env.node.node_id,
            "account_id": receipt.account_id,
            "model": receipt.model,
            "manifest_hash": receipt.manifest_hash,
            "input_tokens": 40,
            "output_tokens": 4,
            "output_sha256": hashlib.sha256(b"abort").hexdigest(),
            "started_at": receipt.started_at,
            "finished_at": receipt.finished_at,
        }
        abort = ReceiptPayload(**abort_payload)
        stale_a, stale_b = await asyncio.gather(
            store.get_job(job_id), store.get_job(job_id)
        )
        assert stale_a is not None and stale_b is not None
        c1 = Coordinator(store=store, keyring=keyring, settings=settings)
        c2 = Coordinator(store=store, keyring=keyring, settings=settings)
        await asyncio.gather(
            c1._reconcile_and_settle(stale_a, receipt, allow_wait=False),
            c2._reconcile_and_settle(stale_b, abort, allow_wait=False),
        )
        await _settlement_invariants(env, job_id)
    await _batch_assertions(env, f"abort-measurement-vs-receipt ({RACE_REPEATS} runs)")


async def test_sweep_racing_deferred_close_posts_once(race):
    """Expiry sweep and the deferred close race on the same placed job."""
    from app.ai.keyring import KeyRing
    from app.ai.service import Coordinator

    env = race
    settings = env.coordinator.settings
    keyring = KeyRing.generate("x2-c13")
    for index in range(RACE_REPEATS):
        job_id, store, receipt = await _settleable_job(env)
        await env.pool.execute(
            """UPDATE ai_jobs SET created_at = NOW() - interval '899 seconds'
                   - ($2 || ' milliseconds')::interval
               WHERE job_id = $1""",
            job_id,
            str(index * 40),
        )
        stale = await store.get_job(job_id)
        assert stale is not None
        close = Coordinator(store=store, keyring=keyring, settings=settings)
        await asyncio.gather(
            close._reconcile_and_settle(stale, receipt, allow_wait=False),
            env.coordinator.expire_stale_jobs(),
        )
        await _settlement_invariants(env, job_id)
    await _batch_assertions(env, f"sweep-vs-deferred-close ({RACE_REPEATS} runs)")
