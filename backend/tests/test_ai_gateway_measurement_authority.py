"""C10/R9: a receipt must never bill for output the gateway did not measure.

The gateway holds the plaintext of every gateway-mode completion, so it can
count what it delivered (``submit_gateway_measurement``). Billing, however, is
triggered by the *worker's* signed receipt, which may arrive before that
measurement exists — and until R9 the coordinator answered "no measurement yet"
by believing the receipt in full. That made the missing measurement a bypass:
a pull worker could stream zero frames, submit a valid receipt claiming a full
answer, and be paid for output nobody ever received.

The ruling: billable output = min(receipt, gateway-measured delivered tokens).
A receipt that arrives first waits for the measurement inside a bounded,
configurable window; when the window closes without one, output bills zero.
SDK/direct mode is unchanged: there the receipt is still the only count.

Every case runs against two real uvicorn replicas on one Postgres and one
Redis, repeated ``TCDN_R9_REPEATS`` (50) times, and pastes
``scripts/ledger_invariants.py`` for its own database at the end of the batch.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections import Counter

import pytest
import pytest_asyncio

from app.ai.clock import now_unix
from app.ai.models import GatewayMeasurement
from tests import test_ai_money_races as money
from tests import test_ai_pull_real_app as real

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not money.DSN or not money.REDIS,
        reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
    ),
]

REPEATS = int(os.environ.get("TCDN_R9_REPEATS", "50"))

#: A 0.5 s measurement window against a 1 s no-frame idle: the measured ordering
#: has room to wait for a late measurement, and the hostile zero-frame case
#: settles before the gateway's own abandon can land on a failed job.
R9_OVERRIDES = {
    **money.X2_OVERRIDES,
    "TCDN_AI_GATEWAY_MEASUREMENT_WAIT_SECONDS": "0.5",
    "TCDN_AI_PULL_GATEWAY_IDLE_TIMEOUT_SECONDS": "1.0",
}


@pytest_asyncio.fixture
async def r9():
    database, dsn = await money._fresh_database()
    saved_dsn = real.DSN
    real.DSN = dsn
    seed = None
    env = None
    try:
        seed = await real._seed()
        seed.extra = await money._extra_node(seed)
        seed.admin_headers = await money._admin_headers(seed)
        env = await real._boot(
            seed,
            count=2,
            pool_size=6,
            idle_seconds=1.0,
            overrides=R9_OVERRIDES,
        )
        env.extra = seed.extra
        env.admin_headers = seed.admin_headers
        env.dsn = dsn
        yield env
        await money._close_batch(env)
    finally:
        if env is not None:
            await real._teardown(seed, env.clients, env.procs)
        elif seed is not None:
            await real._teardown(seed, [], [])
        real.DSN = saved_dsn
        await money._drop_database(database, dsn)


async def _measure(
    env,
    job,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    frames: int,
) -> None:
    """Record the gateway's own measurement — the only writer, no HTTP route."""
    await env.coordinator.submit_gateway_measurement(
        job["job_id"],
        GatewayMeasurement(
            job_id=job["job_id"],
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            token_frames=frames,
            output_sha256=hashlib.sha256(b"r9-delivered").hexdigest(),
            measured_at=int(now_unix()),
        ),
    )


def _replica(env, index: int):
    """Alternate the receipt between the two app processes."""
    return env.a if index % 2 == 0 else env.b


