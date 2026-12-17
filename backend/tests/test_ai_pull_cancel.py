"""C4/G1: what a cancelled park does to the job, the connection and the keys.

A blocking pop is the one place where a client disconnect can strand a claimed
job: the server has already removed the item from the queue when the socket is
dropped. ``PullStore`` therefore moves the item to a per-park inflight list
with ``BLMOVE`` and, on cancellation, fails whatever moved. These tests use a
real Redis (database 14, the pull lane) and assert the four properties the
brief asks for: no silently lost job, no leaked queue key, a clean pool, and a
connection that still answers in order afterwards.
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from app.ai.pull import INFLIGHT_KEY, QUEUE_KEY, PullStore

pytest.importorskip("redis.asyncio")

REDIS_URL = os.environ.get("TEST_REDIS_URL") or os.environ.get("REDIS_URL")
pytestmark = pytest.mark.skipif(
    not REDIS_URL, reason="TEST_REDIS_URL/REDIS_URL not set — real-Redis lane only"
)
BASE_URL = (REDIS_URL or "").rstrip("/").rpartition("/")[0]
LIVE_URL = f"{BASE_URL}/14"


@pytest.fixture
def settings():
    from app.ai.config import AISettings

    return AISettings(
        pull_transport_enabled=True,
        pull_park_pool_size=4,
        pull_wait_max_seconds=5,
        pull_queue_ttl_seconds=30,
        pull_park_ttl_seconds=20,
    )


async def _cleanup(store):
    await store.redis.flushdb()
    await store.redis.aclose()


async def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


async def _park_keys(store):
    keys = []
    async for key in store.redis.scan_iter(match="ai:pull:*"):
        keys.append(key.decode() if isinstance(key, bytes) else str(key))
    return sorted(keys)


@pytest.mark.asyncio
async def test_cancel_while_parked_leaves_a_clean_pool_and_no_keys(settings):
    store = PullStore.from_url(LIVE_URL, settings)
    try:
        await store.redis.flushdb()
        assert store.try_acquire_park() is True
        task = asyncio.create_task(store.open_park("node-cancel", 5))
        await _wait(lambda: store.is_parked("node-cancel"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        store.release_park()

        # (c) the connection that was holding the blocking pop is usable and
        # still in step: a normal command answered correctly is only possible
        # if no stale BLPOP reply is waiting on the socket.
        assert await store.redis.ping() is True
        await store.redis.set("probe:a", b"1")
        await store.redis.set("probe:b", b"2")
        assert await store.redis.get("probe:a") == b"1"
        assert await store.redis.get("probe:b") == b"2"

        assert await _park_keys(store) == []
        assert store.active_parks == 0
        assert store.pool_in_use == 0
    finally:
        await _cleanup(store)


@pytest.mark.asyncio
async def test_a_job_moved_to_inflight_then_cancelled_is_early_failed(settings):
    """The deterministic form of the pop/cancel race.

    A cancelled ``read_response`` cannot tell us whether the server already
    moved the item, so the item is moved to the inflight list *by the server*
    and the store's recovery must hand it to the early-failure callback.
    """
    store = PullStore.from_url(LIVE_URL, settings)
    lost: list[str] = []

    async def on_lost(job_id: str) -> None:
        lost.append(job_id)

    store.on_lost_handoff = on_lost
    try:
        await store.redis.flushdb()
        task = asyncio.create_task(store.open_park("node-race", 5))
        await _wait(lambda: store.is_parked("node-race"))
        park = await store.current_park("node-race")
        assert park is not None
        inflight = INFLIGHT_KEY.format(node_id="node-race", park_id=park["park_id"])
        # Simulate the exact state after the server moved the item and the
        # client died before it could read the reply.
        await store.redis.rpush(
            inflight, json.dumps({"job_id": "job-raced", "sealed": {}}).encode()
        )
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert lost == ["job-raced"]
        assert not await store.redis.exists(inflight)
        assert store.pool_in_use == 0
    finally:
        await _cleanup(store)


@pytest.mark.asyncio
async def test_a_real_race_ends_delivered_or_early_failed_never_lost(settings):
    """Push and cancel in the same tick; assert the invariant, not the timing."""
    store = PullStore.from_url(LIVE_URL, settings)
    lost: list[str] = []

    async def on_lost(job_id: str) -> None:
        lost.append(job_id)

    store.on_lost_handoff = on_lost
    try:
        await store.redis.flushdb()
        task = asyncio.create_task(store.open_park("node-tick", 5))
        await _wait(lambda: store.is_parked("node-tick"))
        park = await store.current_park("node-tick")
        assert park is not None
        await store.push(park, "job-tick", {"ciphertext": "sealed"})
        task.cancel()
        delivered = None
        try:
            delivered = await task
        except asyncio.CancelledError:
            pass

        if delivered is not None:
            assert delivered["job_id"] == "job-tick"
        else:
            assert lost == ["job-tick"]
        # Either way the job is not sitting in a queue nobody reads.
        queue = QUEUE_KEY.format(node_id="node-tick", park_id=park["park_id"])
        assert await store.redis.llen(queue) == 0
        assert store.pool_in_use == 0
    finally:
        await _cleanup(store)


@pytest.mark.asyncio
async def test_200_rapid_park_cancel_cycles_do_not_leak(settings):
    store = PullStore.from_url(LIVE_URL, settings)
    try:
        await store.redis.flushdb()
        for index in range(200):
            node_id = f"node-cycle-{index}"
            assert store.try_acquire_park() is True
            task = asyncio.create_task(store.open_park(node_id, 5))
            await _wait(lambda n=node_id: store.is_parked(n))
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            store.release_park()

        assert store.active_parks == 0
        assert store.pool_in_use == 0
        keys = await _park_keys(store)
        assert keys == [], keys
    finally:
        await _cleanup(store)


@pytest.mark.asyncio
async def test_park_then_job_is_delivered_and_inflight_is_cleared(settings):
    """The non-cancelled path must not leave the item in the inflight list."""
    store = PullStore.from_url(LIVE_URL, settings)
    try:
        await store.redis.flushdb()
        task = asyncio.create_task(store.open_park("node-ok", 5))
        await _wait(lambda: store.is_parked("node-ok"))
        park = await store.current_park("node-ok")
        assert park is not None
        await store.push(park, "job-ok", {"ciphertext": "sealed"})
        item = await task
        assert item is not None and item["job_id"] == "job-ok"
        inflight = INFLIGHT_KEY.format(node_id="node-ok", park_id=park["park_id"])
        assert await store.redis.llen(inflight) == 0
        assert store.pool_in_use == 0
    finally:
        await _cleanup(store)
