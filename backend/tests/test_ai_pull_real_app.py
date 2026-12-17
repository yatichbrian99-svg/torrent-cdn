"""C4/G5: the real API, two processes, one Postgres and one Redis.

Every earlier replica test runs a minimal ASGI harness. This one boots
``app.main:app`` under uvicorn, so the mount decision, the conditional pull
router, the gateway route, auth, and the shared Postgres/Redis are the shipping
ones. Exact env vars are listed in ``_env`` and the run report.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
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
#: C5/L2: the pull store is its own database, never the CDN's cache URL. Here
#: both point at the same throwaway server but different logical databases, so
#: the mount decision sees two distinct URLs — exactly the production shape.
PULL_REDIS_DB = f"{BASE_REDIS}/12"


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _env(
    port: int,
    *,
    pool_size: int | None = 4,
    key_file: str | None = None,
    profiles_json: str = "",
    artifact_dir: str = "",
    idle_seconds: float = 1.0,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            # Host app
            "APP_ENV": "development",
            "DATABASE_URL": DSN or "",
            "REDIS_URL": APP_REDIS_DB,
            "TCDN_AI_REDIS_URL": PULL_REDIS_DB,
            "ENABLE_TCDN_AI": "true",
            # AI coordinator: dev-free, shared state, pull on
            "TCDN_AI_ENVIRONMENT": "development",
            "TCDN_AI_API_KEY_PEPPER": PEPPER,
            "TCDN_AI_PULL_TRANSPORT": "true",
            "TCDN_AI_PULL_PARK_TTL_SECONDS": "20",
            "TCDN_AI_PULL_QUEUE_TTL_SECONDS": "25",
            "TCDN_AI_PULL_START_TIMEOUT_SECONDS": "30",
            "TCDN_AI_PULL_GATEWAY_IDLE_TIMEOUT_SECONDS": str(idle_seconds),
            # Forty parks in a burst are not abuse; keep the API-key bucket
            # from refusing the test itself.
            "TCDN_AI_RATE_LIMIT_PER_MINUTE": "100000",
            "TCDN_AI_RATE_LIMIT_BURST": "100000",
            "PYTHONPATH": str(BACKEND),
            "PORT": str(port),
        }
    )
    if pool_size is not None:
        env["TCDN_AI_PULL_PARK_POOL_SIZE"] = str(pool_size)
    if key_file is not None:
        # Both replicas must sign with the same coordinator key, exactly as a
        # deployment does when the keyring comes from the platform secret store.
        env["TCDN_AI_COORDINATOR_KEY_FILE"] = key_file
    if profiles_json:
        # A verified profile makes the canonical shadow count run; without one
        # the app correctly skips it, which F5 must not confuse with a pass.
        env["TCDN_AI_TOKENIZER_PROFILES_JSON"] = profiles_json
        env["TCDN_AI_TOKENIZER_ARTIFACT_DIR"] = artifact_dir
    if overrides:
        # Applied last, so a caller can tighten a TTL or loosen a limiter for
        # the run it is about to make. This used to be accepted and silently
        # dropped, which made a test that set a 1 s TTL run with the 20 s
        # default and pass via a different failure path.
        env.update(overrides)
    return env


def _start(
    port: int,
    *,
    pool_size: int | None = 4,
    key_file: str | None = None,
    profiles_json: str = "",
    artifact_dir: str = "",
    idle_seconds: float = 1.0,
    overrides: dict[str, str] | None = None,
) -> subprocess.Popen:
    # A PIPE nobody reads is a deadlock: the app blocks on its 64 KB buffer
    # once an outage makes it log a few hundred lines, and then it stops
    # answering the very request the test is waiting for ("worker never
    # parked" after a Redis restart). A file keeps every line for the
    # early-exit message and never fills.
    handle, log_path = tempfile.mkstemp(prefix="tcdn-app-", suffix=".log")
    process = subprocess.Popen(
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
        env=_env(
            port,
            pool_size=pool_size,
            key_file=key_file,
            profiles_json=profiles_json,
            artifact_dir=artifact_dir,
            idle_seconds=idle_seconds,
            overrides=overrides,
        ),
        stdout=handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    os.close(handle)
    process.log_path = log_path  # type: ignore[attr-defined]
    return process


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
                out = Path(process.log_path).read_text(errors="replace")
                raise AssertionError(f"app exited:\n{out}")
            try:
                response = await client.get("/api/ai/v1/status")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    raise AssertionError("app never became ready")


async def _seed():
    from redis.asyncio import Redis

    from app.ai.config import AISettings
    from app.ai.keyring import KeyRing
    from app.ai.service import Coordinator
    from app.ai.store import AI_TABLES_DDL, NodeRecord, PostgresStore
    from app.database import USERS_TABLE_DDL

    # Named so the soak's CLIENT LIST sampler attributes these harness
    # connections to the harness instead of an unnamed bucket (C6b/A2).
    redis = Redis.from_url(
        APP_REDIS_DB, decode_responses=False, client_name="soak-seed"
    )
    await redis.flushdb()
    # Pull state lives in the pull store's own database (C5/L2), so assertions
    # about parks and nonces read db 12, not the CDN's db 13.
    pull_redis = Redis.from_url(
        PULL_REDIS_DB, decode_responses=False, client_name="soak-seed-pull"
    )
    await pull_redis.flushdb()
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
    keyring = KeyRing.generate("seed")
    key_dir = tempfile.mkdtemp(prefix="tcdn-ai-keyring-")
    key_file = os.path.join(key_dir, "coordinator.json")
    with open(key_file, "w", encoding="utf-8") as handle:
        json.dump(keyring.to_secret(), handle)
    os.chmod(key_file, stat.S_IRUSR | stat.S_IWUSR)
    coordinator = Coordinator(store=store, keyring=keyring, settings=settings)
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
    artifact_dir = os.path.join(key_dir, "artifacts")
    os.makedirs(artifact_dir)
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    from app.ai.tokenizer_profiles import TokenProfile

    vocabulary = {"<unk>": 0, "hi": 1, "there": 2, "hello": 3, "world": 4}
    tokenizer = Tokenizer(WordLevel(vocab=vocabulary, unk_token="<unk>"))
    tokenizer.pre_tokenizer = Whitespace()
    blob = tokenizer.to_str()
    tokenizer_sha = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    with open(
        os.path.join(artifact_dir, f"{tokenizer_sha}.json"), "w", encoding="utf-8"
    ) as handle:
        handle.write(blob)
    profile_json = json.dumps(
        TokenProfile(
            model_id=model_id,
            manifest_hash="a" * 64,
            tokenizer_id="synthetic-wordlevel",
            tokenizer_sha256=tokenizer_sha,
            chat_template_id="qwen2.5-chatml",
            chat_template_sha256="d" * 64,
            max_context=4096,
        ).as_document()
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
    return SimpleNamespace(
        redis=redis,
        pull_redis=pull_redis,
        pool=pool,
        settings=settings,
        coordinator=coordinator,
        key_file=key_file,
        key_dir=key_dir,
        artifact_dir=artifact_dir,
        profile=profile_json,
        api_key=api_key,
        account=account,
        node=node,
        identity=identity,
        model=model_id,
    )


async def _teardown(seed, clients, processes):
    for client in clients:
        await client.aclose()
    for process in processes:
        _stop(process)
    await seed.redis.flushdb()
    await seed.redis.aclose()
    await seed.pull_redis.flushdb()
    await seed.pull_redis.aclose()
    await seed.pool.close()
    shutil.rmtree(seed.key_dir, ignore_errors=True)


async def _boot(
    seed,
    *,
    count: int,
    pool_size: int | None,
    idle_seconds: float = 1.0,
    overrides: dict[str, str] | None = None,
):
    ports = [_port() for _ in range(count)]
    processes = [
        _start(
            port,
            pool_size=pool_size,
            key_file=seed.key_file,
            profiles_json=seed.profile,
            artifact_dir=seed.artifact_dir,
            idle_seconds=idle_seconds,
            overrides=overrides,
        )
        for port in ports
    ]
    clients = [
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=15)
        for port in ports
    ]
    try:
        for port, process in zip(ports, processes, strict=True):
            await _ready(port, process)
    except BaseException:
        await _teardown(seed, clients, processes)
        raise
    return SimpleNamespace(
        **vars(seed),
        a=clients[0],
        b=clients[1] if len(clients) > 1 else None,
        clients=clients,
        procs=processes,
        ports=ports,
        env=dict(
            _env(
                ports[0],
                pool_size=pool_size,
                key_file=seed.key_file,
                profiles_json=seed.profile,
                artifact_dir=seed.artifact_dir,
                idle_seconds=idle_seconds,
                overrides=overrides,
            )
        ),
    )


@pytest_asyncio.fixture
async def real_app():
    seed = await _seed()
    env = await _boot(seed, count=2, pool_size=4)
    try:
        yield env
    finally:
        await _teardown(seed, env.clients, env.procs)


@pytest_asyncio.fixture
async def saturated_app():
    seed = await _seed()
    # pool_size=None leaves TCDN_AI_PULL_PARK_POOL_SIZE unset: the shipping
    # default of 40 is what G6 must saturate.
    env = await _boot(seed, count=1, pool_size=None)
    try:
        yield env
    finally:
        await _teardown(seed, env.clients, env.procs)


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
        if await env.pull_redis.exists(f"ai:pull:park:{env.node.node_id}"):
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


async def test_the_default_pool_saturates_at_forty(saturated_app):
    """G6: 40 parks fill the shipping default; the 41st is refused, not queued."""
    env = saturated_app
    node_id = env.node.node_id
    url = f"/api/ai/v1/nodes/{node_id}/pull"

    parks = [
        asyncio.create_task(
            env.a.post(
                url,
                json=_park_envelope(env, wait_seconds=10),
                headers=_auth(env),
                timeout=25,
            )
        )
        for _ in range(40)
    ]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        nonces = 0
        async for _key in env.pull_redis.scan_iter(match="ai:pull:nonce:*"):
            nonces += 1
        if nonces >= 40:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError(f"only {nonces} parks reached the nonce stage")

    response = await env.a.post(
        url, json=_park_envelope(env, wait_seconds=1), headers=_auth(env), timeout=10
    )

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "pull_capacity"
    assert response.headers["Retry-After"] == "1"

    # The shared client is a different pool and must still answer while every
    # park connection is held: status PINGs Redis on it.
    status = await env.a.get("/api/ai/v1/status")
    assert status.status_code == 200
    assert status.json()["redis"]["status"] == "ok"

    for task in parks:
        task.cancel()
    await asyncio.gather(*parks, return_exceptions=True)
