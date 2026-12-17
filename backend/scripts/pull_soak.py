#!/usr/bin/env python3
"""S1: a 30-minute pull soak with chaos, measured end to end.

Topology (the real thing, not a double):

* two ``app.main:app`` uvicorn processes sharing one scratch Postgres database
  and one Redis server with ``maxmemory-policy noeviction``;
* 20 listener-less pull workers (``PullWorker`` + ``EchoBackend``) over the real
  pull transport, split across two owning accounts so verification pairing can
  refuse same-owner nodes later;
* 50 concurrent OpenAI-client streaming loops against the two processes.

Chaos during the run: random worker kills (the node stays registered, its park
TTL expires, a replacement worker re-parks), one coordinator process restart, and
one Redis server restart. Every client outcome and every leaving-process error
code is counted, so the report can say what broke and how often instead of
whether the run "felt" fine.

Measurements: jobs started/settled/failed by code, hold leaks after a sweep,
duplicate executions per job id, ledger invariants (``ledger_invariants.py``),
first-token and total latency percentiles, Redis connection count and process
RSS sampled every ``--sample-interval`` seconds, and parked-worker counts over
time.

The harness reuses ``tests.test_ai_pull_real_app`` to boot the processes: that
module is the one place the shipping env vars, keyring file and model seed live,
and a soak with its own copy would drift from the lane that proves them.

Usage::

    python scripts/pull_soak.py --duration 1800 --out /tmp/soak.json
    python scripts/pull_soak.py --duration 60 --workers 4 --clients 8 \
        --redis-container none --no-coordinator-restart

Requires the backend dev environment (``.venv``): asyncpg, redis, openai,
uvicorn, pytest. The scratch database is kept for S3 unless ``--drop-database``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import random
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.ai.pull_worker import PullWorker
from scripts import ai_worker as worker_main
from tests import test_ai_pull_real_app as real
from tests.test_ai_pull_worker import _register

logger = logging.getLogger("pull_soak")
#: Why the park request failed, by the worker's own view of the status line.
PARK_ERRORS: Counter[str] = Counter()
#: Receipt POST failures, split by job family and by the coordinator's answer.
RECEIPT_FAILURES: Counter[str] = Counter()


class ReceiptFailureLog(logging.Handler):
    """Tally the worker's receipt-submission failures with their reason.

    The workers are in-process asyncio tasks, so their warning lines never
    reach ``ProcLogs`` (which drains the uvicorn pipes). Z2 could not be
    root-caused from the C9 soaks precisely because the line carried only the
    exception class: the status and the coordinator's stable code are what
    tell an already-settled replay from a shadow id on the customer route.

    The job family is derived from the id's role in the database after the run
    (``verification_receipt_failures`` in the report); here the raw status and
    code are what get counted. Only the code is parsed out of the body -- the
    body itself is never stored.
    """

    MARKER = "receipt submission failed"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:
            return
        if self.MARKER not in message:
            return
        status = "transport"
        code = "unknown"
        pieces = message.split("status=", 1)
        if len(pieces) == 2:
            digits = pieces[1].split(" ", 1)[0]
            if digits.isdigit():
                status = digits
        head = message.split('"code": "', 1)
        if len(head) == 2:
            code = head[1].split('"', 1)[0] or code
        RECEIPT_FAILURES[f"{status} {code}"] += 1


class SoakPullWorker(PullWorker):
    """A PullWorker that keeps the reason a park was refused.

    ``PullWorker.park`` raises ``HTTPStatusError`` without logging the status,
    which is enough for a test but not for a soak report: "park failed" cannot
    distinguish a shed 429 from a full park pool from a wrong-owner 403.
    """

    async def park(self, client: Any) -> dict[str, Any] | None:
        try:
            return await super().park(client)
        except Exception as exc:
            response = getattr(exc, "response", None)
            body = getattr(response, "text", "") or ""
            code = ""
            if body:
                try:
                    payload = json.loads(body)
                    code = str(payload.get("error", {}).get("code", ""))
                    if not code:
                        # A plain 404 body is ``{"detail": "Not Found"}``: no
                        # AI error code at all, which is itself the finding.
                        code = f"detail={str(payload.get('detail', ''))[:40]}"
                except ValueError:
                    code = body.strip()[:40]
            url = getattr(getattr(exc, "request", None), "url", "")
            path = url.path if url != "" else ""
            PARK_ERRORS[
                f"{type(exc).__name__} {getattr(response, 'status_code', '')} "
                f"{code} {path}"
            ] += 1
            raise


#: Words the seeded synthetic tokenizer knows, so no request is <unk>.
VOCABULARY = ("hello", "world", "hi", "there")


# ── scratch database ────────────────────────────────────────────────────────


def _with_database(dsn: str, database: str) -> str:
    base, _, _ = dsn.rpartition("/")
    return f"{base}/{database}"


async def _create_scratch(dsn: str) -> tuple[str, str]:
    import asyncpg

    admin = await asyncpg.connect(_with_database(dsn, "postgres"))
    name = f"soak_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    return name, _with_database(dsn, name)


async def _drop_scratch(base_dsn: str, name: str) -> None:
    import asyncpg

    admin = await asyncpg.connect(_with_database(base_dsn, "postgres"))
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await admin.close()


# ── measurement ─────────────────────────────────────────────────────────────


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return round(ordered[index], 4)


def _series(samples: list[dict[str, Any]], key: str) -> dict[str, Any]:
    values = [sample[key] for sample in samples if sample.get(key) is not None]
    if not values:
        return {"start": None, "max": None, "end": None, "n": 0}
    return {
        "start": values[0],
        "max": max(values),
        "end": values[-1],
        "n": len(values),
    }


def _role_series(samples: list[Sample]) -> dict[str, dict[str, Any]]:
    """Start/max/end connected clients per CLIENT SETNAME role (C6b/A2)."""
    series: dict[str, dict[str, Any]] = {}
    roles = sorted({role for sample in samples for role in sample.redis_roles})
    for role in roles:
        values = [
            sample.redis_roles.get(role, 0) for sample in samples if sample.redis_roles
        ]
        if not values:
            continue
        series[role] = {
            "start": values[0],
            "max": max(values),
            "end": values[-1],
            "n": len(values),
        }
    return series


@dataclass
class ClientStats:
    attempts: int = 0
    ok: int = 0
    failed: int = 0
    retried: int = 0
    first_token_ms: list[float] = field(default_factory=list)
    total_ms: list[float] = field(default_factory=list)
    error_codes: dict[str, int] = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    #: C12/Z2: content characters the client actually received per job id (read
    #: from the streamed chunk's ``chatcmpl-{job_id}``). The gateway measurement
    #: is the coordinator's view of delivery; this is the customer's view, and
    #: the R9 split needs both to tell a measured shortfall from a missing count.
    delivered_output: dict[str, int] = field(default_factory=dict)

    def record_error(self, code: str) -> None:
        self.error_codes[code] = self.error_codes.get(code, 0) + 1

    def note_delivery(self, job_id: str, chars: int) -> None:
        self.delivered_output[job_id] = self.delivered_output.get(job_id, 0) + chars

    def as_dict(self) -> dict[str, Any]:
        total = len(self.total_ms)
        return {
            "attempts": self.attempts,
            "ok": self.ok,
            "failed": self.failed,
            "retried": self.retried,
            "error_codes": dict(sorted(self.error_codes.items())),
            "first_token_ms": {
                "p50": _percentile(self.first_token_ms, 0.50),
                "p95": _percentile(self.first_token_ms, 0.95),
                "p99": _percentile(self.first_token_ms, 0.99),
                "n": len(self.first_token_ms),
            },
            "total_ms": {
                "p50": _percentile(self.total_ms, 0.50),
                "p95": _percentile(self.total_ms, 0.95),
                "p99": _percentile(self.total_ms, 0.99),
                "n": total,
            },
            "prompt_tokens": self.prompt_tokens,
            "delivered_jobs": len(self.delivered_output),
            "jobs_with_content_delivered": sum(
                1 for chars in self.delivered_output.values() if chars > 0
            ),
            "completion_tokens": self.completion_tokens,
        }


@dataclass
class Sample:
    at: float
    phase: str
    redis_clients: int | None
    parks: int | None
    rss_kb: dict[str, int]
    inflight: int
    ok: int
    failed: int
    #: Connected clients per CLIENT SETNAME role, from CLIENT LIST (C6b/A2).
    redis_roles: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": round(self.at, 1),
            "phase": self.phase,
            "redis_clients": self.redis_clients,
            "redis_roles": self.redis_roles,
            "parks": self.parks,
            "rss_kb": self.rss_kb,
            "inflight": self.inflight,
            "ok": self.ok,
            "failed": self.failed,
        }


class ProcLogs:
    """Drain each uvicorn's stdout, because an unread pipe stalls the server.

    ``_start`` hands the child a ``subprocess.PIPE``. Nothing in the real-app
    lane reads it (logs are only inspected when a boot fails), and a pipe whose
    buffer fills — 64 KiB on Linux — blocks the writer inside the server. Over
    half an hour of intentional failures that is a hang, not a log: the soak
    measures the hang as clients that never get an answer. This reader keeps
    the pipe empty and counts what the app said, without echoing it (a warning
    line can carry a job id or an upstream URL, and the report only needs the
    tally).
    """

    #: Substrings worth keeping for the report: a fault, or a status code a
    #: client or worker saw. Everything else is only counted.
    NOTABLE = ("Traceback", " ERROR ", " 429 ", " 500 ", " 503 ", "Exception")

    def __init__(self) -> None:
        self.stop = asyncio.Event()
        self.tasks: list[asyncio.Task] = []
        self.lines = 0
        self.errors = 0
        self.warnings = 0
        self.notable: list[str] = []
        self._after_fault = 0

    def watch(self, process: Any, label: str) -> None:
        if process.stdout is None:
            return
        self.tasks.append(asyncio.create_task(self._read(process, label)))

    async def _read(self, process: Any, label: str) -> None:
        stream = process.stdout
        while not self.stop.is_set():
            try:
                line = await asyncio.to_thread(stream.readline)
            except Exception:
                return
            if not line:
                return
            text = line.decode("utf-8", "replace")
            self.lines += 1
            if "Traceback" in text or " ERROR " in text:
                self.errors += 1
            elif " WARNING " in text or "warning" in text:
                self.warnings += 1
            if self._after_fault:
                # The line that names the exception comes after the traceback;
                # keep the next few so the report can say what raised.
                self._after_fault -= 1
                if len(self.notable) < 40:
                    self.notable.append(f"{label}: {text.strip()[:200]}")
            if any(marker in text for marker in self.NOTABLE):
                self._after_fault = 5
                if len(self.notable) < 40:
                    self.notable.append(f"{label}: {text.strip()[:200]}")

    async def close(self) -> None:
        self.stop.set()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def as_dict(self) -> dict[str, Any]:
        return {
            "lines": self.lines,
            "error_lines": self.errors,
            "warning_lines": self.warnings,
            "notable": self.notable,
        }


def _rss_kb(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        return None
    return None


async def _redis_counts(
    app_url: str, pull_url: str
) -> tuple[int | None, int | None, dict[str, int]]:
    """(connected clients, parked nodes, clients per role) while Redis is up.

    Clients are counted on the app database and parks on the pull store's own
    database (``--redis-db + 1``): they are two logical databases with separate
    key spaces, and reading parks from the app database would always be zero.

    The per-role tally comes from CLIENT LIST, which is why every pool now sets
    CLIENT SETNAME (C6b/A2): a total of 133 says nothing, while
    ``pull-park:1234=24`` names the pool that overran its budget.
    """
    from redis.asyncio import Redis

    async def _clients() -> tuple[int, dict[str, int]]:
        client = Redis.from_url(
            app_url,
            decode_responses=True,
            socket_timeout=2,
            client_name="soak-sampler",
        )
        try:
            info = await client.info("clients")
            total = int(info.get("connected_clients", 0))
            try:
                entries = await client.client_list()
            except Exception:
                entries = []
            roles: dict[str, int] = {}
            for entry in entries:
                name = str(entry.get("name") or "unnamed")
                # ``pull-park:1234`` -> ``pull-park``; keep the pid out of the
                # series so a coordinator restart does not split a role.
                role = name.split(":", 1)[0]
                roles[role] = roles.get(role, 0) + 1
            return total, roles
        finally:
            try:
                await client.aclose()
            except Exception:
                pass

    async def _parks() -> int:
        client = Redis.from_url(pull_url, decode_responses=True, socket_timeout=2)
        try:
            count = 0
            async for _key in client.scan_iter(match="ai:pull:park:*", count=500):
                count += 1
            return count
        finally:
            try:
                await client.aclose()
            except Exception:
                pass

    roles: dict[str, int] = {}
    try:
        clients, roles = await _clients()
    except Exception:
        clients = None
    try:
        parks = await _parks()
    except Exception:
        parks = None
    return clients, parks, roles


# ── clients ─────────────────────────────────────────────────────────────────


def _prompt(rng: random.Random) -> str:
    return " ".join(rng.choice(VOCABULARY) for _ in range(rng.randint(2, 6)))


def _error_code(exc: BaseException) -> str:
    """The server's own error code when it sent one, else the exception shape."""
    body = getattr(exc, "body", None)
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            return error["code"]
        if isinstance(body.get("detail"), str):
            return body["detail"][:60]
    name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    if status:
        # The SDK does not always parse the body into ``.body``; the raw text is
        # still there, and a 503 with no recognisable code is itself a finding.
        response = getattr(exc, "response", None)
        text = (getattr(response, "text", "") or "").strip()
        if text:
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, dict) and isinstance(error.get("code"), str):
                    return error["code"]
                if isinstance(payload.get("detail"), str):
                    return payload["detail"][:60]
            else:
                return f"{name}:{status}:{text[:40]}"
        return f"{name}:{status}"
    # F1-d: an exception with no status and no JSON body is still a cause. The
    # OpenAI SDK raises plain ``APIError`` when a *streaming* exchange ends
    # without a complete response (the coordinator answered 200, then failed the
    # stream), and the old fallback returned the bare class name — which the
    # report then bucketed as ``unknown``. Three S-a failures were exactly this.
    message = str(exc).strip().splitlines()[0][:80] if str(exc).strip() else ""
    if message:
        return f"{name}: {message}"
    return name


