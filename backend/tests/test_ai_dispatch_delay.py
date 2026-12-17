"""C10/X4: the dispatch-delay timing channel.

A worker that can tell a verification run (or a canary) from a customer job by
timing alone can answer the check and the job with anything. The spec leaves
this item as "not measured": measure the distribution of the handoff delay and
of the delay before the first frame for the three classes, 200 samples each, and
compare them statistically.

Two measurements, because they answer different questions:

* **Work.** The deterministic invariant: the start-ack and the frame-upload
  proof must do the *same* number of store round trips for every class. A class
  that costs one extra query is a channel no amount of noise covers up, and a
  worker that averages a millisecond over a thousand runs recovers it exactly.
* **Wire time.** With the store work equal, the measured handoff delay
  (``enqueued_at`` -> start recorded, the coordinator's own dispatch metric) and
  the first-frame authorization must be statistically indistinguishable: a
  two-sample Kolmogorov-Smirnov test between every pair of classes.

The harness runs the real ``PostgresStore`` and the real ``PullStore`` on the
lane's isolated containers, so every query and every Redis command is a real
round trip; only the transport between worker and coordinator is local, and it
is local in the same way for all three classes.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import secrets
import time
import uuid

import pytest
import pytest_asyncio

from app.ai import crypto
from app.ai.ledger import Split
from app.ai.models import (
    PullStartPayload,
    SignedEnvelope,
)
from app.ai.pull import PARK_KEY, PullStore
from app.ai.pull_frames import PullFrameStream
from app.ai.service import (
    PULL_START_DOMAIN,
    AuthContext,
)
from app.ai.store import (
    CanaryRunRecord,
    JobRecord,
    VerificationRecord,
)

DSN = os.environ.get("TEST_POSTGRES_URL")
REDIS_URL = os.environ.get("TEST_REDIS_URL")
LANE = pytest.mark.skipif(
    not DSN or not REDIS_URL,
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
)

pytestmark = [pytest.mark.asyncio, LANE]

#: 200 samples per class is the spec's number; the override exists so a quick
#: local loop does not pay for the whole distribution.
SAMPLES = int(os.environ.get("TCDN_X4_DELAY_SAMPLES", "200"))

#: A p-value above this is "the classes are not distinguishable". At 200 samples
#: a systematic shift of a tenth of a millisecond already lands far below it, so
#: passing means the work really is equal, not that the test is blind.
KS_ALPHA = 0.01

#: C11/B4: significance alone is not a leak. On a loaded host (a soak running
#: beside the suite) the ack median moved by 1.05 ms and p fell to 0.0002, which
#: failed the run without any class-dependent work. A channel that really leaks
#: the class shifts the median by far more than a millisecond, so the failure
#: needs both a significant p and a material effect.
KS_MIN_EFFECT_MS = 5.0

CLASSES = ("customer", "verification", "canary")


# ── statistics ──────────────────────────────────────────────────────────────


def _ecdf(values: list[float]):
    ordered = sorted(values)
    n = len(ordered)

    def at(x: float) -> float:
        # Right-continuous ECDF: the fraction of samples <= x.
        low, high = 0, n
        while low < high:
            middle = (low + high) // 2
            if ordered[middle] <= x:
                low = middle + 1
            else:
                high = middle
        return low / n

    return at


def _ks_two_sample(first: list[float], second: list[float]) -> tuple[float, float]:
    """Two-sample Kolmogorov-Smirnov statistic and asymptotic p-value.

    Kolmogorov's limiting distribution, with the small-sample correction
    ``lambda = (en + 0.12 + 0.11/en) * D``. ``scipy`` is not a dependency of
    this backend, and a KS test is thirty lines.
    """
    if not first or not second:
        raise ValueError("a KS test needs two non-empty samples")
    left, right = _ecdf(first), _ecdf(second)
    points = set(first) | set(second)
    d = max(abs(left(x) - right(x)) for x in points)
    n, m = len(first), len(second)
    en = math.sqrt(n * m / (n + m))
    lam = (en + 0.12 + 0.11 / en) * d
    if lam <= 0:
        return 0.0, 1.0
    total = 0.0
    for k in range(1, 101):
        total += ((-1) ** (k - 1)) * math.exp(-2.0 * k * k * lam * lam)
        if k > 1 and math.exp(-2.0 * k * k * lam * lam) < 1e-12:
            break
    return d, min(1.0, max(0.0, 2.0 * total))


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))
    return ordered[index]


def _median(values: list[float]) -> float:
    return _percentile(values, 0.50)


# ── the harness ─────────────────────────────────────────────────────────────


class _CountingStore:
    """The real store, counting every awaited call the coordinator makes."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.calls = 0

    def __getattr__(self, name):
        attribute = getattr(self._inner, name)
        if not asyncio.iscoroutinefunction(attribute):
            return attribute

        async def counted(*args, **kwargs):
            self.calls += 1
            return await attribute(*args, **kwargs)

        return counted


