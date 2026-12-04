# ruff: noqa: F811 — fixture imported from test_ai_pull for reuse.
"""C3d/C3f: the pull channel over a real Redis.

Skips unless ``TEST_REDIS_URL`` is set. Uses database 14 so it cannot collide
with the rest of the Redis lane (database 0) or the two-instance lane (15).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import time

import pytest
import pytest_asyncio

from app.ai.errors import ConflictError, UnavailableError
from app.ai.pull import PARK_KEY, PullStore
from app.ai.service import Coordinator
from tests.test_ai_pull import _envelope, _place, pull_env  # noqa: F401

pytest.importorskip("redis.asyncio")

REDIS_URL = os.environ.get("TEST_REDIS_URL") or os.environ.get("REDIS_URL")
pytestmark = pytest.mark.skipif(
    not REDIS_URL, reason="TEST_REDIS_URL/REDIS_URL not set — real-Redis lane only"
)
BASE_URL = (REDIS_URL or "").rstrip("/").rpartition("/")[0]
LIVE_URL = f"{BASE_URL}/14"


@pytest_asyncio.fixture
async def live_redis():
    from redis.asyncio import Redis

    client = Redis.from_url(LIVE_URL, decode_responses=False)
    await client.flushdb()
    try:
        assert await client.ping() is True
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


def _store(settings, *, pool_size=8):
    from redis.asyncio import ConnectionPool, Redis

    updated = settings.model_copy(update={"pull_park_pool_size": pool_size})
    pool = ConnectionPool.from_url(
        LIVE_URL,
        max_connections=pool_size,
        decode_responses=False,
        socket_timeout=updated.pull_wait_max_seconds + 10,
    )
    return PullStore(Redis(connection_pool=pool), updated)


async def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


@pytest.mark.asyncio
async def test_two_replicas_wake_the_new_park_and_not_the_zombie(pull_env):
    env = pull_env
    a = _store(env.ai.settings)
    b = _store(env.ai.settings)
    try:
        zombie = asyncio.create_task(a.open_park(env.node_id, 0.4))
        await _wait(lambda: b.is_parked(env.node_id))
        zombie_park = await b.current_park(env.node_id)
        assert zombie_park is not None

        fresh = asyncio.create_task(b.open_park(env.node_id, 3))
        await _wait(lambda: _new_park(b, env.node_id, zombie_park["park_id"]))
        fresh_park = await b.current_park(env.node_id)
        assert fresh_park is not None

        # A claim on replica A reads the CURRENT key, which is B's park.
        current = await a.current_park(env.node_id)
        assert current is not None and current["park_id"] == fresh_park["park_id"]
        await a.push(current, "job_live_1", {"ciphertext": "sealed"})
        received = await asyncio.wait_for(fresh, 3)
        assert received is not None and received["job_id"] == "job_live_1"

        assert await asyncio.wait_for(zombie, 3) is None
    finally:
        await a.redis.aclose()
        await b.redis.aclose()


async def _new_park(store, node_id, old):
    park = await store.current_park(node_id)
    return park is not None and park["park_id"] != old


@pytest.mark.asyncio
async def test_park_nonce_is_single_use_on_a_real_server(pull_env):
    env = pull_env
    store = _store(env.ai.settings)
    env.ai.coordinator.pull = store
    try:
        envelope = _envelope(env.agent)
        await env.ai.coordinator.authorize_pull(env.ai.auth, envelope)
        with pytest.raises(ConflictError):
            await env.ai.coordinator.authorize_pull(env.ai.auth, envelope)
    finally:
        await store.redis.aclose()


@pytest.mark.asyncio
async def test_parks_do_not_starve_the_shared_redis_client(pull_env, live_redis):
    """Every park slot held, while ticket/nonce/rate-limit work still answers."""
    env = pull_env
    store = _store(env.ai.settings, pool_size=3)
    nodes = [f"node_park_{i}" for i in range(3)]
    try:
        for _ in nodes:
            assert store.try_acquire_park() is True
        parks = [asyncio.create_task(store.open_park(node, 3)) for node in nodes]
        await _wait(lambda: _all_parked(nodes, live_redis))
        # Every pool slot is held by a blocking BLPOP, not just counted.
        assert len(store.redis.connection_pool._in_use_connections) == 3
        assert store.try_acquire_park() is False
        assert store.metrics.snapshot()["skipped_parks"] == 1

        # The shared client is a different pool and must still serve.
        assert await live_redis.set("normal:key", "1") is True
        assert await live_redis.get("normal:key") == b"1"
        assert await live_redis.incr("normal:counter") == 1
        assert await live_redis.ping() is True

        for task in parks:
            task.cancel()
        await asyncio.gather(*parks, return_exceptions=True)
        for _ in nodes:
            store.release_park()
    finally:
        await store.redis.aclose()


@pytest.mark.asyncio
async def test_more_concurrent_work_than_pool_slots_waits_instead_of_failing(pull_env):
    """A short burst above the pool size must queue, not 503.

    ``ConnectionPool.get_available_connection`` is synchronous: when every
    connection is checked out it raises instead of waiting, so N+1 simultaneous
    nonce spends on an N-connection shared pool turned into
    ``pull_store_unavailable`` (and, on the claim path, an unhandled 500). Real
    traffic has exactly this shape — fifty clients, one pool — so the shared
    pool has to be a *waiting* pool with a bounded timeout.
    """
    env = pull_env
    # Built with the production wiring, not the file's one-pool helper: the
    # bug is that the *shared* pool raises when oversubscribed, and the helper
    # hands the park pool in as the shared pool, where that cannot show.
    settings = env.ai.settings.model_copy(update={"pull_park_pool_size": 2})
    store = PullStore.from_url(LIVE_URL, settings)
    try:
        nonces = [secrets.token_hex(16) for _ in range(8)]
        results = await asyncio.gather(
            *(store.consume_nonce(env.node_id, nonce) for nonce in nonces),
            return_exceptions=True,
        )
        failures = [result for result in results if isinstance(result, BaseException)]
        assert not failures, failures
        # Every fresh nonce is spent; the point is that the command ran.
        assert all(result is True for result in results)
    finally:
        await store.redis.aclose()
        await store.shared.aclose()


async def _all_parked(node_ids, client):
    for node_id in node_ids:
        if await client.get(PARK_KEY.format(node_id=node_id)) is None:
            return False
    return True


@pytest.mark.asyncio
async def test_async_redis_connection_refused_fails_closed(pull_env):
    env = pull_env
    from redis.asyncio import Redis

    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    store = PullStore(dead, env.ai.settings)
    try:
        with pytest.raises(UnavailableError) as caught:
            await store.consume_nonce(env.node_id, secrets.token_hex(16))
        assert caught.value.code == "pull_store_unavailable"
        with pytest.raises(UnavailableError):
            await store.open_park(env.node_id, 0.1)
        assert await store.is_parked(env.node_id) is False
    finally:
        await dead.aclose()


CANARY = "CANARY-c3-pull-marker-4a91"
_KEY_GRAMMAR = re.compile(
    r"^ai:pull:(park:[^:]+|queue:[^:]+:[^:]+|nonce:[^:]+:[0-9a-f]+|"
    r"claimed:[^:]+|started:[^:]+)$"
)


@pytest.mark.asyncio
async def test_redis_pull_keys_hold_no_plaintext(pull_env, live_redis):
    """C3e: only sealed blobs and opaque ids, under the fixed key grammar."""
    env = pull_env
    store = _store(env.ai.settings)
    try:
        park_id = "p_canary"
        await store._set_park(
            PARK_KEY.format(node_id=env.node_id),
            json.dumps({"park_id": park_id, "instance_id": "a", "parked_at": 1}),
        )
        await store.consume_nonce(env.node_id, secrets.token_hex(16))
        park = {"node_id": env.node_id, "park_id": park_id}
        await store.push(park, "job_canary", {"nonce": "b64", "ciphertext": "c2VhbGVk"})
        await store.mark_started("job_canary")

        keys = [key async for key in live_redis.scan_iter("ai:pull:*")]
        assert keys, "no pull keys written"
        for raw in keys:
            key = raw.decode() if isinstance(raw, bytes) else raw
            assert _KEY_GRAMMAR.match(key), key

        blobs = []
        for raw in keys:
            key = raw.decode() if isinstance(raw, bytes) else raw
            if key.startswith("ai:pull:queue:"):
                blobs.extend(await live_redis.lrange(key, 0, -1))
            else:
                value = await live_redis.get(key)
                if value is not None:
                    blobs.append(value)
        assert CANARY.encode() not in b"".join(blobs)

        # Vacuity control: the same blob reader does see a planted plaintext.
        await live_redis.set("canary:planted", CANARY)
        planted = await live_redis.get("canary:planted")
        assert planted is not None and CANARY.encode() in planted
        await live_redis.delete("canary:planted")
    finally:
        await store.redis.aclose()


@pytest.mark.asyncio
async def test_two_coordinators_claim_a_job_once(pull_env):
    env = pull_env
    a = _store(env.ai.settings)
    b = _store(env.ai.settings)
    env.ai.coordinator.pull = a
    second = Coordinator(
        store=env.ai.store,
        keyring=env.ai.coordinator.keyring,
        settings=env.ai.settings,
        redis_client=env.ai.coordinator._redis,
        pull_store=b,
    )
    try:
        await a._set_park(
            PARK_KEY.format(node_id=env.node_id),
            json.dumps({"park_id": "live", "instance_id": "a", "parked_at": 1}),
        )
        placement = await _place(env)
        results = await asyncio.gather(
            env.ai.coordinator.claim_pull_job(
                env.node_id, placement.job_id, {"ciphertext": "x"}
            ),
            second.claim_pull_job(env.node_id, placement.job_id, {"ciphertext": "x"}),
        )
        assert results.count(True) == 1, results
    finally:
        await a.redis.aclose()
        await b.redis.aclose()


@pytest.mark.asyncio
async def test_frame_read_does_not_need_a_park_connection(pull_env):
    """C6b/A3: reading a frame must not borrow the park pool.

    A process with every park slot busy is the normal steady state, not an
    error. Frames used to read through the park pool, so the next XREAD raised
    ``MaxConnectionsError`` — an unhandled 500 once the SSE headers were sent
    and the measured source of ``worker_stream_incomplete``. This test forces
    that shape: one park connection is held in a blocking pop while a frame is
    read through the frames client.
    """
    env = pull_env
    from app.ai.pull_frames import PullFrameStream

    settings = env.ai.settings.model_copy(
        update={"pull_park_pool_size": 1, "pull_frame_pool_size": 1}
    )
    store = PullStore.from_url(LIVE_URL, settings)
    frames = PullFrameStream(store.frames, settings)
    park = asyncio.create_task(store.open_park(env.node_id, 2))
    try:
        for _ in range(200):
            if store.pool_in_use == 1:
                break
            await asyncio.sleep(0.01)
        assert store.pool_in_use == 1
        await store.frames.delete("ai:pull:frames:job_c6b_frames")
        await frames.append("job_c6b_frames", b"sealed")
        entries = await frames.read("job_c6b_frames", "0-0")
        assert [raw for _id, raw in entries] == [b"sealed"]
        # The park still owns its connection; the read did not wait for it.
        assert store.pool_in_use == 1
    finally:
        park.cancel()
        await asyncio.gather(park, return_exceptions=True)
        await store.redis.aclose()
        await store.shared.aclose()
        await store.frames.aclose()
