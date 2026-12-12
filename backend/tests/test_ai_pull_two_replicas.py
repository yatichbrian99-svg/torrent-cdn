"""C3d: two real uvicorn replicas, one Postgres, one Redis.

Each replica runs ``tests.pull_replica_app`` in its own process (the harness
calls the same Coordinator methods as the real routes; router wiring has its own
test). Skips without ``TEST_POSTGRES_URL`` and ``TEST_REDIS_URL``.
"""

from __future__ import annotations

import asyncio
import os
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

from app.ai.config import AISettings
from app.ai.keyring import KeyRing
from app.ai.store import AI_TABLES_DDL, NodeRecord, PostgresStore
from app.ai.worker import WorkerIdentity
from tests.test_ai_pull import _envelope

DSN = os.environ.get("TEST_POSTGRES_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(
    not DSN or not REDIS,
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real replica lane)",
)
BACKEND = Path(__file__).resolve().parents[1]
PEPPER = "pull-replica-pepper"
BASE_REDIS = (REDIS or "").rstrip("/").rpartition("/")[0]
PULL_REDIS_DB = f"{BASE_REDIS}/14"


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start(port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "development",
            "ENABLE_TCDN_AI": "true",
            "DATABASE_URL": DSN or "",
            "REDIS_URL": PULL_REDIS_DB,
            "TCDN_AI_PULL_TRANSPORT": "true",
            "TCDN_AI_API_KEY_PEPPER": PEPPER,
            "TCDN_AI_PULL_PARK_TTL_SECONDS": "5",
            "TCDN_AI_PULL_QUEUE_TTL_SECONDS": "6",
            "TCDN_AI_PULL_PARK_POOL_SIZE": "4",
            "TCDN_AI_PULL_START_TIMEOUT_SECONDS": "2",
            "PYTHONPATH": str(BACKEND),
        }
    )
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "tests.pull_replica_app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=BACKEND,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


async def _ready(port: int, process: subprocess.Popen, timeout=20.0) -> None:
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                out = process.stdout.read().decode() if process.stdout else ""
                raise AssertionError(f"replica exited:\n{out}")
            try:
                if (await client.get("/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
    raise AssertionError("replica never became ready")


@pytest_asyncio.fixture
async def replicas():
    from redis.asyncio import Redis

    redis = Redis.from_url(PULL_REDIS_DB, decode_responses=False)
    await redis.flushdb()
    from app.database import USERS_TABLE_DDL

    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=8)
    async with pool.acquire() as conn:
        await conn.execute(USERS_TABLE_DDL)
        await conn.execute(AI_TABLES_DDL)

    settings = AISettings(
        environment="development",
        api_key_pepper=PEPPER,
        pull_transport_enabled=True,
    )
    store = PostgresStore(pool, settings)
    keyring = KeyRing.generate("seed")
    from app.ai.service import Coordinator

    coordinator = Coordinator(store=store, keyring=keyring, settings=settings)

    account = str(uuid.uuid4())
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'x')",
            uuid.UUID(account),
            f"pull-{account}@example.test",
        )
    api_key = await coordinator.provision_api_key(
        account, scopes=("inference", "worker")
    )
    await store.credit(
        account,
        100_000_000,
        source="replica:test",
        idempotency_key=f"seed-{account}",
        kind="credit_purchase",
    )

    model_id = f"replica-model-{uuid.uuid4().hex[:8]}"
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
    try:
        for port, process in zip(ports, processes, strict=True):
            await _ready(port, process)
        clients = [
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10)
            for port in ports
        ]
        yield SimpleNamespace(
            a=clients[0],
            b=clients[1],
            procs=processes,
            redis=redis,
            api_key=api_key,
            node=node,
            identity=identity,
            model=model_id,
            pool=pool,
        )
    finally:
        for client in clients if "clients" in locals() else []:
            await client.aclose()
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        await redis.flushdb()
        await redis.aclose()
        await pool.close()


async def _park(env, client, wait_seconds=5):
    envelope = _envelope(
        SimpleNamespace(identity=env.identity), wait_seconds=wait_seconds
    )
    return await client.post(
        "/park",
        json={
            "api_key": env.api_key,
            "envelope": envelope.model_dump(mode="json"),
        },
        timeout=wait_seconds + 5,
    )


async def _wait_parked(env, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await env.redis.get(f"ai:pull:park:{env.node.node_id}"):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("park key never appeared")


async def _place(env, client):
    return await client.post(
        "/place", json={"api_key": env.api_key, "model": env.model}
    )


async def _claim(env, client, job_id):
    return await client.post(
        "/claim", json={"node_id": env.node.node_id, "job_id": job_id}
    )


@pytest.mark.asyncio
async def test_park_on_a_place_through_b_and_wake_a(replicas):
    env = replicas
    parked = asyncio.create_task(_park(env, env.a))
    await _wait_parked(env)

    placed = await _place(env, env.b)
    assert placed.status_code == 200, placed.text
    job_id = placed.json()["job_id"]

    claimed = await _claim(env, env.b, job_id)
    assert claimed.status_code == 200 and claimed.json()["claimed"] is True

    response = await asyncio.wait_for(parked, 5)
    assert response.status_code == 200, response.text
    assert response.json()["job_id"] == job_id


@pytest.mark.asyncio
async def test_two_parks_only_the_current_one_receives(replicas):
    env = replicas
    zombie = asyncio.create_task(_park(env, env.a, wait_seconds=2))
    await _wait_parked(env)
    fresh = asyncio.create_task(_park(env, env.a, wait_seconds=3))
    await asyncio.sleep(0.3)

    placed = await _place(env, env.b)
    job_id = placed.json()["job_id"]
    assert (await _claim(env, env.b, job_id)).json()["claimed"] is True

    winner = await asyncio.wait_for(fresh, 5)
    loser = await asyncio.wait_for(zombie, 5)
    assert winner.json()["job_id"] == job_id
    assert loser.status_code == 204


@pytest.mark.asyncio
async def test_killing_the_parked_replica_expires_its_key(replicas):
    env = replicas
    parked = asyncio.create_task(_park(env, env.a, wait_seconds=8))
    await _wait_parked(env)

    env.procs[0].terminate()
    parked.cancel()
    await asyncio.gather(parked, return_exceptions=True)
    env.procs[0].wait(timeout=10)

    # TTL is 5 s; after it, the dead replica cannot be selected at all.
    await asyncio.sleep(5.5)
    placed = await _place(env, env.b)
    assert placed.status_code != 200, placed.text
    assert placed.json()["error"]["code"] == "no_eligible_worker"


@pytest.mark.asyncio
async def test_concurrent_claims_produce_one_handoff(replicas):
    env = replicas
    parked = asyncio.create_task(_park(env, env.a, wait_seconds=3))
    await _wait_parked(env)
    job_id = (await _place(env, env.b)).json()["job_id"]

    first, second = await asyncio.gather(
        _claim(env, env.b, job_id), _claim(env, env.a, job_id)
    )
    assert [first.json()["claimed"], second.json()["claimed"]].count(True) == 1

    response = await asyncio.wait_for(parked, 5)
    assert response.status_code == 200 and response.json()["job_id"] == job_id