async def _wait_settled(env, job, timeout: float = 8.0):
    """Wait for the deferred settlement (the R9 window closes out of band)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = await env.pool.fetchrow(
            "SELECT status, total_micro, output_tokens, dispute_reason "
            "FROM ai_jobs WHERE job_id = $1",
            job["job_id"],
        )
        if record["status"] in {"settled", "failed", "expired"}:
            return record
        await asyncio.sleep(0.05)
    raise AssertionError(f"job never settled: {dict(record)}")


async def _wait_reason(env, job, needle: str, timeout: float = 5.0) -> str:
    """The status flips before the review flag is written; wait for both."""
    deadline = time.monotonic() + timeout
    reason = ""
    while time.monotonic() < deadline:
        reason = (
            await env.pool.fetchval(
                "SELECT dispute_reason FROM ai_jobs WHERE job_id = $1", job["job_id"]
            )
            or ""
        )
        if needle in reason:
            return reason
        await asyncio.sleep(0.05)
    return reason


async def _assert_one_settlement(env, job, *, total_micro: int) -> None:
    rows = await env.pool.fetch(
        "SELECT kind, amount_micro FROM ai_ledger_entries WHERE job_id = $1",
        job["job_id"],
    )
    # A zero-amount split leg (a 3-micro bill has nothing for the seeder pool)
    # is not posted, so a tiny bill is two legs rather than three.
    assert 2 <= len(rows) <= 3, [dict(row) for row in rows]
    assert sum(int(row["amount_micro"]) for row in rows) == total_micro
    record = await env.pool.fetchrow(
        "SELECT status, total_micro, output_tokens FROM ai_jobs WHERE job_id = $1",
        job["job_id"],
    )
    assert record["status"] == "settled"
    assert record["total_micro"] == total_micro


# ── the hostile case: zero delivered frames, a full-looking receipt ─────────


async def test_a_pull_receipt_after_zero_frames_bills_no_output(r9):
    """A valid signed receipt claiming 8 output tokens after zero frames.

    Before R9 the coordinator had no measurement to compare against, so it
    billed the claim in full (40 in / 8 out = 168 micro). The gateway delivered
    nothing, so the output it can account for is zero: the fixed bill is the
    receipt's input only (40 in / 0 out = 120 micro), flagged for review.
    """
    env = r9
    counts: Counter = Counter()
    for index in range(REPEATS):
        _body, completion, job = await money._pull_handoff(env)
        response = await money._submit(_replica(env, index), job, env.identity)
        counts[money._outcome(response)] += 1
        assert response.status_code == 200, response.text
        deferred = response.json()
        # The receipt is recorded, not billed: settlement waits out of band for
        # the gateway's count.
        assert deferred["status"] == "running", deferred
        assert deferred["total_micro"] == 0
        assert "awaiting the gateway measurement" in (deferred.get("reason") or "")

        record = await _wait_settled(env, job)
        assert record["status"] == "settled", dict(record)
        assert record["output_tokens"] == 0, dict(record)
        reason = await _wait_reason(env, job, "gateway_output_unmeasured")
        assert "gateway_output_unmeasured" in reason, reason
        await _assert_one_settlement(env, job, total_micro=money._cost(1, 0))

        # The gateway's own zero-frame abandon lands after the settlement; it
        # must not add a leg, release the hold, or de-settle the job.
        finished = await asyncio.wait_for(completion, 20)
        counts[f"gateway: {finished.status_code}"] += 1
        assert finished.status_code == 503
        assert (
            await env.pool.fetchval(
                "SELECT status FROM ai_jobs WHERE job_id = $1", job["job_id"]
            )
            == "settled"
        )

    money._print_table("R9 zero frames, receipt claims 8 output tokens", counts)
    await money._batch_assertions(env, f"R9 zero frames ({REPEATS} runs)")


# ── partial delivery: the measurement is the ceiling ────────────────────────


async def test_a_larger_claim_after_partial_frames_is_capped(r9):
    """Three delivered frames, a receipt claiming eight output tokens."""
    env = r9
    counts: Counter = Counter()
    for index in range(REPEATS):
        _body, completion, job = await money._pull_handoff(env)
        await _measure(env, job, prompt_tokens=40, completion_tokens=3, frames=3)
        response = await money._submit(_replica(env, index), job, env.identity)
        counts[money._outcome(response)] += 1
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["billable_output_tokens"] == 3, body
        assert body["total_micro"] == money._cost(40, 3)
        await _assert_one_settlement(env, job, total_micro=money._cost(40, 3))
        completion.cancel()

    money._print_table("R9 partial frames, receipt claims 8 output tokens", counts)
    await money._batch_assertions(env, f"R9 partial frames ({REPEATS} runs)")


# ── the legitimate race, both orderings ─────────────────────────────────────


async def test_the_receipt_waits_for_a_measurement_that_lands_after_it(r9):
    """Receipt first: it must defer to the measurement, never settle above it.

    The receipt is submitted and left waiting inside the window; the gateway
    records its measurement 100 ms later. Every run must settle at the measured
    three output tokens, not the claimed eight.
    """
    env = r9
    counts: Counter = Counter()
    for index in range(REPEATS):
        _body, completion, job = await money._pull_handoff(env)
        pending = asyncio.create_task(
            money._submit(_replica(env, index), job, env.identity)
        )
        await asyncio.sleep(0.1)
        response = await asyncio.wait_for(pending, 20)
        counts[money._outcome(response)] += 1
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "running", response.text
        # The measurement lands inside the window and settles the job itself.
        await _measure(env, job, prompt_tokens=40, completion_tokens=3, frames=3)
        record = await _wait_settled(env, job)
        assert record["status"] == "settled", dict(record)
        assert record["output_tokens"] == 3, dict(record)
        await _assert_one_settlement(env, job, total_micro=money._cost(40, 3))
        completion.cancel()

    money._print_table("R9 receipt before measurement (50 runs, two replicas)", counts)
    await money._batch_assertions(env, f"R9 receipt-first ordering ({REPEATS} runs)")


async def test_the_measurement_first_is_never_exceeded(r9):
    """Measurement first: the receipt settles at min(receipt, measured)."""
    env = r9
    counts: Counter = Counter()
    for index in range(REPEATS):
        _body, completion, job = await money._pull_handoff(env)
        await _measure(env, job, prompt_tokens=40, completion_tokens=3, frames=3)
        response = await money._submit(_replica(env, index), job, env.identity)
        counts[money._outcome(response)] += 1
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["billable_output_tokens"] == 3, body
        await _assert_one_settlement(env, job, total_micro=money._cost(40, 3))
        completion.cancel()

    money._print_table("R9 measurement before receipt (50 runs, two replicas)", counts)
    await money._batch_assertions(
        env, f"R9 measurement-first ordering ({REPEATS} runs)"
    )


# ── SDK/direct mode is unchanged ────────────────────────────────────────────


async def test_direct_mode_still_bills_the_worker_receipt(r9):
    """No gateway, no measurement: the receipt remains the only count.

    A direct placement has no coordinator measurement of the output by
    construction. R9 must not turn that into a zero bill.
    """
    env = r9
    counts: Counter = Counter()
    for index in range(10):
        job = await money._place(env, env.node.node_id)
        response = await money._submit(_replica(env, index), job, env.identity)
        counts[money._outcome(response)] += 1
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["billable_output_tokens"] == 8, body
        assert body["total_micro"] == money._cost(40, 8)
        await _assert_one_settlement(env, job, total_micro=money._cost(40, 8))

    money._print_table("R9 direct-mode receipt still billed in full", counts)
    await money._batch_assertions(env, "R9 direct mode (10 runs)")


# ── a measurement that arrives after settlement is evidence ─────────────────


async def test_a_measurement_after_a_settlement_is_flagged_not_billed(r9):
    """The window can still close before a slow gateway measures.

    When the output was billed unmeasured and the measurement shows fewer
    delivered tokens than the receipt billed, the job is flagged for review and
    the charge is not silently rewritten — money moves only through a refund.
    """
    env = r9
    counts: Counter = Counter()
    for index in range(REPEATS):
        # Force the settlement to happen before any measurement can exist by
        # closing the window for this job only: the receipt sees no measurement
        # when it arrives, so the unmeasured path bills zero output.
        _body, completion, job = await money._pull_handoff(env)
        response = await money._submit(_replica(env, index), job, env.identity)
        counts[money._outcome(response)] += 1
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "running"
        # Let the window close first: the job settles at zero output, and *then*
        # the gateway's measurement arrives and must only flag it.
        record = await _wait_settled(env, job)
        assert record["status"] == "settled", dict(record)
        assert record["output_tokens"] == 0
        await _measure(env, job, prompt_tokens=40, completion_tokens=3, frames=3)
        reason = await env.pool.fetchval(
            "SELECT dispute_reason FROM ai_jobs WHERE job_id = $1", job["job_id"]
        )
        assert "gateway_measured_after_settlement" in (reason or ""), reason
        awaiting = await asyncio.wait_for(completion, 20)
        assert awaiting.status_code == 503

    money._print_table("R9 measurement after settlement (50 runs)", counts)
    await money._batch_assertions(env, f"R9 late measurement ({REPEATS} runs)")


# ── a deferral has to be observable ──────────────────────────────────────────


async def test_a_deferred_receipt_is_audited_with_its_window(r9):
    """A deferral leaves a record the soak can count and time.

    The bounded window is invisible from the outside: the receipt response says
    "awaiting the gateway measurement", but nothing said *when* the wait started,
    so F1 could not report how often it happened or how long it took. The audit
    row is that record -- one event, with the window and the receipt's claim, so
    a delayed settlement can be read from the database instead of inferred.
    """
    env = r9
    _body, completion, job = await money._pull_handoff(env)
    response = await money._submit(env.a, job, env.identity)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "running"

    row = await env.pool.fetchrow(
        "SELECT detail, created_at FROM ai_audit_log "
        "WHERE event = 'job.settlement_deferred' AND subject = $1",
        job["job_id"],
    )
    assert row is not None, "a deferred settlement must be observable"
    detail = row["detail"]
    detail = json.loads(detail) if isinstance(detail, str) else detail
    assert detail["window_seconds"] == 0.5, detail
    assert detail["receipt_output_tokens"] >= 0, detail
    assert detail["via_gateway"] is True, detail

    await asyncio.wait_for(completion, 20)
    await _wait_settled(env, job)
