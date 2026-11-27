"""C4/G5: the real API, two processes, one Postgres and one Redis.

Every earlier replica test runs a minimal ASGI harness. This one boots
``app.main:app`` under uvicorn, so the mount decision, the conditional pull
router, the gateway route, auth, and the shared Postgres/Redis are the shipping
ones. Exact env vars are listed in ``_env`` and the run report.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app.ai import crypto
from app.ai.models import PullRequestPayload, PullStartPayload, SignedEnvelope
from app.ai.service import PULL_DOMAIN, PULL_START_DOMAIN
from app.ai.worker import WorkerIdentity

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
PEPPER = "pull-real-app-pepper"
BASE_REDIS = (REDIS or "").rstrip("/").rpartition("/")[0]
APP_REDIS_DB = f"{BASE_REDIS}/13"


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _env(port: int) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            # Host app
            "APP_ENV": "development",
            "DATABASE_URL": DSN or "",
            "REDIS_URL": APP_REDIS_DB,
            "ENABLE_TCDN_AI": "true",
            # AI coordinator: dev-free, shared state, pull on
            "TCDN_AI_ENVIRONMENT": "development",
            "TCDN_AI_API_KEY_PEPPER": PEPPER,
            "TCDN_AI_PULL_TRANSPORT": "true",
            "TCDN_AI_PULL_PARK_POOL_SIZE": "4",
            "TCDN_AI_PULL_PARK_TTL_SECONDS": "20",
            "TCDN_AI_PULL_QUEUE_TTL_SECONDS": "25",
            "TCDN_AI_PULL_START_TIMEOUT_SECONDS": "30",
            "TCDN_AI_PULL_GATEWAY_IDLE_TIMEOUT_SECONDS": "1",
            "PYTHONPATH": str(BACKEND),
            "PORT": str(port),
        }
    )
    return env


def _start(port: int) -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=BACKEND,
        env=_env(port),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


async def _ready(port: int, process: subprocess.Popen, timeout=40.0) -> None:
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                out = process.stdout.read().decode() if process.stdout else ""
                raise AssertionError(f"app exited:\n{out}")
            try:
                response = await client.get("/api/ai/v1/status")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    raise AssertionError("app never became ready")


@pytest_asyncio.fixture
async def real_app():
    from redis.asyncio import Redis

    from app.ai.config import AISettings
    from app.ai.keyring import KeyRing
    from app.ai.service import Coordinator
    from app.ai.store import AI_TABLES_DDL, NodeRecord, PostgresStore
    from app.database import USERS_TABLE_DDL

    redis = Redis.from_url(APP_REDIS_DB, decode_responses=False)
    await redis.flushdb()
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=8)
    async with pool.acquire() as conn:
        await conn.execute(USERS_TABLE_DDL)
        await conn.execute(AI_TABLES_DDL)

    settings = AISettings(
        environment="development",
        api_key_pepper=PEPPER,
        pull_transport_enabled=True,
        pull_gateway_idle_timeout_seconds=1.0,
    )
    store = PostgresStore(pool, settings)
    coordinator = Coordinator(
        store=store, keyring=KeyRing.generate("seed"), settings=settings
    )
    account = str(uuid.uuid4())
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'x')",
            uuid.UUID(account),
            f"real-{account}@example.test",
        )
    api_key = await coordinator.provision_api_key(
        account, scopes=("inference", "worker")
    )
    await store.credit(
        account,
        100_000_000,
        source="real-app:test",
        idempotency_key=f"seed-{account}",
        kind="credit_purchase",
    )
    model_id = f"real-model-{uuid.uuid4().hex[:8]}"
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO ai_models
               (model_id, name, format, manifest_hash, size_bytes,
                required_vram_gb, allowlisted)
               VALUES ($1, $1, 'safetensors', $2, 1000, 8, TRUE)""",
            model_id,
            "a" * 64,
        )
        await conn.execute(
            """INSERT INTO ai_model_prices
               (model_id, input_micro_per_mtok, output_micro_per_mtok,
                effective_from)
               VALUES ($1, 3000000, 6000000, 0)""",
            model_id,
        )
    identity = WorkerIdentity.generate("pending")
    identity.node_id = "node_" + uuid.uuid4().hex[:24]
    node = NodeRecord(
        node_id=identity.node_id,
        owner_id=account,
        identity_public_key=identity.identity_public_key,
        identity_key_id=identity.identity_key_id,
        session_public_key=identity.session_public_key,
        models=[model_id],
        vram_gb=24,
        region="eu-west",
        price_micro_per_mtok=1_000_000,
        endpoint="",
        transport="pull",
        last_heartbeat=int(time.time()),
        healthy=True,
    )
    await store.register_node(node)

    ports = [_port(), _port()]
    processes = [_start(port) for port in ports]
    clients = [
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=15)
        for port in ports
    ]
    try:
        for port, process in zip(ports, processes, strict=True):
            await _ready(port, process)
        yield SimpleNamespace(
            a=clients[0],
            b=clients[1],
            procs=processes,
            ports=ports,
            redis=redis,
            api_key=api_key,
            account=account,
            node=node,
            identity=identity,
            model=model_id,
            pool=pool,
            env=dict(_env(ports[0])),
        )
    finally:
        for client in clients:
            await client.aclose()
        for process in processes:
            _stop(process)
        await redis.flushdb()
        await redis.aclose()
        await pool.close()