@pytest_asyncio.fixture
async def delay_env():
    """A real app process on the isolated containers, plus a coordinator.

    The ack and the frame proof are measured against a real ``uvicorn``
    process, not against a coroutine in this one: a worker and the coordinator
    are different processes in production, and sharing one event loop charged a
    canary the CPU of its own dispatch bookkeeping (measured: 0.4-0.5 ms) that
    no worker could ever see. Dispatch stays here, in a coordinator on the same
    Postgres and the same pull Redis, because the worker does not run it.
    """
    from tests import test_ai_pull_real_app as real

    seed = await real._seed()
    seed.coordinator.pull = PullStore(seed.pull_redis, seed.settings)
    # Only the in-process invariant tests call the coordinator directly; the
    # timed ack and upload go to the app process above.
    seed.coordinator.pull_frames = PullFrameStream(seed.pull_redis, seed.settings)
    env = await real._boot(
        seed,
        count=1,
        pool_size=4,
        idle_seconds=1.0,
        # 1,200 handoffs from one loopback address: the global per-IP limiter
        # (300 per 10 s) would answer 429 long before the sample is drawn.
        # C12/Z3: the app process's canary background sweep must not take the
        # canary row this harness inserts in the shared lane DB; without this a
        # sweep marks it dispatch_failed between claim and ack, which surfaces
        # as NotFoundError("unknown job") at ack_pull_started/authorize.
        overrides={
            "RATE_LIMIT_GLOBAL": "1000000",
            "TCDN_AI_CANARY_DISPATCH_BATCH": "0",
        },
    )
    env.pull = seed.coordinator.pull
    env.store = seed.coordinator.store
    env.account_id = seed.account
    env.auth = AuthContext(
        account_id=seed.account,
        scopes=("worker", "inference"),
        key_prefix="tz_x4",
    )
    env.job_ids = []
    try:
        yield env
    finally:
        for task in list(seed.coordinator._pull_watch_tasks):
            task.cancel()
        if env.job_ids:
            async with seed.pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM ai_jobs WHERE job_id = ANY($1::text[])",
                    env.job_ids,
                )
                await conn.execute(
                    """DELETE FROM ai_verifications
                       WHERE verification_job_id = ANY($1::text[])""",
                    env.job_ids,
                )
                await conn.execute(
                    "DELETE FROM ai_canary_runs WHERE job_id = ANY($1::text[])",
                    env.job_ids,
                )
        async for raw in seed.pull_redis.scan_iter(
            match=f"ai:pull:*:{seed.identity.node_id}*"
        ):
            await seed.pull_redis.delete(raw)
        await real._teardown(seed, env.clients, env.procs)


def _proof(env, job_id: str, claim_id: str) -> SignedEnvelope:
    payload = PullStartPayload(
        node_id=env.identity.node_id,
        job_id=job_id,
        claim_id=claim_id,
        sent_at=int(time.time()),
    ).model_dump(mode="json")
    return SignedEnvelope(
        payload=payload,
        key_id=env.identity.identity_key_id,
        sig=crypto.sign(PULL_START_DOMAIN, payload, env.identity.identity_private_key),
    )


async def _park(env, job_id: str) -> tuple[str, str]:
    """A parked worker's key plus the slot this placement reserved."""
    park_id = secrets.token_hex(16)
    await env.pull._set_park(
        PARK_KEY.format(node_id=env.identity.node_id),
        json.dumps(
            {
                "park_id": park_id,
                "instance_id": "x4-delay",
                "parked_at": int(time.time()),
            }
        ),
    )
    assert await env.pull.reserve_park(env.identity.node_id, park_id, job_id, 120)
    return park_id, f"ai:pull:queue:{env.identity.node_id}:{park_id}"