TRANSIENT_CODES = {
    "no_eligible_worker",
    "pull_handoff_failed",
    "rate_limited",
    "worker_stream_incomplete",
    "pull_capacity",
    "worker_unreachable",
    "unavailable",
    "APIConnectionError",
    "APITimeoutError",
}


def _is_transient(code: str) -> bool:
    """A 503 or 429 is the sharp edge of a moving system, not a verdict."""
    return code in TRANSIENT_CODES or code.endswith((":503", ":429"))


#: C6b/A5: every code this harness can see is either the system shedding load
#: on purpose, or a fault. A sheet of numbers is not a verdict; the class is.
CAPACITY_CODES = {
    "no_eligible_worker",
    "pull_capacity",
    "rate_limited",
    "worker_stream_incomplete",
    "pull_handoff_failed",
    "pull_store_unavailable",
    "pull_frames_busy",
    "tokenizer_busy",
    "tokenizer_timeout",
    "worker_unreachable",
    # The CDN client's bucket is briefly unavailable while its pool waits; the
    # request is shed with a code and retried, not failed by a defect.
    "rate_limit_unavailable",
    # The per-key in-flight cap: the client holds more un-settled jobs than the
    # customer protection allows (S-b's 50 clients share one key).
    "too_many_concurrent_jobs",
    # P0: the request's total DB-pool wait was spent; a retryable 503.
    "db_pool_exhausted",
    # The SDK reports that 503's detail, not its code, so the detail is the key
    # the client can see. Same event, same class.
    "Service is busy — please retry in a moment.",
}
FAULT_CODES = {
    "Internal Server Error",
    "worker_stream_failed",
    "internal_error",
    "pull_frame_store_unavailable",
}


def _classify(code: str) -> str:
    if code in CAPACITY_CODES:
        return "capacity"
    if code in FAULT_CODES:
        return "fault"
    if code.endswith((":503", ":429")):
        return "capacity"
    if code.endswith((":500", ":502")):
        return "fault"
    # Client-side connection resets are the harness surviving a restart, not a
    # server fault; everything unrecognised is reported as unknown, never as a
    # pass. F1-d appends the client's message to the code, so match the class
    # name before the colon -- otherwise the same abort is ``fault`` now and
    # ``chaos`` in the attempt that predates the message.
    if code.split(":", 1)[0] in {"APIConnectionError", "ReadError", "ConnectError"}:
        return "chaos"
    # F1-d: never ``unknown``. A code that reaches here is either an SDK
    # ``APIError`` (no status: the exchange produced no usable response, so the
    # coordinator is the only party that can have failed it) or a bare exception
    # name that escaped the API's error envelope. Both are server-side as far as
    # the soak can observe, and the code itself -- now carrying its message -- is
    # the named cause in the report.
    return "fault"


async def _client_loop(
    index: int,
    *,
    env: Any,
    deadline: float,
    stop: asyncio.Event,
    stats: ClientStats,
    pause: float,
    temperature: float,
    retry_transient: int,
    inflight: dict[str, int],
) -> None:
    from openai import AsyncOpenAI

    rng = random.Random(9100 + index)
    port = env.ports[index % len(env.ports)]
    client = AsyncOpenAI(
        api_key=env.api_key,
        base_url=f"http://127.0.0.1:{port}/v1",
        max_retries=0,
        # Bounded above the gateway's own idle deadline: a stream the gateway
        # abandons comes back as an error well before this, and a request that
        # outlives it is a hang worth cancelling rather than waiting out.
        timeout=90,
    )
    try:
        while not stop.is_set() and time.monotonic() < deadline:
            inflight["n"] += 1
            try:
                await _one_completion(
                    client,
                    env,
                    rng,
                    stats,
                    temperature=temperature,
                    retry_transient=retry_transient,
                )
            finally:
                inflight["n"] -= 1
            await asyncio.sleep(pause * (0.5 + rng.random()))
    finally:
        await client.close()


async def _one_completion(
    client: Any,
    env: Any,
    rng: random.Random,
    stats: ClientStats,
    *,
    temperature: float,
    retry_transient: int,
) -> None:
    for attempt in range(retry_transient + 1):
        stats.attempts += 1
        started = time.monotonic()
        first_token: float | None = None
        job_id: str | None = None
        delivered_chars = 0
        try:
            stream = await client.chat.completions.create(
                model=env.model,
                messages=[{"role": "user", "content": _prompt(rng)}],
                max_tokens=16,
                temperature=temperature,
                stream=True,
                stream_options={"include_usage": True},
            )
            async for chunk in stream:
                if first_token is None:
                    first_token = (time.monotonic() - started) * 1000
                cid = getattr(chunk, "id", None)
                if isinstance(cid, str) and cid.startswith("chatcmpl-"):
                    job_id = cid[len("chatcmpl-") :]
                if chunk.choices:
                    content = getattr(chunk.choices[0].delta, "content", None)
                    if content:
                        delivered_chars += len(content)
                if chunk.usage is not None:
                    stats.prompt_tokens += int(chunk.usage.prompt_tokens or 0)
                    stats.completion_tokens += int(chunk.usage.completion_tokens or 0)
            stats.ok += 1
            stats.total_ms.append((time.monotonic() - started) * 1000)
            if first_token is not None:
                stats.first_token_ms.append(first_token)
            return
        except Exception as exc:
            code = _error_code(exc)
            stats.record_error(code)
            if attempt < retry_transient and _is_transient(code):
                stats.retried += 1
                await asyncio.sleep(0.05 + rng.random() * 0.15)
                continue
            stats.failed += 1
            return
        finally:
            if job_id is not None:
                stats.note_delivery(job_id, delivered_chars)


# ── workers ─────────────────────────────────────────────────────────────────


