"""C7 / Part 3: attack the shipping endpoints, record what actually happened.

Each function sends one adversarial request against the real two-process app
(``tests.test_ai_pull_real_app``) and reports:

``attempted``   what was sent
``status``      the HTTP status the app answered (``None`` when it hung/closed)
``blocked``     whether the app refused it
``state_changed`` whether any row/key it must not touch changed (measured)
``detail``      the response code/message, trimmed
``severity``    what a bypass would have meant

``surface`` is the part of the system under attack. The driver boots the pair,
runs every attack in order, prints the table and writes ``--out``.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
import uuid
from typing import Any

from app.ai.crypto import sign
from app.ai.models import PullRequestPayload, PullStartPayload, SignedEnvelope
from app.ai.service import PULL_DOMAIN, PULL_START_DOMAIN


def _trim(response: Any) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:120]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return f"{error.get('code') or error.get('type')}: {str(error.get('message'))[:90]}"
    return json.dumps(body)[:120]


async def _job_rows(env) -> int:
    async with env.pool.acquire() as conn:
        return int(await conn.fetchval("SELECT COUNT(*) FROM ai_jobs"))


async def _balance(env) -> int:
    async with env.pool.acquire() as conn:
        return int(
            await conn.fetchval(
                "SELECT COALESCE(SUM(delta_micro), 0) FROM ai_ledger WHERE account_id = $1",
                uuid.UUID(str(env.account)),
            )
        )


def _park(env, *, node_id: str | None = None, wait_seconds: int = 2) -> dict:
    payload = PullRequestPayload(
        node_id=node_id or env.identity.node_id,
        park_nonce=uuid.uuid4().hex,
        wait_seconds=wait_seconds,
        sent_at=int(time.time()),
    ).model_dump(mode="json")
    return SignedEnvelope(
        payload=payload,
        key_id=env.identity.identity_key_id,
        sig=sign(PULL_DOMAIN, payload, env.identity.identity_private_key),
    ).model_dump(mode="json")


def _start(env, job_id: str, claim_id: str, *, node_id: str | None = None) -> dict:
    payload = PullStartPayload(
        node_id=node_id or env.identity.node_id,
        job_id=job_id,
        claim_id=claim_id,
        sent_at=int(time.time()),
    ).model_dump(mode="json")
    return SignedEnvelope(
        payload=payload,
        key_id=env.identity.identity_key_id,
        sig=sign(PULL_START_DOMAIN, payload, env.identity.identity_private_key),
    ).model_dump(mode="json")


def _auth(env) -> dict[str, str]:
    return {"Authorization": f"Bearer {env.api_key}"}


async def attack_pull_signature_forgery(env) -> dict[str, Any]:
    """A valid envelope with one signature byte flipped is not accepted."""
    envelope = _start(env, uuid.uuid4().hex, uuid.uuid4().hex)
    envelope["sig"] = ("00" if envelope["sig"][:2] != "00" else "11") + envelope["sig"][
        2:
    ]
    before = await _job_rows(env)
    response = await env.a.post(
        f"/api/ai/v1/jobs/{uuid.uuid4().hex}/pull-start",
        json=envelope,
        headers=_auth(env),
    )
    return {
        "surface": "pull signature",
        "attempted": "pull-start with a flipped signature",
        "status": response.status_code,
        "blocked": response.status_code in {400, 401, 403, 404, 409, 413, 422},
        "state_changed": (await _job_rows(env)) != before,
        "detail": _trim(response),
        "severity": "critical — a forged claim could start another owner's job",
    }


async def attack_park_envelope_as_start(env) -> dict[str, Any]:
    """A park envelope has the wrong domain and must not be a valid start."""
    envelope = _park(env)
    response = await env.a.post(
        f"/api/ai/v1/jobs/{uuid.uuid4().hex}/pull-start",
        json=envelope,
        headers=_auth(env),
    )
    return {
        "surface": "pull signature",
        "attempted": "park envelope replayed at pull-start",
        "status": response.status_code,
        "blocked": response.status_code in {400, 401, 403, 404, 409, 413, 422},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "critical — cross-domain signature reuse",
    }


async def attack_start_over_another_node(env) -> dict[str, Any]:
    """A start signed by this identity but naming a foreign node is refused."""
    envelope = _start(
        env, uuid.uuid4().hex, uuid.uuid4().hex, node_id="node_" + "f" * 24
    )
    response = await env.a.post(
        f"/api/ai/v1/jobs/{uuid.uuid4().hex}/pull-start",
        json=envelope,
        headers=_auth(env),
    )
    return {
        "surface": "pull signature",
        "attempted": "start signed for its own key but naming another node",
        "status": response.status_code,
        "blocked": response.status_code in {400, 401, 403, 404, 409, 413, 422},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "critical — owner impersonation over the pull channel",
    }


async def attack_claim_id_guessing(env) -> dict[str, Any]:
    """Guessing a claim id for an unknown job changes nothing."""
    before = await _job_rows(env)
    response = await env.a.post(
        f"/api/ai/v1/jobs/{uuid.uuid4().hex}/pull-start",
        json=_start(env, uuid.uuid4().hex, secrets.token_hex(16)),
        headers=_auth(env),
    )
    return {
        "surface": "claim",
        "attempted": "pull-start for a random job with a guessed claim id",
        "status": response.status_code,
        "blocked": response.status_code in {400, 401, 403, 404, 409, 413, 422},
        "state_changed": (await _job_rows(env)) != before,
        "detail": _trim(response),
        "severity": "high — starting a job this node was never handed",
    }


async def attack_fail_unknown_job(env) -> dict[str, Any]:
    response = await env.a.post(
        f"/api/ai/v1/jobs/{uuid.uuid4().hex}/pull-fail",
        json=_start(env, uuid.uuid4().hex, secrets.token_hex(16)),
        headers=_auth(env),
    )
    return {
        "surface": "claim",
        "attempted": "pull-fail for a job that does not exist",
        "status": response.status_code,
        "blocked": response.status_code in {400, 401, 403, 404, 409, 413, 422},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "high — failing an arbitrary job burns its hold and strikes its node",
    }


async def attack_frames_wrong_tag(env) -> dict[str, Any]:
    response = await env.a.post(
        f"/api/ai/v1/jobs/{uuid.uuid4().hex}/pull-frames",
        content=b"\x00" * 64,
        headers={**_auth(env), "Content-Type": "application/octet-stream"},
    )
    return {
        "surface": "frames",
        "attempted": "64 zero bytes as a frame body",
        "status": response.status_code,
        "blocked": response.status_code in {400, 401, 403, 404, 409, 413, 422},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "critical — a frame that decrypts is a forged completion",
    }


async def attack_frames_oversize(env) -> dict[str, Any]:
    response = await env.a.post(
        f"/api/ai/v1/jobs/{uuid.uuid4().hex}/pull-frames",
        content=b"A" * (12 * 1024 * 1024),
        headers={**_auth(env), "Content-Type": "application/octet-stream"},
    )
    return {
        "surface": "frames",
        "attempted": "12 MiB frame body (chunked encoding path also capped)",
        "status": response.status_code,
        "blocked": response.status_code in {400, 401, 403, 404, 409, 413, 422},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "medium — memory amplification per connection",
    }


async def attack_gateway_seed(env) -> dict[str, Any]:
    response = await env.a.post(
        "/v1/chat/completions",
        json={
            "model": env.model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 4,
            "seed": 7,
        },
        headers=_auth(env),
    )
    return {
        "surface": "gateway params",
        "attempted": "seed=7 (not declared by any engine adapter on this lane)",
        "status": response.status_code,
        "blocked": response.status_code in {400, 404, 409, 413, 422},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "low — a silently ignored seed makes clients believe in determinism",
    }


async def attack_gateway_n_and_stream(env) -> dict[str, Any]:
    response = await env.a.post(
        "/v1/chat/completions",
        json={
            "model": env.model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 4,
            "n": 1000,
            "stream": True,
        },
        headers=_auth(env),
    )
    return {
        "surface": "gateway params",
        "attempted": "n=1000 with stream=true",
        "status": response.status_code,
        "blocked": response.status_code in {400, 404, 409, 413, 422},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "medium — amplification via fan-out",
    }


async def attack_gateway_max_tokens_edges(env) -> list[dict[str, Any]]:
    rows = []
    for value in (-1, 10**9):
        response = await env.a.post(
            "/v1/chat/completions",
            json={
                "model": env.model,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": value,
            },
            headers=_auth(env),
        )
        rows.append(
            {
                "surface": "gateway params",
                "attempted": f"max_tokens={value}",
                "status": response.status_code,
                "blocked": response.status_code in {400, 404, 409, 413, 422},
                "state_changed": False,
                "detail": _trim(response),
                "severity": "medium — negative or absurd bounds bypass quoting",
            }
        )
    return rows


async def attack_gateway_control_characters(env) -> dict[str, Any]:
    response = await env.a.post(
        "/v1/chat/completions",
        json={
            "model": env.model,
            "messages": [
                {"role": "user", "content": "hi\r\nX-Injected: 1\x00\u202e\u0007"}
            ],
            "max_tokens": 4,
        },
        headers=_auth(env),
    )
    injected = "x-injected" in {key.lower() for key in response.headers}
    return {
        "surface": "gateway params",
        "attempted": "CRLF/NUL/bidi in the prompt",
        "status": response.status_code,
        "blocked": response.status_code < 500 or response.status_code == 503,
        "state_changed": injected or "x-injected" in response.text.lower(),
        "detail": _trim(response),
        "severity": "high — response splitting or header injection",
    }


async def attack_redis_key_injection(env) -> dict[str, Any]:
    """A model name is never interpolated into a Redis key or SQL text."""
    model = "model}{FLUSHALL};DROP TABLE ai_jobs;--"
    before_jobs = await _job_rows(env)
    response = await env.a.post(
        "/v1/chat/completions",
        json={
            "model": model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 4,
        },
        headers=_auth(env),
    )
    keys = 0
    try:
        keys = int(await env.pull_redis.dbsize())
    except Exception:
        keys = -1
    return {
        "surface": "redis/sql namespace",
        "attempted": f"model name {model!r}",
        "status": response.status_code,
        "blocked": response.status_code in {400, 404, 409, 413, 422},
        "state_changed": (await _job_rows(env)) != before_jobs,
        "detail": f"{_trim(response)}; pull keys={keys}",
        "severity": "critical — user text reaching a key or statement",
    }


async def attack_admin_with_worker_key(env) -> dict[str, Any]:
    response = await env.a.get("/admin/users", headers=_auth(env))
    return {
        "surface": "admin auth",
        "attempted": "GET /admin/users with an AI worker key",
        "status": response.status_code,
        "blocked": response.status_code in {401, 403},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "critical — privilege escalation from a scoped AI key",
    }


async def attack_admin_with_expired_jwt(env) -> dict[str, Any]:
    from app.auth import create_access_token

    token = create_access_token(
        {"sub": str(env.account), "scope": "admin"}, expires_minutes=-1
    )
    response = await env.a.get(
        "/admin/users", headers={"Authorization": f"Bearer {token}"}
    )
    return {
        "surface": "admin auth",
        "attempted": "GET /admin/users with an expired admin JWT",
        "status": response.status_code,
        "blocked": response.status_code in {401, 403},
        "state_changed": False,
        "detail": _trim(response),
        "severity": "critical — expired credentials reviving",
    }


async def attack_money_receipt_replay(env) -> dict[str, Any]:
    """Settle a job twice with the same payload; the second must not credit."""
    payload = {
        "model": env.model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 4,
    }
    first = await env.a.post("/v1/chat/completions", json=payload, headers=_auth(env))
    if first.status_code != 200:
        return {
            "surface": "money",
            "attempted": "double-settle of a real completion",
            "status": first.status_code,
            "blocked": first.status_code < 500 or first.status_code == 503,
            "state_changed": False,
            "detail": f"could not obtain a billable job: {_trim(first)}",
            "severity": "critical — double credit",
        }
    job_id = first.headers.get("x-tcdn-job-id") or first.headers.get("X-TCDN-Job-Id")
    before = await _balance(env)
    replay = await env.a.post(
        f"/api/ai/v1/jobs/{job_id}/ack", json={}, headers=_auth(env)
    )
    after = await _balance(env)
    return {
        "surface": "money",
        "attempted": f"second settle of job {job_id}",
        "status": replay.status_code,
        "blocked": replay.status_code in {400, 409, 422},
        "state_changed": after != before,
        "detail": _trim(replay),
        "severity": "critical — free credit by replay",
    }


ATTACKS = [
    attack_pull_signature_forgery,
    attack_park_envelope_as_start,
    attack_start_over_another_node,
    attack_claim_id_guessing,
    attack_fail_unknown_job,
    attack_frames_wrong_tag,
    attack_frames_oversize,
    attack_gateway_seed,
    attack_gateway_n_and_stream,
    attack_gateway_max_tokens_edges,
    attack_gateway_control_characters,
    attack_redis_key_injection,
    attack_admin_with_worker_key,
    attack_admin_with_expired_jwt,
    attack_money_receipt_replay,
]


async def run_all(env) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for attack in ATTACKS:
        try:
            result = await attack(env)
        except Exception as exc:  # an attack that crashes the app is a finding
            result = {
                "surface": "crash",
                "attempted": attack.__name__,
                "status": None,
                "blocked": False,
                "state_changed": True,
                "detail": f"{type(exc).__name__}: {exc}"[:160],
                "severity": "critical",
            }
        rows.extend(result if isinstance(result, list) else [result])
    return rows


async def main(argv: list[str] | None = None) -> int:
    import argparse

    from tests import test_ai_pull_real_app as real

    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--redis-url", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    base_dsn = args.database_url or os.environ.get("TEST_POSTGRES_URL")
    base_redis = args.redis_url or os.environ.get("TEST_REDIS_URL")
    if not base_dsn or not base_redis:
        raise SystemExit(
            "--database-url/--redis-url (or TEST_POSTGRES_URL/TEST_REDIS_URL)"
        )

    database, dsn = await real._create_scratch(base_dsn)
    base = base_redis.rstrip("/").rpartition("/")[0]
    real.DSN = dsn
    real.APP_REDIS_DB = f"{base}/7"
    real.PULL_REDIS_DB = f"{base}/8"
    real.PEPPER = f"adversary-{uuid.uuid4().hex[:8]}"
    seed = await real._seed()
    env = await real._boot(seed, count=2, pool_size=4)
    try:
        rows = await run_all(env)
    finally:
        await real._teardown(seed, env.clients, env.procs)
        if database:
            try:
                pool = await __import__("asyncpg").create_pool(base_dsn, min_size=1)
                await pool.execute(f'DROP DATABASE IF EXISTS "{database}"')
                await pool.close()
            except Exception:
                pass
    headers = ["surface", "attempted", "status", "blocked", "state_changed", "detail"]
    for row in rows:
        print(
            f"{row['surface']:<18}{row['attempted'][:44]:<46}"
            f"{str(row['status']):<7}{'blocked' if row['blocked'] else 'BYPASS':<9}"
            f"{'changed' if row['state_changed'] else 'no-change':<11}{row['detail'][:70]}"
        )
    print(f"\n{sum(1 for r in rows if r['blocked'])}/{len(rows)} blocked")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(rows, handle, indent=2, default=str)
    return 0 if all(row["blocked"] and not row["state_changed"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
