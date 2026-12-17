"""C3f: a real Redis container outage during park and during claim.

Opt-in because it stops the shared dev container for a few seconds:

    TCDN_PULL_OUTAGE_TEST=1 TEST_REDIS_URL=redis://127.0.0.1:6379/0 \\
      .venv/bin/python -m pytest tests/test_ai_pull_outage.py -q

The normal suite never sees this file's side effects.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path

import pytest

from app.ai.errors import UnavailableError
from app.ai.pull import PullStore
from tests.test_ai_pull import _place, pull_env  # noqa: F401

pytest.importorskip("redis.asyncio")
REDIS_URL = os.environ.get("TEST_REDIS_URL")
COMPOSE = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "tcdn-ai"
    / "docker-compose.dev.yml"
)
pytestmark = pytest.mark.skipif(
    not os.environ.get("TCDN_PULL_OUTAGE_TEST") or not REDIS_URL,
    reason="opt-in real-container outage lane",
)
BASE_URL = (REDIS_URL or "").rstrip("/").rpartition("/")[0]
LIVE_URL = f"{BASE_URL}/14"


def _compose(action: str) -> None:
    subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE), action, "redis"],
        check=True,
        capture_output=True,
    )


async def _wait_ping(url, *, up=True, timeout=20.0):
    from redis.asyncio import Redis

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        client = Redis.from_url(url, socket_connect_timeout=0.3)
        try:
            ok = await client.ping() is True
        except Exception:
            ok = False
        finally:
            await client.aclose()
        if ok is up:
            return
        await asyncio.sleep(0.2)
    raise AssertionError(f"redis did not become {'up' if up else 'down'}")


def _store(settings):
    from redis.asyncio import ConnectionPool, Redis

    pool = ConnectionPool.from_url(
        LIVE_URL,
        max_connections=8,
        decode_responses=False,
        socket_timeout=1,
        socket_connect_timeout=1,
    )
    return PullStore(Redis(connection_pool=pool), settings)


@pytest.mark.asyncio
async def test_park_and_claim_fail_closed_and_recover(pull_env):  # noqa: F811
    env = pull_env
    store = _store(env.ai.settings.model_copy(update={"pull_wait_max_seconds": 25}))
    env.ai.coordinator.pull = store
    try:
        await _wait_ping(LIVE_URL, up=True)
        await store._set_park(
            f"ai:pull:park:{env.node_id}",
            '{"park_id": "outage", "instance_id": "a", "parked_at": 1}',
        )
        placement = await _place(env)

        parked = asyncio.create_task(store.open_park(env.node_id, 10))
        await asyncio.sleep(0.2)

        _compose("stop")
        await _wait_ping(LIVE_URL, up=False)
        with pytest.raises(UnavailableError) as park_error:
            await asyncio.wait_for(parked, 15)
        assert park_error.value.code == "pull_store_unavailable"

        with pytest.raises(UnavailableError) as claim_error:
            await env.ai.coordinator.claim_pull_job(
                env.node_id, placement.job_id, {"ciphertext": "x"}
            )
        assert claim_error.value.code == "pull_store_unavailable"

        job = await env.ai.store.get_job(placement.job_id)
        assert job is not None and job.status == "failed"
        assert await env.ai.store.held_micro(env.ai.account_id) == 0

        # Recovery without a process restart.
        _compose("start")
        await _wait_ping(LIVE_URL, up=True)
        assert await store.consume_nonce(env.node_id, "a" * 32) is True
        parked_now = asyncio.create_task(store.open_park(env.node_id, 0.3))
        await asyncio.sleep(0.1)
        assert await store.is_parked(env.node_id) is True
        assert await asyncio.wait_for(parked_now, 3) is None
    finally:
        _compose("start")
        await _wait_ping(LIVE_URL, up=True)
        await store.redis.aclose()