@dataclass
class WorkerSlot:
    index: int
    info: Any
    api_key: str
    worker: PullWorker | None = None
    task: asyncio.Task | None = None
    kills: int = 0
    jobs: int = 0
    restarts: int = 0
    #: How often this node forges its output (0.0 = honest), and which owning
    #: account it parks under. A colluding pair shares one owner on purpose.
    cheater: float = 0.0
    owner: int = 0
    colluding: int | None = None
    heartbeat_task: asyncio.Task | None = None
    heartbeat_failures: int = 0
    heartbeat_error_types: dict[str, int] = field(default_factory=dict)

    @property
    def node_id(self) -> str:
        return str(self.info.identity.node_id)


async def _cheater_report(seed: Any, slots: list[WorkerSlot]) -> dict[str, Any]:
    """What the verification lane did to each node, cheater or honest (C7/C1)."""
    async with seed.pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT job_id, primary_node_id, verification_node_id,
                      tertiary_node_id, faulty_node_id, status, outcome,
                      created_at, completed_at
               FROM ai_verifications"""
        )
        nodes = await conn.fetch(
            """SELECT node_id, suspended, reputation, mismatch_events, review_reason
               FROM ai_nodes"""
        )
        failed = await conn.fetch(
            """SELECT subject, created_at FROM ai_audit_log
               WHERE event = 'node.verification_failed' ORDER BY id"""
        )
        strike_rows = await conn.fetch(
            """SELECT event, count(*) AS n FROM ai_audit_log
               WHERE event IN ('pull.start_timeout_strike',
                               'pull.start_timeout_no_strike')
               GROUP BY event"""
        )
        penalty_rows = await conn.fetch(
            """SELECT node_id, count(*) AS n FROM ai_verification_penalties
               GROUP BY node_id"""
        )
        canary_rows = await conn.fetch(
            "SELECT status, count(*) AS n FROM ai_canary_runs GROUP BY status"
        )
    state = {row["node_id"]: dict(row) for row in nodes}
    first_fail: dict[str, Any] = {}
    for row in failed:
        if row["subject"] and row["subject"] not in first_fail:
            first_fail[row["subject"]] = row["created_at"]
    by_node: dict[str, list[Any]] = {}
    for row in rows:
        for node_id in (
            row["primary_node_id"],
            row["verification_node_id"],
            row["tertiary_node_id"],
        ):
            if node_id:
                by_node.setdefault(node_id, []).append(row)
    per_node: dict[str, Any] = {}
    soles: list[dict[str, Any]] = []
    pair_escape = {"agreed": 0, "sampled": 0}
    honest = {
        "nodes": 0,
        "faults": 0,
        "suspended": 0,
        "penalties": 0,
        "penalty_events": 0,
    }
    strikes = {row["event"]: int(row["n"]) for row in strike_rows}
    penalty_events = {row["node_id"]: int(row["n"]) for row in penalty_rows}
    canaries = {row["status"]: int(row["n"]) for row in canary_rows}
    for slot in slots:
        node_id = slot.node_id
        mine = by_node.get(node_id, [])
        primary = [row for row in mine if row["primary_node_id"] == node_id]
        faults = sum(1 for row in mine if row["faulty_node_id"] == node_id)
        first_sample = min((row["created_at"] for row in mine), default=None)
        detected = first_fail.get(node_id)
        entry = {
            "kind": (
                "colluding-pair"
                if slot.colluding is not None
                else "cheater"
                if slot.cheater > 0
                else "honest"
            ),
            "owner": slot.owner,
            "jobs": slot.jobs,
            "sampled": len(mine),
            "as_primary": len(primary),
            "outcomes": dict(Counter(row["outcome"] for row in mine if row["outcome"])),
            "faults": faults,
            "forged": getattr(
                getattr(slot.info.agent, "backend", None), "forgeries", 0
            ),
            "detected": detected is not None,
            "seconds_to_detection": (
                round((detected - first_sample).total_seconds(), 1)
                if detected is not None and first_sample is not None
                else None
            ),
            "suspended": bool(state.get(node_id, {}).get("suspended")),
            "reputation": state.get(node_id, {}).get("reputation"),
            "review_reason": state.get(node_id, {}).get("review_reason"),
        }
        per_node[node_id] = entry
        if entry["kind"] == "cheater":
            soles.append(entry)
        if entry["kind"] == "colluding-pair":
            pair_escape["sampled"] += len(primary)
            pair_escape["agreed"] += sum(
                1 for row in primary if row["outcome"] == "agreed"
            )
        if entry["kind"] == "honest":
            honest["nodes"] += 1
            honest["faults"] += faults
            honest["penalties"] += 1 if detected else 0
            honest["penalty_events"] += penalty_events.get(node_id, 0)
            honest["suspended"] += 1 if entry["suspended"] else 0
    return {
        "per_node": per_node,
        "detection_rate_sole": (
            round(sum(1 for e in soles if e["detected"]) / len(soles), 3)
            if soles
            else None
        ),
        "seconds_to_detection": [
            e["seconds_to_detection"] for e in soles if e["detected"]
        ],
        "colluding_pair": {
            "sampled": pair_escape["sampled"],
            "agreed": pair_escape["agreed"],
            "escape_fraction": (
                round(pair_escape["agreed"] / pair_escape["sampled"], 3)
                if pair_escape["sampled"]
                else None
            ),
        },
        "honest": honest,
        "strikes": {
            "proven": strikes.get("pull.start_timeout_strike", 0),
            "unproven": strikes.get("pull.start_timeout_no_strike", 0),
        },
        "canaries": canaries,
    }


async def _start_worker(slot: WorkerSlot, env: Any) -> None:
    # Alternate the process each worker parks against: one process's park pool
    # is a per-process bound, and a soak that put every park on process 0 would
    # measure that bound rather than the system.
    port = env.ports[slot.index % len(env.ports)]
    slot.worker = SoakPullWorker(
        agent=slot.info.agent,
        coordinator_url=f"http://127.0.0.1:{port}",
        api_key=slot.api_key,
        backoff_base=0.2,
        backoff_max=4.0,
    )
    slot.task = asyncio.create_task(_supervise(slot, env))
    if slot.heartbeat_task is None or slot.heartbeat_task.done():
        slot.heartbeat_task = asyncio.create_task(_heartbeat(slot, env))


async def _heartbeat(slot: WorkerSlot, env: Any) -> None:
    """Run the shipping heartbeat loop for this node.

    ``WorkerAgent.enable_reporting`` only stores the credentials; the beats
    come from the worker entrypoint's own loop. Without it every node is
    dropped by the coordinator's liveness gate the moment the heartbeat window
    closes — measured at t=121 s in the first full soak, where 20 parks stayed
    up while every placement answered ``no_eligible_worker`` for 28 minutes.
    """
    port = env.ports[slot.index % len(env.ports)]
    while True:
        try:
            await worker_main._heartbeat_loop(
                slot.info.identity,
                slot.info.agent,
                coordinator_url=f"http://127.0.0.1:{port}",
                api_key=slot.api_key,
                interval_seconds=15,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            slot.heartbeat_failures += 1
            name = type(exc).__name__
            slot.heartbeat_error_types[name] = (
                slot.heartbeat_error_types.get(name, 0) + 1
            )
            logger.warning(
                "worker %s heartbeat failed (%s: %s); retrying",
                slot.index,
                name,
                str(exc)[:120],
            )
            await asyncio.sleep(min(10.0, 0.5 * slot.heartbeat_failures))


async def _supervise(slot: WorkerSlot, env: Any) -> None:
    """Keep a worker parked across the failures chaos produces.

    ``PullWorker.run`` lets an error from ``handle`` (a 429 while a restarted
    coordinator sheds load, a read error while Redis comes back) escape and
    then stops for good. In a soak that would quietly reduce the worker fleet
    after the first outage, so the supervisor restarts the same worker object
    (same identity, same node) and counts it. The kill chaos cancels this task,
    which is why cancellation is re-raised rather than retried.
    """
    while True:
        try:
            await slot.worker.run()
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            slot.restarts += 1
            logger.warning(
                "pull worker %s exited on %s; restart %s",
                slot.index,
                type(exc).__name__,
                slot.restarts,
            )
            await asyncio.sleep(min(5.0, 0.2 * slot.restarts))
            if slot.worker is None or slot.task is None:
                return


async def _kill_worker(slot: WorkerSlot, *, chaos: bool = True) -> None:
    if chaos:
        slot.kills += 1
    if slot.worker is not None:
        # Keep the count across restarts: a replacement worker starts at zero.
        slot.jobs += slot.worker.jobs
        slot.worker.stop()
    if slot.task is not None:
        slot.task.cancel()
        await asyncio.gather(slot.task, return_exceptions=True)
    slot.worker = None
    slot.task = None


class CheatingBackend:
    """An EchoBackend that forges its output with probability ``probability``.

    Verification compares independent executions of the same deterministic
    request, so a node only "cheats" if the same prompt can produce a different
    output. The corruption is deterministic per ``(salt, call index)`` so a run
    can be replayed, and two backends sharing a salt forge *identically* — which
    is exactly the colluding pair an owner-distinct pairing rule must make
    unprofitable rather than detectable.
    """

    name = "dev-stub-cheater"

    def __init__(self, *, probability: float, salt: str) -> None:
        from app.ai.worker import EchoBackend

        self.inner = EchoBackend(allow=True)
        self.probability = probability
        self.salt = salt
        self.calls = 0
        self.last_usage: dict[str, int] = {}
        self.last_transcript: tuple[Any, ...] = ()
        self.forgeries = 0

    @property
    def transcript_source(self) -> str:
        return "simulated"

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int,
        temperature: float,
        top_p: float,
        stop: list[str],
    ):
        cheat = random.Random(f"{self.salt}:{self.calls}").random() < self.probability
        self.calls += 1
        if cheat:
            self.forgeries += 1
        index = 0
        async for chunk in self.inner.stream(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            stop=stop,
        ):
            if cheat and index == 0:
                yield f"forged[{model}]: {chunk}"
            else:
                yield chunk
            index += 1
        self.last_usage = dict(self.inner.last_usage)
        records = list(self.inner.last_transcript)
        if cheat and records:
            # The receipt digest is built over the transcript, so a cheater that
            # only altered text would still publish the honest commitment.
            from dataclasses import replace

            first = records[0]
            records[0] = replace(first, token_id=(first.token_id + 1) % 32_000)
        self.last_transcript = tuple(records)


def _worker_plan(args: argparse.Namespace, keys: list[str]) -> list[dict[str, Any]]:
    """Decide each worker's owner, and whether it forges (C7/C1).

    Honest workers all park under the first account; each 100%-or-intermittent
    cheater gets an owner of its own; a colluding pair shares one owner so the
    owner-distinct pairing rule — not a hash comparison — is what has to stop it.
    """
    owners = len(keys)
    cheaters = min(args.cheaters, args.workers)
    pairs = min(args.colluding_pairs, max(0, (args.workers - cheaters) // 2))
    if 1 + cheaters + pairs > owners:
        raise SystemExit(
            f"--owners {owners} cannot host {cheaters} cheater owners and {pairs} "
            "colluding pair(s) beside the honest account"
        )
    probs = [
        float(part)
        for part in str(getattr(args, "cheat_probs", "")).split(",")
        if part.strip()
    ]
    if not probs:
        probs = [float(args.cheat_prob)]
    plan: list[dict[str, Any]] = []
    for index in range(args.workers):
        if index < cheaters:
            plan.append(
                {
                    "key": keys[1 + index],
                    "owner": 1 + index,
                    "cheat": probs[index % len(probs)],
                    "salt": "sole" if args.cheat_shared_salt else f"sole-{index}",
                    "colluding": None,
                }
            )
        elif index < cheaters + 2 * pairs:
            pair = (index - cheaters) // 2
            plan.append(
                {
                    "key": keys[1 + cheaters + pair],
                    "owner": 1 + cheaters + pair,
                    "cheat": 1.0,
                    "salt": f"pair-{pair}",
                    "colluding": pair,
                }
            )
        else:
            plan.append(
                {
                    "key": keys[0],
                    "owner": 0,
                    "cheat": 0.0,
                    "salt": None,
                    "colluding": None,
                }
            )
    return plan


async def _seed_canaries(seed: Any, model: str, bank_file: str | None = None) -> str:
    """Register two confirmed known-answer probes for the stub model.

    C10/C-PRIV: the probes travel through the *private bank file* and the same
    loader a deployment uses, so the soak exercises the real path and its
    artifacts never carry a production prompt. The file is written outside the
    repository (``--canary-bank-file``, else the configured private path's
    directory) because a bank inside the tree is a bank a cheater can read.

    The stub backend is deterministic, so the accepted hash can be computed
    here exactly as an honest worker digests its stream: the echo text without
    separators. A cheater prepends ``forged[...]``, which is what the canary
    must catch without a majority (C8/V2b, V3).

    Two probes, not one: a mismatch schedules a re-probe with a *different*
    confirmed probe, and a registry holding only one can never confirm a
    failure -- the L4 soak otherwise measured 11 cheater mismatches and 11
    ``canary.no_alternate_probe`` rows, i.e. no strikes.
    """
    from app.ai.canaries import SYNTHETIC_CANARY_PROBES
    from app.ai.canary_bank import (
        BANK_PATH_ENV,
        DEFAULT_BANK_PATH,
        ensure_outside_repository,
        install_from_path,
        parse_bank,
    )

    destination = Path(
        bank_file
        or os.environ.get(BANK_PATH_ENV)
        or (DEFAULT_BANK_PATH.parent / "soak_canary_bank.json")
    )
    destination = ensure_outside_repository(destination)
    document: dict[str, Any] = {"model_id": model, "probes": []}
    expected = ""
    for spec in SYNTHETIC_CANARY_PROBES:
        prompt = spec.messages[0]["content"]
        expected = hashlib.sha256(f"echo[{model}]: {prompt}".encode()).hexdigest()
        document["probes"].append(
            {
                "probe_id": spec.probe_id,
                "messages": [dict(message) for message in spec.messages],
                "max_tokens": spec.max_tokens,
                "accepted": {expected: ["engine-a", "engine-b"]},
            }
        )
    bank = parse_bank(document)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(document, indent=2), encoding="utf-8")
    os.chmod(destination, 0o600)
    await install_from_path(seed.coordinator, destination)
    print(
        f"canary bank: {len(bank.probes)} probes loaded from a private file "
        f"(path not printed)"
    )
    return expected


async def _owner_account(seed: Any, label: str) -> str:
    """One more owning account, so verification pairing has distinct owners."""
    from app.ai.keyring import KeyRing
    from app.ai.service import Coordinator
    from app.ai.store import PostgresStore

    coordinator = Coordinator(
        store=PostgresStore(seed.pool, seed.settings),
        keyring=KeyRing.generate(f"soak-{label}"),
        settings=seed.settings,
    )
    account = str(uuid.uuid4())
    async with seed.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'x')",
            uuid.UUID(account),
            f"{label}-{account}@example.test",
        )
    api_key = await coordinator.provision_api_key(
        account, scopes=("inference", "worker")
    )
    await coordinator.store.credit(
        account,
        100_000_000,
        source=f"soak:{label}",
        idempotency_key=f"soak-{label}-{account}",
        kind="credit_purchase",
    )
    return api_key


async def _age_owners(seed: Any, seconds: int) -> int:
    """Make every soak owner verified and old enough for the Sybil gate (L4).

    The gate reads ``users.verified`` and ``ai_accounts.created_at``, so aging
    the accounts here exercises the production eligibility query instead of
    switching the gate off.
    """
    if seconds <= 0:
        return 0
    async with seed.pool.acquire() as conn:
        await conn.execute("UPDATE users SET verified = TRUE")
        await conn.execute(
            """UPDATE ai_accounts
               SET created_at = created_at - make_interval(secs => $1)""",
            float(seconds),
        )
        row = await conn.fetchrow("SELECT COUNT(*) AS n FROM ai_accounts")
    return int(row["n"])


async def _nodes_by_owner(seed: Any) -> dict[str, int]:
    async with seed.pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT owner_id, COUNT(*) AS n FROM ai_nodes GROUP BY owner_id"""
        )
    return {
        ("null" if row["owner_id"] is None else str(row["owner_id"])): int(row["n"])
        for row in rows
    }


