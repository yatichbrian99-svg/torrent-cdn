# ruff: noqa: F811
"""C4/F7: stop and start the real Redis container during each pull phase.

The coordinator must fail closed (a stable error, never a hang), the worker must
keep parking instead of dying with Redis, and a new job must work once Redis is
back. The container is the dev compose one; the test skips where it is absent.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time

import httpx
import pytest

from app.ai.pull_worker import PullWorker
from tests.test_ai_pull_real_app import (  # noqa: F401
    real_app,
)
from tests.test_ai_pull_worker import _completion, _register, _wait_parked

DSN = os.environ.get("TEST_POSTGRES_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
LANE = pytest.mark.skipif(
    not DSN or not REDIS,
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
)

pytestmark = [pytest.mark.asyncio, LANE]

#: The container that serves TEST_REDIS_URL. C8 requires an isolated Redis for
#: long and outage runs, so the name is overridable instead of hard-coded.
CONTAINER = os.environ.get("TCDN_TEST_REDIS_CONTAINER", "tcdn-ai-dev-redis-1")


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(
            ["docker", "inspect", CONTAINER],
            capture_output=True,
            timeout=20,
            check=False,
        ).returncode
        == 0
    )


if not _docker_available():  # pragma: no cover - lane without compose
    pytestmark.append(pytest.mark.skip(reason="dev Redis container is not running"))


def _docker(action: str) -> None:
    subprocess.run(
        ["docker", action, CONTAINER],
        check=True,
        capture_output=True,
        timeout=60,
    )


async def _wait_up(env, timeout: float = 40.0) -> None:
    """Wait for every client the app uses, not just the CDN's.

    Pull state lives in the pull store's own database (C5/L2), so its client
    has its own pooled connections to a server that was just restarted. Waiting
    only on the CDN client left the pull pool holding sockets to the old
    process, and the next park assertion read "never parked" from a dead
    connection.
    """
    clients = [env.redis, *([env.pull_redis] if hasattr(env, "pull_redis") else [])]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if all([await client.ping() for client in clients]):
                return
        except Exception:
            pass
        await asyncio.sleep(0.2)
    raise AssertionError("Redis did not come back")


async def _wait_down(env, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            await env.redis.ping()
        except Exception:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("Redis is still answering after docker stop")


def _worker(env, worker_info) -> PullWorker:
    return PullWorker(
        agent=worker_info.agent,
        coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
        api_key=env.api_key,
        backoff_base=0.1,
        backoff_max=0.5,
    )


async def test_a_redis_outage_during_park_and_claim_recovers(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = _worker(env, worker_info)
    _docker("stop")
    await _wait_down(env)
    run = asyncio.create_task(worker.run(max_jobs=1))
    try:
        # Parks fail while Redis is gone; the loop retries rather than exiting.
        await asyncio.sleep(1.5)
        assert not run.done()
        _docker("start")
        await _wait_up(env)

        await _wait_parked(env, worker_info.identity.node_id)
        response = await _completion(env, "after redis restart")
        assert response.status_code == 200, response.text
        await asyncio.wait_for(run, 30)
    finally:
        _docker("start")
        await _wait_up(env)
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    assert worker.failures > 0
    assert worker.jobs == 1


async def test_a_redis_outage_during_upload_recovers(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = _worker(env, worker_info)
    entered = asyncio.Event()
    release = asyncio.Event()
    upload = worker.upload

    async def gated(*args, **kwargs):
        entered.set()
        await release.wait()
        return await upload(*args, **kwargs)

    worker.upload = gated  # type: ignore[method-assign]
    run = asyncio.create_task(worker.run(max_jobs=1))
    try:
        await _wait_parked(env, worker_info.identity.node_id)
        confirmation = asyncio.create_task(_completion(env, "upload outage"))
        await asyncio.wait_for(entered.wait(), 15)
        _docker("stop")
        await _wait_down(env)
        release.set()
        response = await asyncio.wait_for(confirmation, 20)
        assert response.status_code in {500, 503}, response.text

        _docker("start")
        await _wait_up(env)
        await _wait_parked(env, worker_info.identity.node_id)
        second = await _completion(env, "after upload outage")
        assert second.status_code == 200, second.text
        await asyncio.wait_for(run, 30)
    finally:
        _docker("start")
        await _wait_up(env)
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    assert worker.jobs == 1
    assert worker.failures >= 1


async def test_a_redis_outage_during_consume_recovers(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = _worker(env, worker_info)
    # No job budget. The worker increments ``jobs`` only after its upload
    # succeeds and exits at ``max_jobs``; with a one-job budget the park that
    # proves recovery may never happen (the job can finish and the loop exit
    # before the outage), which made this test a coin flip. The loop runs until
    # the test stops it, so the second completion is necessarily served by a
    # re-parked worker.
    run = asyncio.create_task(worker.run())
    try:
        await _wait_parked(env, worker_info.identity.node_id)
        try:
            async with env.b.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": env.model,
                    "messages": [{"role": "user", "content": "consume outage"}],
                    "max_tokens": 64,
                    "stream": True,
                },
                headers={"Authorization": f"Bearer {env.api_key}"},
                timeout=30,
            ) as response:
                assert response.status_code == 200
                lines = response.aiter_lines()
                await lines.__anext__()
                _docker("stop")
                await _wait_down(env)
                async for _line in lines:
                    pass
        except httpx.HTTPError:
            pass

        _docker("start")
        await _wait_up(env)
        # No process restart: the same app processes and the same worker loop
        # must re-park once Redis answers again.
        await _wait_parked(env, worker_info.identity.node_id)
        response = await _completion(env, "after consume outage")
        assert response.status_code == 200, response.text
        assert not run.done()  # still parking, not restarted
    finally:
        _docker("start")
        await _wait_up(env)
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    assert worker.jobs >= 1
    assert worker.parks >= 2


async def test_redis_restart_past_park_ttl_recovers_every_phase():
    """C8/W1: stop Redis past the park TTL, restart, and run a full job.

    No process is restarted. The park key is allowed to expire while the server
    is down; after it comes back the worker must park again within a bounded
    time, and the next job must exercise claim, frames and consume end to end.
    """
    env = None
    seed = None
    run = None
    worker = None
    from tests.test_ai_pull_real_app import _boot, _seed, _teardown

    seed = await _seed()
    env = await _boot(
        seed,
        count=1,
        pool_size=4,
        overrides={"TCDN_AI_PULL_PARK_TTL_SECONDS": "5"},
    )
    # One process here, so the helper's ``b`` client is None.
    env.b = env.a
    try:
        worker_info = await _register(env)
        worker = _worker(env, worker_info)
        run = asyncio.create_task(worker.run(max_jobs=1))
        await _wait_parked(env, worker_info.identity.node_id)
        _docker("stop")
        await _wait_down(env)
        # Past the 5 s park TTL: the key written before the stop is gone, so the
        # park observed afterwards is a new one, not the old key surviving.
        await asyncio.sleep(7)
        assert not run.done()
        _docker("start")
        await _wait_up(env)
        await _wait_parked(env, worker_info.identity.node_id, timeout=30.0)
        assert worker.parks >= 2
        response = await _completion(env, "after restart past park ttl")
        assert response.status_code == 200, response.text
        await asyncio.wait_for(run, 30)
        assert worker.jobs == 1
    finally:
        _docker("start")
        if env is not None:
            await _wait_up(env)
        if worker is not None:
            worker.stop()
        if run is not None:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
        if env is not None and seed is not None:
            await _teardown(seed, env.clients, env.procs)