def _park_envelope(env, wait_seconds=8) -> dict:
    payload = PullRequestPayload(
        node_id=env.identity.node_id,
        park_nonce=uuid.uuid4().hex,
        wait_seconds=wait_seconds,
        sent_at=int(time.time()),
    ).model_dump(mode="json")
    return SignedEnvelope(
        payload=payload,
        key_id=env.identity.identity_key_id,
        sig=crypto.sign(PULL_DOMAIN, payload, env.identity.identity_private_key),
    ).model_dump(mode="json")


def _start_envelope(env, job_id: str, claim_id: str) -> dict:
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
    ).model_dump(mode="json")


def _auth(env) -> dict[str, str]:
    return {"Authorization": f"Bearer {env.api_key}"}


async def _wait_parked(env, timeout=5.0, task=None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await env.redis.exists(f"ai:pull:park:{env.node.node_id}"):
            return
        if task is not None and task.done():
            raise AssertionError(f"park ended early: {task.result().text}")
        await asyncio.sleep(0.02)
    raise AssertionError("park key never appeared")


async def test_park_on_a_is_woken_by_a_gateway_placement_on_b(real_app):
    env = real_app
    parked = asyncio.create_task(
        env.a.post(
            f"/api/ai/v1/nodes/{env.node.node_id}/pull",
            json=_park_envelope(env),
            headers=_auth(env),
            timeout=20,
        )
    )
    await _wait_parked(env, task=parked)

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

    response = await asyncio.wait_for(parked, 10)
    assert response.status_code == 200, response.text
    body = response.json()
    job_id = body["job_id"]
    assert job_id and body["claim_id"]

    # The placement really went through process B and is the job A woke on.
    async with env.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT node_id, status FROM ai_jobs WHERE job_id = $1", job_id
        )
    assert row is not None and row["node_id"] == env.node.node_id

    # G3's real-HTTP proof: the claiming node's signature records the start.
    acked = await env.a.post(
        f"/api/ai/v1/jobs/{job_id}/pull-start",
        json=_start_envelope(env, job_id, body["claim_id"]),
        headers=_auth(env),
    )
    assert acked.status_code == 200, acked.text
    assert acked.json()["job_id"] == job_id

    # No frames are uploaded, so B's gateway gives up with the stable code.
    finished = await asyncio.wait_for(completion, 15)
    assert finished.status_code == 503
    assert finished.json()["error"]["code"] == "worker_stream_incomplete"