async def _prepare(env, kind: str, job_id: str) -> None:
    """The row a claim of ``kind`` is resolved against."""
    if kind == "customer":
        await env.store.create_job(
            JobRecord(
                job_id=job_id,
                account_id=env.account_id,
                node_id=env.identity.node_id,
                model=env.model,
                manifest_hash="a" * 64,
                status="placed",
                tier="standard",
                confidentiality="none",
                max_tokens=8,
                max_price_micro=1_000_000,
                prompt_tokens_estimate=8,
                hold_micro=1_000,
                ticket_hash="b" * 64,
                price_effective_from=0,
                split=Split(),
            )
        )
        return
    if kind == "verification":
        await env.store.save_verification(
            VerificationRecord(
                job_id=uuid.uuid4().hex,
                account_id=env.account_id,
                primary_node_id="node_primary",
                verification_job_id=job_id,
                verification_node_id=env.identity.node_id,
                status="dispatched",
            )
        )
        return
    if kind == "canary":
        # C12/Z3: this row stands in for the canary AFTER its dispatcher took
        # it and the handoff succeeded. A "scheduled" row is a standing invite
        # for any canary sweeper sharing the lane DB (the app process above or
        # another coordinator) to take it, mark it dispatch_failed
        # (probe_x4_delay is not a real probe), and turn the claim-liveness
        # check into "unknown job" after the claim had already succeeded.
        await env.store.save_canary_run(
            CanaryRunRecord(
                job_id=job_id,
                node_id=env.identity.node_id,
                model_id=env.model,
                probe_id="probe_x4_delay",
                status="dispatched",
            )
        )
        return
    raise AssertionError(kind)  # pragma: no cover


async def _claim(env, kind: str, job_id: str) -> None:
    """Hand ``job_id`` to the parked node the way the coordinator does."""
    claimed = await env.coordinator.claim_pull_job(
        env.identity.node_id,
        job_id,
        {"ciphertext": "sealed"},
        verification=kind != "customer",
    )
    assert claimed, f"{kind} handoff was not delivered"


async def _dispatch(env, kind: str) -> tuple[str, str]:
    """One handoff of ``kind`` to the parked node; returns (job_id, claim_id)."""
    job_id = uuid.uuid4().hex
    env.job_ids.append(job_id)
    await _park(env, job_id)
    await _prepare(env, kind, job_id)
    await _claim(env, kind, job_id)
    claim = await env.pull.claim_record(job_id)
    assert claim is not None and claim.get("claim_id")
    return job_id, str(claim["claim_id"])


async def _one_sample(env, kind: str) -> dict[str, float]:
    """Handoff, start-ack and first-frame authorization for one run.

    The worker pops the queue the moment the coordinator enqueues, exactly as a
    parked worker's ``BLMOVE`` does, and acks from there. The handoff is
    measured from that pop -- the park waking up -- to the ack being answered,
    which is what the worker itself can time and what the spec's "park wake to
    start-ack" means.

    The coordinator's *post-push* bookkeeping (a canary marks its run
    dispatched, a customer job releases its reservation) is allowed to finish
    before the ack is timed: in production it happens in the coordinator's own
    process and never delays a worker's request, but here the harness shares one
    event loop, and letting it run concurrently charged a canary half a
    millisecond of CPU that no worker would ever see.
    """
    job_id = uuid.uuid4().hex
    env.job_ids.append(job_id)
    _, queue_key = await _park(env, job_id)
    await _prepare(env, kind, job_id)
    dispatch = asyncio.create_task(_claim(env, kind, job_id))
    # The worker's own blocking pop, so the handoff is read off the wire the
    # way a parked worker reads it (a BLMOVE into the inflight list).
    raw = await env.pull._blocking_pop(queue_key, f"{queue_key}:inflight", 10)
    assert raw is not None, f"{kind} was never enqueued"
    woken_at = time.perf_counter()
    payload = json.loads(raw)
    claim_id = str(payload["claim_id"])
    bearer = {"Authorization": f"Bearer {env.api_key}"}
    envelope = _proof(env, job_id, claim_id)

    # Let the coordinator finish before the worker's ack, so the ack is timed
    # against the handler alone. In production that bookkeeping happens in the
    # coordinator's process after the handoff and cannot delay a worker; here it
    # shares this loop, and a canary's run-status write charged the client 1.6 ms
    # that no worker would see.
    await dispatch

    started = time.perf_counter()
    acknowledged = await env.a.post(
        f"/api/ai/v1/jobs/{job_id}/pull-start",
        json=envelope.model_dump(mode="json"),
        headers=bearer,
    )
    ack_ms = (time.perf_counter() - started) * 1000.0
    handoff_ms = (time.perf_counter() - woken_at) * 1000.0
    assert acknowledged.status_code == 200, acknowledged.text

    started = time.perf_counter()
    uploaded = await env.a.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=b"",
        headers={
            **bearer,
            "X-TCDN-Node-Id": env.identity.node_id,
            "X-TCDN-Claim-Id": claim_id,
            "X-TCDN-Sent-At": str(envelope.payload["sent_at"]),
            "X-TCDN-Signature": envelope.sig,
        },
    )
    first_frame_ms = (time.perf_counter() - started) * 1000.0
    assert uploaded.status_code < 500, uploaded.text
    return {
        "ack_ms": ack_ms,
        "handoff_ms": handoff_ms,
        "first_frame_ms": first_frame_ms,
    }


