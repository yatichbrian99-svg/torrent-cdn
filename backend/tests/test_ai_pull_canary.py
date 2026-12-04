# ruff: noqa: F811
"""C4/F6: one canary through every pull lifecycle ending, then scan everything.

The prompt marker must never reach Redis keys or values, any Postgres table,
the audit log, or a coordinator log line. The scenarios are the endings that
could plausibly leave half-written state: a completed job, a client that
cancels, a worker that dies after its ack, an expired start, and a replica
killed while a worker is parked.
"""

from __future__ import annotations

import asyncio
import os
import re
import time

import httpx
import pytest

from app.ai.pull_worker import PullWorker
from tests.test_ai_pull_real_app import (  # noqa: F401
    _boot,
    _seed,
    _start,
    _stop,
    _teardown,
    real_app,
)
from tests.test_ai_pull_worker import _register, _wait_parked

DSN = os.environ.get("TEST_POSTGRES_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
LANE = pytest.mark.skipif(
    not DSN or not REDIS,
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
)

pytestmark = [pytest.mark.asyncio, LANE]

CANARY = "CANARY-pull-4d19-marker-8a02"

#: Every pull key is `<namespace>:<opaque id>`; the ids are node ids, 32-hex
#: park ids and 32-hex job ids. No key may carry free text.
PULL_KEY_PATTERNS = (
    re.compile(r"ai:pull:park:node_[0-9a-f]{24}"),
    re.compile(r"ai:pull:queue:node_[0-9a-f]{24}:[0-9a-f]{32}"),
    re.compile(r"ai:pull:inflight:node_[0-9a-f]{24}:[0-9a-f]{32}"),
    re.compile(r"ai:pull:nonce:node_[0-9a-f]{24}:[A-Za-z0-9_-]{1,64}"),
    re.compile(r"ai:pull:claimed:[0-9a-f]{32}"),
    re.compile(r"ai:pull:started:[0-9a-f]{32}"),
    re.compile(r"ai:pull:strikes:node_[0-9a-f]{24}"),
    re.compile(r"ai:pull:backoff:node_[0-9a-f]{24}"),
    re.compile(r"ai:pull:frames:[0-9a-f]{32}"),
    re.compile(r"ai:pull:frames:progress:[0-9a-f]{32}"),
)


async def _redis_dump(redis) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    async for raw in redis.scan_iter(match="*"):
        key = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        kind = await redis.type(raw)
        if isinstance(kind, bytes):
            kind = kind.decode()
        if kind == "string":
            value = await redis.get(raw)
        elif kind == "hash":
            value = await redis.hgetall(raw)
        elif kind == "list":
            value = await redis.lrange(raw, 0, -1)
        elif kind == "set":
            value = await redis.smembers(raw)
        elif kind == "zset":
            value = await redis.zrange(raw, 0, -1, withscores=True)
        elif kind == "stream":
            value = await redis.xrange(raw)
        else:
            value = b""
        out.append((key, repr(value)))
    return out


async def _postgres_dump(pool) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    async with pool.acquire() as conn:
        tables = await conn.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )
        for row in tables:
            name = row["table_name"]
            try:
                rows = await conn.fetch(f'SELECT * FROM "{name}"')
            except Exception:
                continue
            out.append((name, repr([dict(item) for item in rows])))
    return out


def _proc_logs(processes) -> str:
    chunks: list[str] = []
    for process in processes:
        if not process.stdout:
            continue
        fd = process.stdout.fileno()
        os.set_blocking(fd, False)
        try:
            chunk = process.stdout.read()
        except (BlockingIOError, ValueError, OSError):
            continue
        if chunk:
            chunks.append(chunk.decode("utf-8", "replace"))
    return "\n".join(chunks)


async def _assert_no_leak(env, *, node_id: str) -> None:
    await asyncio.sleep(0.5)
    redis_rows = await _redis_dump(env.redis)
    for key, value in redis_rows:
        assert CANARY not in key, key
        assert CANARY not in value, key
        if key.startswith("ai:pull:"):
            assert any(pattern.fullmatch(key) for pattern in PULL_KEY_PATTERNS), (
                f"pull key outside the grammar: {key}"
            )

    postgres_rows = await _postgres_dump(env.pool)
    for table, dump in postgres_rows:
        assert CANARY not in dump, table
    audit = [row for row in postgres_rows if row[0] in {"ai_audit_log", "audit_log"}]
    assert audit, "the audit table was not scanned"

    logs = _proc_logs(env.procs)
    assert CANARY not in logs

    # The marker really was in the request: the job row for this node exists
    # and its model was served, so the clean scan is not vacuous.
    async with env.pool.acquire() as conn:
        count = await conn.fetchval(
            "SELECT count(*) FROM ai_jobs WHERE node_id = $1", node_id
        )
    assert count >= 1


def _worker(env, worker_info) -> PullWorker:
    return PullWorker(
        agent=worker_info.agent,
        coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
        api_key=env.api_key,
        backoff_base=0.1,
    )