# ── chaos ───────────────────────────────────────────────────────────────────


async def _chaos(
    args: argparse.Namespace,
    env: Any,
    slots: list[WorkerSlot],
    *,
    started: float,
    stop: asyncio.Event,
    events: list[dict[str, Any]],
    overrides: dict[str, str],
    logs: ProcLogs,
) -> None:
    rng = random.Random(4242)
    # S-c wants a quiet half before the same chaos: the delay is a schedule
    # offset, not a different chaos profile.
    chaos_start = started + args.chaos_after
    next_kill = max(started + args.kill_interval, chaos_start + args.kill_interval)
    coordinator_done = False
    redis_done = False
    while not stop.is_set():
        now = time.monotonic()
        elapsed = now - started
        if (
            args.redis_restart_at
            and not redis_done
            and elapsed >= args.chaos_after + args.duration * args.redis_restart_at
        ):
            redis_done = True
            events.append(await _restart_redis(args, elapsed))
        if (
            args.coordinator_restart_at
            and not coordinator_done
            and elapsed
            >= args.chaos_after + args.duration * args.coordinator_restart_at
        ):
            coordinator_done = True
            events.append(
                await _restart_coordinator(
                    args, env, elapsed, overrides=overrides, logs=logs
                )
            )
        if args.kill_interval and now >= next_kill:
            next_kill = now + args.kill_interval
            slot = rng.choice(slots)
            await _kill_worker(slot)
            events.append(
                {
                    "kind": "worker_kill",
                    "at": round(elapsed, 1),
                    "worker": slot.index,
                    "node_id": slot.node_id,
                    "kills": slot.kills,
                }
            )
            await asyncio.sleep(rng.uniform(0.5, 2.5))
            await _start_worker(slot, env)
        await asyncio.sleep(0.2)


async def _restart_coordinator(
    args: argparse.Namespace,
    env: Any,
    elapsed: float,
    *,
    overrides: dict[str, str],
    logs: ProcLogs,
) -> dict[str, Any]:
    index = 1 if len(env.procs) > 1 else 0
    port = env.ports[index]
    events: dict[str, Any] = {
        "kind": "coordinator_restart",
        "at": round(elapsed, 1),
        "port": port,
    }
    try:
        real._stop(env.procs[index])
        await asyncio.sleep(1.0)
        env.procs[index] = real._start(
            port,
            pool_size=args.park_pool_size,
            key_file=env.key_file,
            profiles_json=env.profile,
            artifact_dir=env.artifact_dir,
            idle_seconds=args.idle_seconds,
            overrides=overrides,
        )
        logs.watch(env.procs[index], f"coordinator_{index}")
        await real._ready(port, env.procs[index])
        events["ok"] = True
    except Exception as exc:
        events["ok"] = False
        events["error"] = type(exc).__name__
    return events


