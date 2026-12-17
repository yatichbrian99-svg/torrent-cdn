# ruff: noqa: F811
"""C4/F4: the listener-less worker, against the real coordinator.

The imported ``real_app`` fixture is intentionally reused as a test argument;
ruff cannot see that pytest consumes it, hence the file-level F811 waiver.

The coordinator is two real ``app.main:app`` processes with Postgres and Redis;
the worker is an in-process ``PullWorker`` running the EchoBackend. Nothing in
this test starts a worker listener.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from app.ai import crypto
from app.ai.keyring import KeyRing
from app.ai.models import (
    Confidentiality,
    NodeType,
    SignedEnvelope,
    WorkerRegistrationPayload,
)
from app.ai.pull import park_is_live
from app.ai.pull_worker import PullWorker
from app.ai.worker import EchoBackend, WorkerAgent, WorkerConfig, WorkerIdentity
from tests.test_ai_pull_real_app import (
    _start,
    _stop,
    real_app,  # noqa: F401
)

DSN = os.environ.get("TEST_POSTGRES_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
LANE = pytest.mark.skipif(
    not DSN or not REDIS,
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
)

pytestmark = [pytest.mark.asyncio, LANE]


async def _register(
    env, *, model=None, backend=None, manifest="a" * 64, api_key=None
) -> SimpleNamespace:
    model = model or env.model
    api_key = api_key or env.api_key
    identity = WorkerIdentity.generate("pending")
    payload = WorkerRegistrationPayload(
        identity_public_key=identity.identity_public_key,
        session_public_key=identity.session_public_key,
        node_type=NodeType.COMPUTE,
        models=[model],
        gpu_model="test-gpu",
        vram_gb=24,
        region="eu-west",
        price_micro_per_mtok=1_000_000,
        confidentiality=Confidentiality.NONE,
        software_version="0.1.0",
        endpoint="",
        transport="pull",
    ).model_dump(mode="json")
    envelope = SignedEnvelope(
        payload=payload,
        key_id=identity.identity_key_id,
        sig=crypto.sign(
            "tcdn-ai/node-register/v1", payload, identity.identity_private_key
        ),
    )
    response = await env.a.post(
        "/api/ai/v1/nodes/register",
        json=envelope.model_dump(mode="json"),
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert response.status_code == 200, response.text
    identity.node_id = response.json()["node_id"]

    bundle = (await env.a.get("/api/ai/v1/keys/coordinator")).json()["bundle"]
    ring = KeyRing("coordinator-public")
    signing = next(
        key for key in bundle["payload"]["keys"] if key["key_id"] == bundle["key_id"]
    )
    assert crypto.verify(
        "tcdn-ai/keys/v1", bundle["payload"], bundle["sig"], signing["public_key"]
    )
    for key in bundle["payload"]["keys"]:
        ring.add_public(key["public_key"], key_id=key["key_id"])

    agent = WorkerAgent(
        identity=identity,
        config=WorkerConfig(
            models={model: manifest},
            confidentiality=Confidentiality.NONE,
        ),
        backend=backend or EchoBackend(allow=True),
        coordinator_keys=ring,
        settings=env.settings,
    )
    agent.enable_reporting(f"http://127.0.0.1:{env.ports[0]}", api_key)
    return SimpleNamespace(identity=identity, agent=agent)


async def _wait_parked(env, node_id: str, timeout=10.0) -> None:
    # Parks are written to the pull store's own database (C5/L2); the real-app
    # fixture exposes it as ``pull_redis`` and older doubles keep ``redis``.
    client = getattr(env, "pull_redis", None) or env.redis
    deadline = time.monotonic() + timeout
    last_error = "none"
    while time.monotonic() < deadline:
        try:
            raw = await client.get(f"ai:pull:park:{node_id}")
            if raw:
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    data = None
                if park_is_live(data, time.time()):
                    return
                last_error = "stale lease"
            else:
                last_error = "key absent"
        except Exception as exc:
            # A client whose pool still holds a connection to a Redis that was
            # just restarted raises here; that is "not parked yet", not a
            # verdict about the worker.
            last_error = type(exc).__name__
        await asyncio.sleep(0.05)
    tails = []
    for index, proc in enumerate(getattr(env, "procs", []) or []):
        path = getattr(proc, "log_path", None)
        if path:
            tails.append(
                f"--- app {index} ({path}) ---\n"
                + pathlib.Path(path).read_text(errors="replace")[-3000:]
            )
    raise AssertionError(
        f"worker never parked (last check: {last_error})\n" + "\n".join(tails)
    )


async def _completion(env, prompt: str):
    return await env.b.post(
        "/v1/chat/completions",
        json={
            "model": env.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 16,
        },
        headers={"Authorization": f"Bearer {env.api_key}"},
        timeout=30,
    )


async def test_a_listenerless_worker_completes_two_jobs(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = PullWorker(
        agent=worker_info.agent,
        coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
        api_key=env.api_key,
        backoff_base=0.1,
    )
    run = asyncio.create_task(worker.run(max_jobs=2))
    try:
        for index in range(2):
            await _wait_parked(env, worker_info.identity.node_id)
            response = await _completion(env, f"hello {index}")
            assert response.status_code == 200, response.text
            assert response.json()["choices"][0]["message"]["content"]
        await asyncio.wait_for(run, 20)
    finally:
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)

    assert worker.jobs == 2
    assert worker.failures == 0
    # The receipt route settled both: no job is left holding a reservation.
    async with env.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT status FROM ai_jobs WHERE node_id = $1",
            worker_info.identity.node_id,
        )
    assert [row["status"] for row in rows] == ["settled", "settled"]


async def test_a_worker_killed_after_the_start_ack_loses_nothing_twice(real_app):
    env = real_app
    worker_info = await _register(env)
    blocked = asyncio.Event()

    async def never_uploads(*args, **kwargs):
        blocked.set()
        await asyncio.Event().wait()

    worker = PullWorker(
        agent=worker_info.agent,
        coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
        api_key=env.api_key,
        backoff_base=0.1,
    )
    worker.upload = never_uploads  # type: ignore[method-assign]
    run = asyncio.create_task(worker.run(max_jobs=1))
    try:
        await _wait_parked(env, worker_info.identity.node_id)
        completion = asyncio.create_task(_completion(env, "mid-job"))
        await asyncio.wait_for(blocked.wait(), 10)

        # Kill the worker exactly after the ack, before any frame.
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)

        response = await asyncio.wait_for(completion, 15)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "worker_stream_incomplete"
    finally:
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)

    async with env.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT job_id, status, dispatched_at FROM ai_jobs WHERE node_id = $1",
            worker_info.identity.node_id,
        )
    assert row is not None
    # The consumer saw the stream go idle and failed the job once; it was not
    # re-offered, settled, or charged twice.
    assert row["status"] == "failed" and row["dispatched_at"] is not None
    queues = [k async for k in env.redis.scan_iter(match="ai:pull:queue:*")]
    assert queues == []


async def test_a_coordinator_restart_mid_park_recovers_on_the_same_port(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = PullWorker(
        agent=worker_info.agent,
        coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
        api_key=env.api_key,
        backoff_base=0.1,
        backoff_max=0.5,
    )
    run = asyncio.create_task(worker.run(max_jobs=1))
    try:
        await _wait_parked(env, worker_info.identity.node_id)
        # Kill the replica the worker is parked on and bring it back on the
        # same port; the worker must re-park rather than die.
        _stop(env.procs[0])
        env.procs[0] = _start(
            env.ports[0],
            pool_size=4,
            key_file=env.key_file,
            profiles_json=env.profile,
            artifact_dir=env.artifact_dir,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                response = await env.a.get("/api/ai/v1/status")
                if response.status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
        else:
            raise AssertionError("restarted coordinator never became ready")

        # A stale park from the killed process can win one race; the worker
        # re-parks on the restarted replica, so retry until that park is used.
        response = None
        for _ in range(6):
            await _wait_parked(env, worker_info.identity.node_id)
            response = await _completion(env, "after restart")
            if response.status_code == 200:
                break
            await asyncio.sleep(0.5)
        assert response is not None and response.status_code == 200, response.text
        await asyncio.wait_for(run, 20)
    finally:
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


async def test_pull_transport_opens_no_listener(monkeypatch):
    import scripts.ai_worker as launcher

    started: list[str] = []

    async def fake_run(self, *, max_jobs=None):
        started.append("pull")

    def no_listener(*args, **kwargs):
        raise AssertionError("a pull worker must not construct a listener")

    monkeypatch.setattr("app.ai.pull_worker.PullWorker.run", fake_run)
    monkeypatch.setattr(uvicorn, "Config", no_listener)
    monkeypatch.setenv("TCDN_AI_COORDINATOR_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("TCDN_AI_WORKER_API_KEY", "k")

    args = SimpleNamespace(transport="pull", host="127.0.0.1", port=0, public_url="")
    await launcher.serve_agent(
        args,
        SimpleNamespace(identity=SimpleNamespace(node_id="node_test")),
        tls_kwargs={},
    )
    assert started == ["pull"]