async def _completion_with_canary(env):
    return await env.b.post(
        "/v1/chat/completions",
        json={
            "model": env.model,
            "messages": [{"role": "user", "content": f"repeat: {CANARY}"}],
            "max_tokens": 16,
        },
        headers={"Authorization": f"Bearer {env.api_key}"},
        timeout=30,
    )


async def test_a_completed_pull_job_leaves_no_canary(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = _worker(env, worker_info)
    run = asyncio.create_task(worker.run(max_jobs=1))
    try:
        # The killed process can leave one stale park that wins a single race;
        # the worker re-parks on the restarted replica, so retry until it does.
        response = None
        for _ in range(6):
            await _wait_parked(env, worker_info.identity.node_id)
            response = await _completion_with_canary(env)
            if response.status_code == 200:
                break
            await asyncio.sleep(0.5)
        assert response is not None and response.status_code == 200, response.text
        await asyncio.wait_for(run, 30)
    finally:
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    assert worker.failures == 0
    await _assert_no_leak(env, node_id=worker_info.identity.node_id)


async def test_a_cancelled_client_leaves_no_canary(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = _worker(env, worker_info)
    run = asyncio.create_task(worker.run(max_jobs=1))
    try:
        await _wait_parked(env, worker_info.identity.node_id)
        async with env.b.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": env.model,
                "messages": [{"role": "user", "content": f"repeat: {CANARY}"}],
                "max_tokens": 64,
                "stream": True,
            },
            headers={"Authorization": f"Bearer {env.api_key}"},
            timeout=30,
        ) as response:
            assert response.status_code == 200
            lines = response.aiter_lines()
            first = await lines.__anext__()
            assert first
        # Leaving the context closes the connection; the gateway cancels the
        # job and must delete its stream.
    finally:
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    await _assert_no_leak(env, node_id=worker_info.identity.node_id)


async def test_a_worker_killed_after_ack_leaves_no_canary(real_app):
    env = real_app
    worker_info = await _register(env)
    blocked = asyncio.Event()

    async def never_uploads(*args, **kwargs):
        blocked.set()
        await asyncio.Event().wait()

    worker = _worker(env, worker_info)
    worker.upload = never_uploads  # type: ignore[method-assign]
    run = asyncio.create_task(worker.run(max_jobs=1))
    confirmation = None
    try:
        await _wait_parked(env, worker_info.identity.node_id)
        confirmation = asyncio.create_task(_completion_with_canary(env))
        await asyncio.wait_for(blocked.wait(), 15)
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        response = await asyncio.wait_for(confirmation, 20)
        assert response.status_code == 503
    finally:
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        if confirmation is not None:
            confirmation.cancel()
            await asyncio.gather(confirmation, return_exceptions=True)
    await _assert_no_leak(env, node_id=worker_info.identity.node_id)


async def test_an_expired_start_leaves_no_canary(monkeypatch):
    seed = await _seed()
    env = await _boot(
        seed,
        count=2,
        pool_size=4,
        overrides={
            # 5 s is the configured minimum for both TTLs (``ge=5``), not 1 s:
            # 1 s used to be dropped silently by ``_env``, and passing it
            # through would refuse the boot rather than shorten the window.
            "TCDN_AI_PULL_START_TIMEOUT_SECONDS": "1",
            "TCDN_AI_PULL_PARK_TTL_SECONDS": "5",
            "TCDN_AI_PULL_QUEUE_TTL_SECONDS": "5",
        },
    )
    try:
        worker_info = await _register(env)
        worker = _worker(env, worker_info)

        async def never_handles(*args, **kwargs):
            await asyncio.Event().wait()

        worker.handle = never_handles  # type: ignore[method-assign]
        run = asyncio.create_task(worker.run(max_jobs=1))
        try:
            await _wait_parked(env, worker_info.identity.node_id)
            response = await _completion_with_canary(env)
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] in {
                "pull_start_timeout",
                "worker_stream_incomplete",
                "pull_queue_expired",
            }
        finally:
            worker.stop()
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
        await _assert_no_leak(env, node_id=worker_info.identity.node_id)
    finally:
        await _teardown(seed, env.clients, env.procs)


async def test_a_killed_replica_mid_park_leaves_no_canary(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = _worker(env, worker_info)
    run = asyncio.create_task(worker.run(max_jobs=1))
    try:
        await _wait_parked(env, worker_info.identity.node_id)
        _stop(env.procs[0])
        env.procs[0] = _start(
            env.ports[0],
            pool_size=4,
            key_file=env.key_file,
            profiles_json=env.profile,
            artifact_dir=env.artifact_dir,
            idle_seconds=1.0,
        )
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                response = await env.a.get("/api/ai/v1/status")
                if response.status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
        else:
            raise AssertionError("restarted replica never became ready")
        # The killed process can leave one stale park that wins a single race;
        # the worker re-parks on the restarted replica, so retry until it does.
        response = None
        for _ in range(6):
            await _wait_parked(env, worker_info.identity.node_id)
            response = await _completion_with_canary(env)
            if response.status_code == 200:
                break
            await asyncio.sleep(0.5)
        assert response is not None and response.status_code == 200, response.text
        await asyncio.wait_for(run, 30)
    finally:
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    await _assert_no_leak(env, node_id=worker_info.identity.node_id)