async def _restart_redis(args: argparse.Namespace, elapsed: float) -> dict[str, Any]:
    """Restart the Redis server the soak uses, if the operator allowed it.

    ``--redis-container none`` means "do not touch a server this script does not
    own": the report then says the step was not performed rather than pretending
    the run survived one.
    """
    event: dict[str, Any] = {
        "kind": "redis_restart",
        "at": round(elapsed, 1),
        "container": args.redis_container,
    }
    if not args.redis_container or args.redis_container == "none":
        event["ok"] = None
        event["skipped"] = "no container given"
        return event
    import subprocess

    requested = time.monotonic()
    result = await asyncio.to_thread(
        subprocess.run,
        ["docker", "restart", args.redis_container],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    event["ok"] = result.returncode == 0
    if result.returncode != 0:
        event["error"] = (result.stderr or result.stdout).strip()[:300]
    deadline = requested + 60
    base = args.redis_url.rstrip("/").rpartition("/")[0]
    while time.monotonic() < deadline:
        clients, _parks = await _redis_counts(f"{base}/{args.redis_db}", f"{base}/0")
        if clients is not None:
            event["recovered_after_seconds"] = round(time.monotonic() - requested, 1)
            break
        await asyncio.sleep(0.5)
    else:
        event["recovered_after_seconds"] = None
    return event


# ── sampling ────────────────────────────────────────────────────────────────


async def _sampler(
    args: argparse.Namespace,
    env: Any,
    *,
    started: float,
    stop: asyncio.Event,
    samples: list[Sample],
    stats: ClientStats,
    inflight: dict[str, int],
    events: list[dict[str, Any]],
) -> None:
    base = args.redis_url.rstrip("/").rpartition("/")[0]
    pull_url = f"{base}/{args.redis_db + 1}"
    while not stop.is_set():
        clients, parks, roles = await _redis_counts(args.redis_url, pull_url)
        rss = {}
        for index, process in enumerate(env.procs):
            value = _rss_kb(process.pid) if process.poll() is None else None
            rss[f"coordinator_{index}"] = value if value is not None else 0
        phase = next(
            (
                event["kind"]
                for event in reversed(events)
                if event["at"] >= (time.monotonic() - started) - args.sample_interval
                and event["kind"]
                in {"worker_kill", "coordinator_restart", "redis_restart"}
            ),
            "steady",
        )
        samples.append(
            Sample(
                at=time.monotonic() - started,
                phase=phase,
                redis_clients=clients,
                parks=parks,
                rss_kb=rss,
                inflight=inflight["n"],
                ok=stats.ok,
                failed=stats.failed,
                redis_roles=roles,
            )
        )
        await asyncio.sleep(args.sample_interval)


# ── database report ─────────────────────────────────────────────────────────


#: The ledger kinds a settled customer job produces. Exactly one row per
#: (job, kind) is correct; a second row means the job was settled twice.
CUSTOMER_SETTLEMENT_KINDS = ("job_compute", "job_seeder", "job_platform")


async def duplicate_counts(conn: Any) -> dict[str, int]:
    """Split duplicated ledger rows into money bugs and expected re-runs.

    A customer job is executed once, so its settlement postings must be unique
    per kind and its compute must be paid to exactly one node. A verification
    sample, by contrast, is re-executed on purpose: a targeted canary, a
    third verifier or an extra run each pay ``verification_compute`` under the
    *customer's* job id with its own ``verification:{run}:compute`` key, to a
    different verifier. Grouping by ``(job_id, kind)`` alone therefore reported
    every extra verifier as a duplicate execution (C9 printed 20); the two
    cases are counted separately here and only the customer one is a failure.
    """
    customer = await conn.fetchrow(
        """SELECT COUNT(*) AS n FROM (
               SELECT job_id FROM ai_ledger_entries
               WHERE job_id IS NOT NULL AND kind = ANY($1::text[])
               GROUP BY job_id, kind HAVING COUNT(*) > 1) g""",
        list(CUSTOMER_SETTLEMENT_KINDS),
    )
    split_paid = await conn.fetchrow(
        """SELECT COUNT(*) AS n FROM (
               SELECT job_id FROM ai_ledger_entries
               WHERE job_id IS NOT NULL AND kind = 'job_compute'
               GROUP BY job_id HAVING COUNT(DISTINCT credit_account) > 1) g"""
    )
    verification = await conn.fetchrow(
        """SELECT COUNT(*) AS jobs, COALESCE(SUM(n), 0) AS postings FROM (
               SELECT job_id, COUNT(*) AS n FROM ai_ledger_entries
               WHERE job_id IS NOT NULL AND kind = 'verification_compute'
               GROUP BY job_id HAVING COUNT(*) > 1) g"""
    )
    receipts = await conn.fetchrow(
        """SELECT COUNT(*) AS n FROM (
               SELECT job_id FROM ai_receipts
               GROUP BY job_id, kind HAVING COUNT(*) > 1) g"""
    )
    return {
        "customer_duplicate_executions": int(customer["n"]),
        "customer_split_paid_jobs": int(split_paid["n"]),
        "verification_reexecutions": int(verification["jobs"]),
        "verification_reexecution_postings": int(verification["postings"]),
        "duplicate_receipts": int(receipts["n"]),
    }


def duplicate_gate(counts: dict[str, int]) -> bool:
    """True only when no customer job was executed or paid twice."""
    return (
        counts["customer_duplicate_executions"] == 0
        and counts["customer_split_paid_jobs"] == 0
        and counts["duplicate_receipts"] == 0
    )


# ── carried aggregations (C10/F1) ───────────────────────────────────────────


def _percentile_block(values: list[float]) -> dict[str, Any]:
    return {
        "p50": _percentile(values, 0.50),
        "p95": _percentile(values, 0.95),
        "p99": _percentile(values, 0.99),
        "n": len(values),
    }


def deferral_summary(
    rows: list[dict[str, Any]], *, honest_nodes: set[str] | None = None
) -> dict[str, Any]:
    """R9: how often a receipt waited for the gateway's count, and for how long.

    ``rows`` are per-job: the first ``job.settlement_deferred`` audit row (the
    moment the receipt arrived without a measurement), the first
    ``job.gateway_measured`` row (when the count landed, if it ever did), the
    job's final status, the receipt's claimed output and what was actually billed.

    A cap below the receipt's claim is the R9 rule doing its job on a worker that
    overclaimed, so only honest nodes count towards the loss this reports: F1
    requires that number to be 0. ``honest_nodes=None`` means "every node is
    honest", which is the right reading for a soak that seeded no cheaters.

    Only a settled job can be a cap. A job that failed before settlement (the
    first S-a run's five: ``pull.early_fail`` after chaos killed their worker)
    billed 0 because the gateway delivered 0, so its ``charged < claimed`` is a
    correct zero, not output lost below the receipt; the rows still count in
    the deferral tallies above.
    """
    delays: list[float] = []
    capped: list[dict[str, Any]] = []
    for row in rows:
        deferred_at = row.get("deferred_at")
        measured_at = row.get("measured_at")
        if deferred_at is not None and measured_at is not None:
            delay = (measured_at - deferred_at).total_seconds()
            if delay >= 0:
                delays.append(delay)
        claimed = row.get("receipt_output_tokens")
        charged = row.get("charged_output_tokens")
        if (
            row.get("job_status") == "settled"
            and claimed is not None
            and charged is not None
            and int(charged) < int(claimed)
        ):
            capped.append(row)
    honest_capped = [
        row
        for row in capped
        if honest_nodes is None or str(row.get("node_id")) in honest_nodes
    ]
    # C12/Z2: a cap below the receipt is either a measured shortfall -- the
    # customer received fewer tokens than the worker signed for, or received
    # nothing at all while the gateway measured nothing -- or a cap with no
    # measurement to stand on: the count was absent at settlement (and the
    # client did receive content) or arrived after the job had already been
    # settled at zero output. The first is R9 working and reported; the second
    # must be 0.
    capped_by_customer_shortfall: list[str] = []
    capped_by_missing_measurement: list[str] = []
    for row in honest_capped:
        measured = row.get("gateway_output_tokens")
        measured_at = row.get("measured_at")
        settled_at = row.get("settled_at")
        late = (
            measured is not None
            and measured_at is not None
            and settled_at is not None
            and measured_at > settled_at
        )
        delivered = row.get("client_delivered_chars")
        measured_shortfall = (measured is not None and not late) or (
            delivered is not None and int(delivered) == 0
        )
        if measured_shortfall:
            capped_by_customer_shortfall.append(str(row.get("job_id")))
        else:
            capped_by_missing_measurement.append(str(row.get("job_id")))
    return {
        "jobs_deferred": len(rows),
        "jobs_measured_after_deferral": len(delays),
        "jobs_closed_without_measurement": len(rows) - len(delays),
        "deferral_to_measurement_seconds": _percentile_block(delays),
        "jobs_with_output_capped_below_receipt": len(capped),
        "honest_jobs_with_output_capped_below_receipt": len(honest_capped),
        "honest_capped_job_ids": [str(row.get("job_id")) for row in honest_capped][:10],
        "capped_by_customer_shortfall": len(capped_by_customer_shortfall),
        "capped_by_missing_measurement": len(capped_by_missing_measurement),
        "missing_measurement_job_ids": capped_by_missing_measurement[:10],
    }


def coverage_summary(
    rows: list[dict[str, Any]], *, floor_fraction: float | None = None
) -> dict[str, Any]:
    """D2: samples taken, samples completed, and why the rest were lost.

    ``floor_fraction`` is the reserved-verification-floor setting the run used
    (``None`` = the app default was left alone), so a floor-on row and a
    floor-off row can never be confused in the comparison.
    """
    sampled = 0
    by_status: dict[str, int] = {}
    lost: dict[str, int] = {}
    for row in rows:
        count = int(row["n"])
        status = str(row.get("status") or "unknown")
        sampled += count
        by_status[status] = by_status.get(status, 0) + count
        if status == "lost_sample":
            reason = str(row.get("reason") or "unspecified")[:48]
            lost[reason] = lost.get(reason, 0) + count
    completed = by_status.get("completed", 0)
    # F1-b: a sample that the scheduler refused because the request could not be
    # reproduced (temperature != 0) was never eligible for verification. Keeping
    # it in the denominator made a run at temperature 1.0 report 0 % coverage
    # instead of saying it sampled nothing verifiable.
    skipped_nondeterministic = by_status.get("skipped_nondeterministic", 0)
    return {
        "reserved_floor_fraction": floor_fraction,
        "reserved_floor_enabled": (
            None if floor_fraction is None else floor_fraction > 0
        ),
        "sampled": sampled,
        "eligible": sampled - skipped_nondeterministic,
        "skipped_nondeterministic": skipped_nondeterministic,
        "all_samples_skipped": bool(
            sampled and completed == 0 and skipped_nondeterministic == sampled
        ),
        "completed": completed,
        "completed_pct": (round(100.0 * completed / sampled, 1) if sampled else None),
        "lost": sum(lost.values()),
        "lost_by_reason": dict(sorted(lost.items())),
        "by_status": dict(sorted(by_status.items())),
    }


def sampling_verdict(coverage: dict[str, Any], temperature: float) -> str | None:
    """F1-b: why a run's coverage number is unusable, or ``None`` when it is.

    A soak whose every verification sample was refused as non-reproducible has
    not measured coverage at all — reporting "0 %" would read as a product
    result when it is a harness result. The caller prints this and fails the run.
    """
    if not coverage.get("all_samples_skipped"):
        return None
    return (
        "every verification sample was skipped as skipped_nondeterministic "
        f"({coverage.get('sampled', 0)} samples) at temperature {temperature}. "
        "This run proves nothing about D2 coverage; re-run with --temperature 0."
    )


CHAOS_KINDS = ("worker_kill", "coordinator_restart", "redis_restart")


def park_recovery(
    events: list[dict[str, Any]],
    samples: list[Sample],
    *,
    workers: int,
    kinds: tuple[str, ...] = CHAOS_KINDS,
) -> list[dict[str, Any]]:
    """Seconds from each chaos event until the living fleet is serving again.

    C11/B3: recovery is ``placeable OR busy >= 90 % of alive``, where alive is
    ``workers - worker_kills so far`` and a pull worker is either parked (a free
    slot, i.e. placeable) or busy with a job. Measured against the fleet alive
    *at that moment*, so a kill lowers the target with the fleet.

    Two numbers are reported for every event, because at 2.5x oversubscription
    they answer different questions:

    * ``recovered`` / ``seconds`` — liveness: the workers are working or free
      again, not stuck in a half-dead state. ``busy`` is derived as
      ``alive - parked`` because the sampler reads the park count only; a worker
      that is neither parked nor busy would show up here.
    * ``parked_recovered`` / ``parked_seconds`` — idle capacity: 90 % of the
      fleet parked. S-b at 50 clients cannot satisfy this while customers use
      the fleet, so it says False by design rather than after 45.5 s of a busy
      fleet (the C10 definition) or 137.5 s of a lull (the one before it).

    The interval is event-to-recovery: only samples strictly after the event can
    satisfy it. ``pre_parks`` is kept as context, not as the reference level.
    """
    ordered = sorted(
        (sample for sample in samples if sample.parks is not None),
        key=lambda sample: sample.at,
    )
    kill_times = sorted(
        float(event["at"])
        for event in events
        if str(event.get("kind") or "") == "worker_kill"
    )
    rows: list[dict[str, Any]] = []
    for event in events:
        kind = str(event.get("kind") or "")
        if kind not in kinds:
            continue
        at = float(event["at"])
        before = [sample for sample in ordered if sample.at <= at]
        if not before:
            continue
        pre = int(before[-1].parks or 0)
        kills_at_event = sum(1 for killed in kill_times if killed <= at)
        alive_at_event = max(1, int(workers) - kills_at_event)
        target_at_event = math.ceil(0.9 * alive_at_event)

        def split(sample: Sample) -> tuple[int, int, int]:
            alive = max(1, int(workers) - sum(1 for k in kill_times if k <= sample.at))
            parked = max(0, min(alive, int(sample.parks or 0)))
            busy = max(0, alive - parked)
            return alive, parked, busy

        def recovered(sample: Sample) -> bool:
            alive, parked, busy = split(sample)
            return parked + busy >= math.ceil(0.9 * alive)

        def parked_recovered(sample: Sample) -> bool:
            alive, parked, _busy = split(sample)
            return parked >= math.ceil(0.9 * alive)

        after = [sample for sample in ordered if sample.at > at and recovered(sample)]
        parked_after = [
            sample for sample in ordered if sample.at > at and parked_recovered(sample)
        ]
        rows.append(
            {
                "kind": kind,
                "at": at,
                "pre_parks": pre,
                "alive_workers": alive_at_event,
                "target_placeable": target_at_event,
                "target_parks": target_at_event,
                "recovered_at": round(after[0].at, 1) if after else None,
                "seconds": round(after[0].at - at, 1) if after else None,
                "recovered": bool(after),
                "parked_recovered_at": (
                    round(parked_after[0].at, 1) if parked_after else None
                ),
                "parked_seconds": (
                    round(parked_after[0].at - at, 1) if parked_after else None
                ),
                "parked_recovered": bool(parked_after),
            }
        )
    return rows


async def deferral_stats(
    conn: Any,
    *,
    honest_nodes: set[str] | None = None,
    delivered: dict[str, int] | None = None,
) -> dict[str, Any]:
    """R9 rows for one database: the deferrals, their delays and their losses.

    ``delivered`` is the soak client's own map of job id to content characters
    received; when it is given, a cap with no measurement at settlement is only
    a shortfall if the client received nothing for that job.
    """
    rows = await conn.fetch(
        """WITH deferred AS (
               SELECT subject AS job_id,
                      MIN(created_at) AS deferred_at,
                      MAX((detail->>'receipt_output_tokens')::int)
                          AS receipt_output_tokens
               FROM ai_audit_log
               WHERE event = 'job.settlement_deferred' AND subject IS NOT NULL
               GROUP BY subject
           ), measured AS (
               SELECT subject AS job_id, MIN(created_at) AS measured_at,
                      MAX(CASE WHEN event = 'job.gateway_measured'
                               THEN (detail->>'completion_tokens')::int END)
                          AS gateway_output_tokens
               FROM ai_audit_log
               WHERE event IN ('job.gateway_measured', 'job.settlement_deferred')
                 AND subject IS NOT NULL
               GROUP BY subject
           )
           SELECT d.job_id, j.node_id, d.deferred_at, m.measured_at, j.status AS job_status,
                  d.receipt_output_tokens, j.output_tokens AS charged_output_tokens,
                  j.settled_at, m.gateway_output_tokens
           FROM deferred d
           LEFT JOIN measured m ON m.job_id = d.job_id
           LEFT JOIN ai_jobs j ON j.job_id = d.job_id"""
    )
    enriched = []
    for row in rows:
        item = dict(row)
        item["client_delivered_chars"] = (
            None if delivered is None else delivered.get(str(item["job_id"]), 0)
        )
        enriched.append(item)
    summary = deferral_summary(enriched, honest_nodes=honest_nodes)
    summary["zero_output_closures"] = int(
        await conn.fetchval(
            """SELECT COUNT(*) FROM ai_audit_log
               WHERE event = 'job.billing_review'
                 AND detail->>'reason' LIKE '%gateway_output_unmeasured%'"""
        )
        or 0
    )
    summary["late_measurement_flags"] = int(
        await conn.fetchval(
            """SELECT COUNT(*) FROM ai_audit_log
               WHERE event = 'job.billing_review'
                 AND detail->>'reason' LIKE '%gateway_measured_after_settlement%'"""
        )
        or 0
    )
    return summary


async def verification_coverage(
    conn: Any, *, floor_fraction: float | None = None
) -> dict[str, Any]:
    rows = await conn.fetch(
        """SELECT status, COALESCE(reason, '') AS reason, COUNT(*) AS n
           FROM ai_verifications GROUP BY 1, 2"""
    )
    return coverage_summary([dict(row) for row in rows], floor_fraction=floor_fraction)


async def _db_report(
    pool: Any,
    *,
    sweep_ttl: int,
    pull_redis_url: str,
    floor_fraction: float | None = None,
    honest_nodes: set[str] | None = None,
    delivered: dict[str, int] | None = None,
) -> dict[str, Any]:
    from app.ai.config import AISettings
    from app.ai.keyring import KeyRing
    from app.ai.pull import PullStore
    from app.ai.service import Coordinator
    from app.ai.store import PostgresStore

    settings = AISettings(environment="development", api_key_pepper="soak-pepper")
    store = PostgresStore(pool, settings)
    pull = PullStore.from_url(pull_redis_url, settings)
    coordinator = Coordinator(
        store=store,
        keyring=KeyRing.generate("soak-sweep"),
        settings=settings,
        pull_store=pull,
    )
    sweeps = 0
    expired: list[str] = []
    try:
        for _ in range(5):
            found = await store.expire_stale_jobs(ttl_seconds=sweep_ttl)
            found += [
                job_id
                for job_id in await pull.stale_unstarted(
                    settings.pull_start_timeout_seconds
                )
                if await coordinator.fail_pull_job(job_id, "pull_start_timeout")
            ]
            sweeps += 1
            expired.extend(found)
            if not found:
                break
    finally:
        await pull.redis.aclose()

    async with pool.acquire() as conn:
        by_status = {
            row["status"]: int(row["n"])
            for row in await conn.fetch(
                "SELECT status, COUNT(*) AS n FROM ai_jobs GROUP BY status"
            )
        }
        hold = await conn.fetchrow(
            """SELECT COUNT(*) AS n, COALESCE(SUM(amount_micro), 0) AS total
               FROM ai_holds WHERE status = 'open'"""
        )
        counts = await duplicate_counts(conn)
        ledger = await conn.fetchrow(
            """SELECT COUNT(*) AS entries,
                      COALESCE(SUM(amount_micro), 0) AS total,
                      COUNT(DISTINCT account) AS accounts
               FROM (
                   SELECT amount_micro, debit_account AS account FROM ai_ledger_entries
                   UNION ALL
                   SELECT amount_micro, credit_account FROM ai_ledger_entries
               ) postings"""
        )
        settled = await conn.fetchrow(
            """SELECT COUNT(*) AS n, COALESCE(SUM(total_micro), 0) AS total
               FROM ai_jobs WHERE status = 'settled'"""
        )
        verification = await conn.fetch(
            "SELECT status, COUNT(*) AS n FROM ai_verifications GROUP BY status"
        )
        deferrals = await deferral_stats(
            conn, honest_nodes=honest_nodes, delivered=delivered
        )
        coverage = await verification_coverage(conn, floor_fraction=floor_fraction)
    return {
        "sweep": {"passes": sweeps, "expired": len(expired)},
        "jobs_by_status": dict(sorted(by_status.items())),
        "settled_jobs": int(settled["n"]),
        "settled_micro": int(settled["total"]),
        "open_holds": int(hold["n"]),
        "open_hold_micro": int(hold["total"]),
        "customer_duplicate_executions": counts["customer_duplicate_executions"],
        "customer_split_paid_jobs": counts["customer_split_paid_jobs"],
        "verification_reexecutions": counts["verification_reexecutions"],
        "verification_reexecution_postings": counts[
            "verification_reexecution_postings"
        ],
        "duplicate_receipts": counts["duplicate_receipts"],
        "duplicate_gate": duplicate_gate(counts),
        "ledger_entries": int(ledger["entries"]),
        "ledger_micro": int(ledger["total"]),
        "ledger_accounts": int(ledger["accounts"]),
        "verifications_by_status": {
            row["status"]: int(row["n"]) for row in verification
        },
        "deferrals": deferrals,
        "verification_coverage": coverage,
    }


# ── main ────────────────────────────────────────────────────────────────────


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    base_dsn = args.database_url or os.environ.get("TEST_POSTGRES_URL")
    redis_base = args.redis_url or os.environ.get("TEST_REDIS_URL")
    if not base_dsn or not redis_base:
        raise SystemExit(
            "--database-url and --redis-url are required "
            "(or set TEST_POSTGRES_URL / TEST_REDIS_URL)"
        )
    args.redis_url = redis_base
    base_redis = redis_base.rstrip("/").rpartition("/")[0]
    app_redis = f"{base_redis}/{args.redis_db}"
    pull_redis = f"{base_redis}/{args.redis_db + 1}"

    database, dsn = await _create_scratch(base_dsn)
    # The real-app helpers read these module globals at call time.
    real.DSN = dsn
    real.APP_REDIS_DB = app_redis
    real.PULL_REDIS_DB = pull_redis
    real.PEPPER = f"soak-pepper-{uuid.uuid4().hex[:8]}"

    overrides = {
        # 50 clients against two accounts: the per-key concurrency cap is a
        # customer protection, not what this soak is measuring.
        "TCDN_AI_MAX_CONCURRENT_JOBS_PER_KEY": "64",
        "TCDN_AI_VERIFICATION_SAMPLE_PCT": str(args.verification_sample_pct),
        "TCDN_AI_PULL_PARK_TTL_SECONDS": str(args.park_ttl_seconds),
        "TCDN_AI_PULL_QUEUE_TTL_SECONDS": str(args.queue_ttl_seconds),
        "TCDN_AI_RATE_LIMIT_PER_MINUTE": "100000",
        "TCDN_AI_RATE_LIMIT_BURST": "100000",
        # Canaries every 30 s so a ten-minute soak still gets probes; F1 asks for
        # the DEFAULT schedule instead (no override at all), so this is opt-in.
        "RATE_LIMIT_GLOBAL": "1000000",
    }
    if args.canary_schedule == "fast":
        overrides["TCDN_AI_CANARY_INTERVAL_SECONDS"] = "30"
        overrides["TCDN_AI_CANARY_DISPATCH_BATCH"] = "4"
    if args.reserved_floor_fraction is not None:
        overrides["TCDN_AI_VERIFICATION_RESERVED_SLOTS_FRACTION"] = str(
            args.reserved_floor_fraction
        )
    seed = await real._seed()
    env = await real._boot(
        seed,
        count=2,
        pool_size=args.park_pool_size,
        idle_seconds=args.idle_seconds,
        overrides=overrides,
    )
    if args.canaries:
        await _seed_canaries(seed, env.model, args.canary_bank_file)
    logs = ProcLogs()
    for index, process in enumerate(env.procs):
        logs.watch(process, f"coordinator_{index}")
    receipt_log = ReceiptFailureLog(level=logging.WARNING)
    worker_logger = logging.getLogger("app.ai.worker")
    worker_logger.addHandler(receipt_log)
    events: list[dict[str, Any]] = []
    samples: list[Sample] = []
    stats = ClientStats()
    inflight = {"n": 0}
    stop = asyncio.Event()
    report: dict[str, Any] = {
        "database": database,
        "started_at": time.time(),
        "config": {
            "workers": args.workers,
            "clients": args.clients,
            "duration_seconds": args.duration,
            "park_pool_size": args.park_pool_size,
            "idle_seconds": args.idle_seconds,
            "verification_sample_pct": args.verification_sample_pct,
            "temperature": args.temperature,
            "kill_interval": args.kill_interval,
            "redis_container": args.redis_container,
            "coordinator_restart_at": args.coordinator_restart_at,
            "redis_restart_at": args.redis_restart_at,
        },
    }
    try:
        # One owning account per independent operator: honest workers share the
        # first, each cheater gets its own, and a colluding pair shares one on
        # purpose (C7/C1).
        keys = [env.api_key]
        for owner_index in range(1, max(2, args.owners)):
            keys.append(await _owner_account(seed, label=f"owner-{owner_index}"))
        if args.age_owners_seconds:
            report["owners_aged"] = await _age_owners(seed, args.age_owners_seconds)
        plan = _worker_plan(args, keys)
        slots: list[WorkerSlot] = []
        for index, spot in enumerate(plan):
            backend = None
            if spot["cheat"] > 0:
                backend = CheatingBackend(
                    probability=spot["cheat"], salt=str(spot["salt"])
                )
            info = await _register(env, api_key=spot["key"], backend=backend)
            slots.append(
                WorkerSlot(
                    index=index,
                    info=info,
                    api_key=spot["key"],
                    cheater=spot["cheat"],
                    owner=spot["owner"],
                    colluding=spot["colluding"],
                )
            )
            if backend is not None:
                info.agent.backend = backend
        for slot in slots:
            await _start_worker(slot, env)
        report["nodes_by_owner"] = await _nodes_by_owner(seed)
        if args.cheaters or args.colluding_pairs:
            report["worker_plan"] = {
                "cheaters": args.cheaters,
                "cheat_prob": args.cheat_prob,
                "colluding_pairs": args.colluding_pairs,
                "owners": len(keys),
            }

        started = time.monotonic()
        deadline = started + args.duration
        tasks = [
            asyncio.create_task(
                _client_loop(
                    index,
                    env=env,
                    deadline=deadline,
                    stop=stop,
                    stats=stats,
                    pause=args.pause,
                    temperature=args.temperature,
                    retry_transient=args.retry_transient,
                    inflight=inflight,
                )
            )
            for index in range(args.clients)
        ]
        chaos = asyncio.create_task(
            _chaos(
                args,
                env,
                slots,
                started=started,
                stop=stop,
                events=events,
                overrides=overrides,
                logs=logs,
            )
        )
        sampler = asyncio.create_task(
            _sampler(
                args,
                env,
                started=started,
                stop=stop,
                samples=samples,
                stats=stats,
                inflight=inflight,
                events=events,
            )
        )
        await asyncio.sleep(max(0.0, deadline - time.monotonic()))
        load_seconds = time.monotonic() - started
        stop.set()
        # Clients stop at the deadline, but one may be inside a request the
        # gateway is still holding. Wait for them, then cancel the stragglers,
        # so a soak always finishes and the report can say how many were cut.
        _done, pending = await asyncio.wait(tasks, timeout=args.drain_timeout)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        drain_seconds = time.monotonic() - started - load_seconds
        report["drain_timeout_hit"] = len(pending)
        for task in (chaos, sampler):
            task.cancel()
        await asyncio.gather(chaos, sampler, return_exceptions=True)
        for slot in slots:
            await _kill_worker(slot, chaos=False)
        report["load_seconds"] = round(load_seconds, 1)
        report["drain_seconds"] = round(drain_seconds, 1)
        report["elapsed_seconds"] = round(time.monotonic() - started, 1)
        report["worker_kills"] = sum(slot.kills for slot in slots)
        report["park_errors"] = dict(PARK_ERRORS.most_common(8))
        report["worker_supervisor_restarts"] = sum(slot.restarts for slot in slots)
        report["heartbeat_failures"] = sum(slot.heartbeat_failures for slot in slots)
        by_type: dict[str, int] = {}
        for slot in slots:
            for name, count in slot.heartbeat_error_types.items():
                by_type[name] = by_type.get(name, 0) + count
        report["heartbeat_failures_by_type"] = by_type
        for slot in slots:
            if slot.heartbeat_task is not None:
                slot.heartbeat_task.cancel()
        await asyncio.gather(
            *(slot.heartbeat_task for slot in slots if slot.heartbeat_task),
            return_exceptions=True,
        )
        report["worker_jobs"] = sum(slot.jobs for slot in slots)
        await logs.close()
        report["app_logs"] = logs.as_dict()
        report["receipt_failures"] = dict(RECEIPT_FAILURES)
        report["chaos"] = events
        report["clients"] = stats.as_dict()
        report["failure_classes"] = {
            code: _classify(code) for code in stats.error_codes
        }
        report["samples"] = {
            "interval_seconds": args.sample_interval,
            "series": [sample.as_dict() for sample in samples],
            "redis_clients": _series(
                [sample.as_dict() for sample in samples], "redis_clients"
            ),
            "parks": _series([sample.as_dict() for sample in samples], "parks"),
            "redis_roles": _role_series(samples),
            "rss_kb": {
                name: _series(
                    [{"rss_kb": sample.rss_kb.get(name, 0)} for sample in samples],
                    "rss_kb",
                )
                for name in (samples[0].rss_kb if samples else {})
            },
        }
        honest_nodes = {
            slot.node_id
            for slot in slots
            if slot.cheater == 0.0 and slot.colluding is None
        }
        report["reserved_floor_fraction"] = args.reserved_floor_fraction
        report["canary_schedule"] = args.canary_schedule
        report["park_recovery"] = park_recovery(events, samples, workers=args.workers)
        report["database_report"] = await _db_report(
            seed.pool,
            sweep_ttl=args.sweep_ttl,
            pull_redis_url=pull_redis,
            floor_fraction=args.reserved_floor_fraction,
            honest_nodes=honest_nodes,
            delivered=stats.delivered_output,
        )
        from scripts.ledger_invariants import run_checks as run_ledger_checks

        report["ledger_invariants"] = (await run_ledger_checks(dsn)).as_dict()
        if args.cheaters or args.colluding_pairs:
            report["cheaters"] = await _cheater_report(seed, slots)
    finally:
        worker_logger.removeHandler(receipt_log)
        await logs.close()
        try:
            await real._teardown(seed, env.clients, env.procs)
        except Exception:
            pass
        if args.drop_database:
            await _drop_scratch(base_dsn, database)
    report["finished_at"] = time.time()
    return report


def _summary(report: dict[str, Any]) -> str:
    clients = report["clients"]
    db = report["database_report"]
    invariants = report["ledger_invariants"]
    series = report["samples"]
    failed_checks = [check["name"] for check in invariants["checks"] if not check["ok"]]
    lines = [
        (
            f"soak: {report['config']['workers']} workers, "
            f"{report['config']['clients']} clients, "
            f"{report['load_seconds']}s load + {report['drain_seconds']}s drain, "
            f"database {report['database']}"
        ),
        (
            f"client attempts={clients['attempts']} ok={clients['ok']} "
            f"failed={clients['failed']} retried={clients['retried']}"
        ),
        f"error codes: {clients['error_codes']}",
        f"failure classes: {report.get('failure_classes', {})}",
        f"redis clients by role {report['samples'].get('redis_roles', {})}",
        f"first-token ms {clients['first_token_ms']}",
        f"total ms {clients['total_ms']}",
        f"jobs by status: {db['jobs_by_status']}",
        f"settled {db['settled_jobs']} for {db['settled_micro']} micro",
        f"open holds after sweep: {db['open_holds']} ({db['open_hold_micro']} micro)",
        (
            f"customer duplicate executions: {db['customer_duplicate_executions']} "
            f"(split-paid jobs: {db['customer_split_paid_jobs']}, "
            f"duplicate receipts: {db['duplicate_receipts']})"
        ),
        (
            f"verification re-executions: {db['verification_reexecutions']} jobs "
            f"/ {db['verification_reexecution_postings']} paid runs (expected)"
        ),
        f"duplicate gate: {'PASS' if db['duplicate_gate'] else 'FAIL'}",
        f"sweep passes={db['sweep']['passes']} expired={db['sweep']['expired']}",
        f"ledger invariants: {'PASS' if invariants['ok'] else 'FAIL'} ({failed_checks})",
        (
            f"redis clients start/max/end: {series['redis_clients']['start']}/"
            f"{series['redis_clients']['max']}/{series['redis_clients']['end']}"
        ),
        (
            f"parks start/max/end: {series['parks']['start']}/"
            f"{series['parks']['max']}/{series['parks']['end']}"
        ),
    ]
    for name, values in series["rss_kb"].items():
        lines.append(
            f"rss {name} kB start/max/end: {values['start']}/{values['max']}/{values['end']}"
        )
    lines.append(f"worker kills: {report['worker_kills']}")
    lines.append(f"worker supervisor restarts: {report['worker_supervisor_restarts']}")
    lines.append(
        f"heartbeat failures: {report['heartbeat_failures']} "
        f"by type {report.get('heartbeat_failures_by_type', {})}"
    )
    for reason, count in report.get("park_errors", {}).items():
        lines.append(f"park error x{count}: {reason}")
    deferrals = db["deferrals"]
    lines.append(
        f"R9 deferrals: jobs={deferrals['jobs_deferred']} "
        f"measured={deferrals['jobs_measured_after_deferral']} "
        f"closed_without_measurement="
        f"{deferrals['jobs_closed_without_measurement']} "
        f"zero_output_closures={deferrals['zero_output_closures']} "
        f"late_measurement_flags={deferrals['late_measurement_flags']}"
    )
    lines.append(
        f"R9 deferral-to-measurement s: {deferrals['deferral_to_measurement_seconds']}"
    )
    lines.append(
        "R9 output capped below receipt: "
        f"{deferrals['jobs_with_output_capped_below_receipt']} jobs, "
        f"honest={deferrals['honest_jobs_with_output_capped_below_receipt']} "
        f"(shortfall={deferrals['capped_by_customer_shortfall']}, "
        f"missing_measurement={deferrals['capped_by_missing_measurement']} "
        f"must be 0) {deferrals['honest_capped_job_ids']}"
    )
    lines.append(
        "R9 capped below receipt split: customer_shortfall="
        f"{deferrals['capped_by_customer_shortfall']} "
        f"missing_measurement={deferrals['capped_by_missing_measurement']} "
        f"(must be 0) {deferrals['missing_measurement_job_ids']}"
    )
    coverage = db["verification_coverage"]
    lines.append(
        f"temperature: {report['config']['temperature']} "
        f"(verification eligibility requires 0)"
    )
    lines.append(
        f"D2 verification coverage: reserved floor="
        f"{coverage['reserved_floor_fraction']} "
        f"(enabled={coverage['reserved_floor_enabled']}) "
        f"sampled={coverage['sampled']} eligible={coverage['eligible']} "
        f"skipped_nondeterministic={coverage['skipped_nondeterministic']} "
        f"completed={coverage['completed']} "
        f"({coverage['completed_pct']}%) lost={coverage['lost']} "
        f"by_reason={coverage['lost_by_reason']} "
        f"statuses={coverage['by_status']}"
    )
    recuries = report.get("park_recovery") or []
    if recuries:
        lines.append("parks recovery per chaos event:")
        for row in recuries:
            lines.append(
                f"  {row['kind']} at {row['at']}s: pre={row['pre_parks']} "
                f"alive={row['alive_workers']} target={row['target_placeable']} "
                f"recovered_at={row['recovered_at']} "
                f"seconds={row['seconds']} recovered={row['recovered']} "
                f"| parked_recovered_at={row['parked_recovered_at']} "
                f"parked_seconds={row['parked_seconds']} "
                f"parked_recovered={row['parked_recovered']}"
            )
    else:
        lines.append("parks recovery per chaos event: no chaos events")
    lines.append(f"clients cancelled at drain timeout: {report['drain_timeout_hit']}")
    lines.append(f"app log lines: {report['app_logs']}")
    lines.append(f"receipt submission failures: {report.get('receipt_failures', {})}")
    for event in report["chaos"]:
        lines.append(f"chaos {event}")
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    """The soak's CLI, split out so the defaults are testable."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--redis-url", default=None)
    parser.add_argument("--redis-db", type=int, default=10, help="app db; pull uses +1")
    parser.add_argument("--workers", type=int, default=20)
    parser.add_argument("--clients", type=int, default=50)
    parser.add_argument("--duration", type=int, default=1800)
    parser.add_argument("--pause", type=float, default=0.4, help="client think time")
    #: F1-b: verification only accepts an exact reproduction, so the soak samples
    #: at temperature 0 by default. A run at any other temperature samples
    #: nothing verifiable and now fails loudly instead of reporting 0 % coverage.
    parser.add_argument(
        "--temperature",
        type=float,
        default=0.0,
        help="sampling temperature (0 makes samples verification-eligible)",
    )
    # The app's own default: the budget refuses more than this on a
    # 50-connection plan once frames/app/twins are counted (C6b/A2).
    parser.add_argument("--park-pool-size", type=int, default=12)
    parser.add_argument("--park-ttl-seconds", type=int, default=60)
    parser.add_argument("--queue-ttl-seconds", type=int, default=90)
    parser.add_argument("--idle-seconds", type=float, default=60.0)
    parser.add_argument("--kill-interval", type=float, default=90.0)
    # S-c asks for one continuous run: the first half quiet, the second half
    # with the same chaos. Zero keeps every soak before C6b unchanged.
    parser.add_argument("--chaos-after", type=float, default=0.0)
    parser.add_argument("--coordinator-restart-at", type=float, default=0.5)
    parser.add_argument("--redis-restart-at", type=float, default=0.6)
    parser.add_argument("--redis-container", default="tcdn-ai-dev-redis-1")
    parser.add_argument("--sample-interval", type=float, default=10.0)
    parser.add_argument("--retry-transient", type=int, default=2)
    parser.add_argument("--sweep-ttl", type=int, default=60)
    parser.add_argument("--drain-timeout", type=float, default=180.0)
    parser.add_argument("--verification-sample-pct", type=int, default=0)
    #: F1 wants the shipping canary schedule; ``fast`` restores the 30 s / 4-per
    #: -tick overrides the shorter soaks use so a ten-minute run still probes.
    parser.add_argument(
        "--canary-schedule", choices=("default", "fast"), default="default"
    )
    #: D2 comparison: the same 50-client run with the reserved floor set and off.
    #: Omitted means the app default is left alone and the report says so.
    parser.add_argument("--reserved-floor-fraction", type=float, default=None)
    parser.add_argument("--owners", type=int, default=2)
    parser.add_argument(
        "--age-owners-seconds",
        type=int,
        default=0,
        help="backdate every soak account so the Sybil owner gate admits it (L4)",
    )
    parser.add_argument("--cheaters", type=int, default=0)
    parser.add_argument(
        "--canaries",
        action="store_true",
        help="register and dispatch a confirmed known-answer probe for the "
        "stub model (the path that catches a cheater without a majority)",
    )
    parser.add_argument(
        "--cheat-shared-salt",
        action="store_true",
        help="solo cheaters forge identically (three owner accounts agreeing on "
        "one wrong output), the collusion the three-owner rule must catch",
    )
    parser.add_argument("--cheat-prob", type=float, default=1.0)
    parser.add_argument(
        "--cheat-probs",
        default="",
        help="per-solo-cheater probabilities, cycled (e.g. 1.0,0.2)",
    )
    parser.add_argument("--colluding-pairs", type=int, default=0)
    parser.add_argument(
        "--canary-bank-file",
        default=None,
        help="private canary bank file (outside the repo) for soak seeding",
    )
    parser.add_argument("--drop-database", action="store_true")
    parser.add_argument("--out", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-coordinator-restart", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.no_coordinator_restart:
        args.coordinator_restart_at = 0.0
    report = asyncio.run(_run(args))
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2) if args.json else _summary(report))
    ok = (
        report["ledger_invariants"]["ok"]
        and report["database_report"]["duplicate_gate"]
    )
    verdict = sampling_verdict(
        report["database_report"]["verification_coverage"],
        report["config"]["temperature"],
    )
    if verdict is not None:
        print(f"ERROR: {verdict}", file=sys.stderr)
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