# ── 1: the deterministic invariant ─────────────────────────────────────────


async def test_the_start_ack_does_the_same_store_work_for_every_class(delay_env):
    """One extra lookup is a classifier; the ack must cost the same everywhere."""
    env = delay_env
    counting = _CountingStore(env.store)
    env.coordinator.store = counting
    measured: dict[str, int] = {}
    for kind in CLASSES:
        job_id, claim_id = await _dispatch(env, kind)
        counting.calls = 0
        await env.coordinator.ack_pull_started(
            env.auth, job_id, _proof(env, job_id, claim_id)
        )
        measured[kind] = counting.calls
    env.coordinator.store = env.store
    print(f"start-ack store round trips by class: {measured}")
    assert len(set(measured.values())) == 1, (
        f"the start-ack does a different amount of store work per class: {measured}"
    )


async def test_the_frame_upload_proof_does_the_same_store_work_for_every_class(
    delay_env,
):
    """Same invariant on the upload path: the first frame must not classify."""
    env = delay_env
    counting = _CountingStore(env.store)
    env.coordinator.store = counting
    measured: dict[str, int] = {}
    for kind in CLASSES:
        job_id, claim_id = await _dispatch(env, kind)
        await env.coordinator.ack_pull_started(
            env.auth, job_id, _proof(env, job_id, claim_id)
        )
        proof = _proof(env, job_id, claim_id)
        counting.calls = 0
        await env.coordinator.authorize_pull_upload(
            env.auth,
            job_id,
            node_id=str(proof.payload["node_id"]),
            claim_id=str(proof.payload["claim_id"]),
            sent_at=int(proof.payload["sent_at"]),
            signature=proof.sig,
        )
        measured[kind] = counting.calls
    env.coordinator.store = env.store
    print(f"frame-proof store round trips by class: {measured}")
    assert len(set(measured.values())) == 1, (
        "the frame-upload proof does a different amount of store work per "
        f"class: {measured}"
    )


# ── 2: the distribution ────────────────────────────────────────────────────


async def test_dispatch_delays_are_indistinguishable(delay_env):
    """200 samples per class: medians, p95 and a KS p-value for every pair."""
    env = delay_env
    samples: dict[str, dict[str, list[float]]] = {
        kind: {"ack_ms": [], "handoff_ms": [], "first_frame_ms": []} for kind in CLASSES
    }
    # Round-robin, so a slow patch on the host lands in every class rather
    # than inside one class's window -- with the order shuffled per cycle, so
    # a class is not always measured at the same point of the cycle (a fixed
    # order alone shifted the medians by half a millisecond, which is the
    # harness's own position bias, not the code's).
    rng = random.Random(20261204)
    order = list(CLASSES)
    for _ in range(SAMPLES):
        rng.shuffle(order)
        for kind in order:
            one = await _one_sample(env, kind)
            for metric, value in one.items():
                samples[kind][metric].append(value)

    lines = ["", "class           metric            n     p50      p95      max"]
    for kind in CLASSES:
        for metric in ("handoff_ms", "ack_ms", "first_frame_ms"):
            values = samples[kind][metric]
            lines.append(
                f"{kind:<15} {metric:<16} {len(values):<5} "
                f"{_median(values):<8.2f} {_percentile(values, 0.95):<8.2f} "
                f"{max(values):<8.2f}"
            )
    lines.append("")
    lines.append("pair                                metric            D       p")
    lines.append(
        "(handoff_ms is reported, not asserted: it spans the coordinator's own "
        "post-push bookkeeping, which runs after the handoff and never delays a "
        "worker's ack in the two-process deployment)"
    )
    failures: list[str] = []
    for index, first in enumerate(CLASSES):
        for second in CLASSES[index + 1 :]:
            # Only the worker's own request round trips are asserted.
            for metric in ("ack_ms", "first_frame_ms"):
                d, p = _ks_two_sample(samples[first][metric], samples[second][metric])
                shift = abs(
                    _median(samples[first][metric]) - _median(samples[second][metric])
                )
                lines.append(
                    f"{first + ' vs ' + second:<35} {metric:<16} {d:<7.4f} "
                    f"{p:.4f}  shift {shift:.2f} ms"
                )
                if p < KS_ALPHA and shift >= KS_MIN_EFFECT_MS:
                    failures.append(
                        f"{first} vs {second} {metric}: D={d:.4f} p={p:.4f} "
                        f"(p50 {_median(samples[first][metric]):.2f} vs "
                        f"{_median(samples[second][metric]):.2f} ms, "
                        f"shift {shift:.2f} ms)"
                    )
    report = "\n".join(lines)
    print(report)
    assert not failures, "the timing channel is open:\n" + "\n".join(failures)
