"""C4/F2: the gateway consumes a pull worker's frame stream from Redis.

The frames are exactly the push path's: token frames are decrypted with the
same session key and sequence AAD, and the final frame is the signed receipt.
The gateway therefore produces the same SSE/JSON, the same measurement and the
same shadow recording; only the transport differs.
"""

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.ai import crypto
from app.ai.gateway import Gateway
from app.ai.pull import QUEUE_KEY, PullStore
from app.ai.pull_frames import PullFrameStream
from tcdn_ai_sdk.protocol import (
    FINAL_FRAME,
    TOKEN_FRAME,
    encode_frame,
    session_context,
    stream_aad,
)

pytest.importorskip("redis.asyncio")

REDIS_URL = os.environ.get("TEST_REDIS_URL") or os.environ.get("REDIS_URL")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not REDIS_URL,
        reason="TEST_REDIS_URL/REDIS_URL not set — real-Redis lane only",
    ),
]
BASE_URL = (REDIS_URL or "").rstrip("/").rpartition("/")[0]
LIVE_URL = f"{BASE_URL}/14"


def _final() -> bytes:
    return encode_frame(FINAL_FRAME, json.dumps({"sig": "signed"}).encode())


@pytest_asyncio.fixture
async def gateway_env(ai_env, ai_worker_factory):
    from redis.asyncio import Redis

    redis = Redis.from_url(LIVE_URL, decode_responses=False)
    await redis.flushdb()
    agent = await ai_worker_factory()
    node = await ai_env.store.get_node(agent.identity.node_id)
    assert node is not None
    node.transport = "pull"
    settings = ai_env.settings.model_copy(
        update={
            "pull_transport_enabled": True,
            "pull_park_pool_size": 2,
            "pull_start_timeout_seconds": 60.0,
            "pull_gateway_idle_timeout_seconds": 0.2,
            "pull_claim_ttl_seconds": 120,
            "pull_upload_max_bytes": 8192,
        }
    )
    pull = PullStore(redis, settings)
    ai_env.coordinator.settings = settings
    ai_env.coordinator.pull = pull
    ai_env.coordinator.pull_frames = PullFrameStream(redis, settings)
    park_id = "p-gw"
    await pull._set_park(
        f"ai:pull:park:{node.node_id}",
        json.dumps(
            {"park_id": park_id, "instance_id": "test", "parked_at": int(time.time())}
        ),
    )
    try:
        yield SimpleNamespace(
            ai=ai_env,
            agent=agent,
            node=node,
            redis=redis,
            pull=pull,
            settings=settings,
            gateway=Gateway(ai_env.coordinator),
            park_id=park_id,
        )
    finally:
        await redis.flushdb()
        await redis.aclose()


async def _stream(env):
    return await env.gateway.open(env.ai.auth, _request(env))


def _request(env):
    from app.ai.gateway import ChatRequest

    return ChatRequest(
        model=env.ai.model.model_id,
        messages=[{"role": "user", "content": "hello"}],
        max_tokens=8,
        temperature=0.7,
        top_p=1.0,
        stop=[],
        stream=False,
        include_usage=False,
    )


async def _sealed(env, job_id):
    key = QUEUE_KEY.format(node_id=env.node.node_id, park_id=env.park_id)
    entries = await env.redis.lrange(key, 0, -1)
    assert entries, "the sealed payload was not enqueued"
    return json.loads(entries[-1])["sealed"]


async def _w2c(env, job_id):
    sealed = await _sealed(env, job_id)
    shared = crypto.x25519_shared_secret(
        env.agent.identity.session_private_key, sealed["client_public_key"]
    )
    _c2w, w2c = crypto.derive_session_keys(
        shared,
        salt=crypto.b64d(sealed["salt"]),
        context=session_context(job_id),
    )
    return w2c


async def test_the_gateway_delivers_tokens_and_records_the_measurement(gateway_env):
    env = gateway_env
    stream = await _stream(env)
    w2c = await _w2c(env, stream.job_id)
    token = crypto.aead_encrypt(w2c, b"Hello", stream_aad(stream.job_id, 0))

    # A second Redis client is a second replica: the consumer did not upload.
    from redis.asyncio import Redis

    other = Redis.from_url(LIVE_URL, decode_responses=False)
    producer = PullFrameStream(other, env.settings)
    try:
        await producer.append(stream.job_id, encode_frame(TOKEN_FRAME, token))
        await producer.append(stream.job_id, _final())
    finally:
        await other.aclose()

    result = await env.gateway.complete(env.ai.auth, stream)

    assert result.text == "Hello"
    measurement = await env.ai.store.get_gateway_measurement(stream.job_id)
    assert measurement is not None
    assert measurement["token_frames"] == 1
    assert measurement["output_sha256"] == crypto.sha256_hex(b"Hello")
    assert await env.ai.coordinator.pull_frames.exists(stream.job_id) is False


async def test_idle_without_any_frame_fails_early_and_releases_the_hold(gateway_env):
    env = gateway_env
    env.ai.coordinator.settings = env.settings.model_copy(
        update={"pull_gateway_idle_timeout_seconds": 0.05}
    )
    stream = await _stream(env)

    with pytest.raises(Exception) as caught:
        async for _event in stream.events:
            pass

    assert getattr(caught.value, "code", None) == "worker_stream_incomplete"
    # F8: the idle ending is an operator-visible counter, not just a 503.
    dispatch = env.ai.coordinator.pull.metrics.snapshot()
    assert dispatch["idle_timeouts"] == 1
    assert await env.ai.coordinator.pull_frames.in_flight() == 0
    job = await env.ai.store.get_job(stream.job_id)
    assert job is not None and job.status == "failed"
    assert await env.ai.coordinator.pull_frames.exists(stream.job_id) is False


async def test_a_client_disconnect_deletes_the_stream_and_never_reoffers(gateway_env):
    env = gateway_env
    stream = await _stream(env)
    w2c = await _w2c(env, stream.job_id)
    token = crypto.aead_encrypt(w2c, b"partial", stream_aad(stream.job_id, 0))
    await env.ai.coordinator.pull_frames.append(
        stream.job_id, encode_frame(TOKEN_FRAME, token)
    )

    events = stream.events
    first = await anext(events)
    assert first == ("token", "partial")
    await events.aclose()

    assert await env.ai.coordinator.pull_frames.exists(stream.job_id) is False
    job = await env.ai.store.get_job(stream.job_id)
    assert job is not None and job.status == "placed"
    assert job.dispatched_at is not None
    # Never re-offered: the claim record is present and the job is dispatched.
    assert (
        await env.ai.coordinator.claim_pull_job(
            env.node.node_id, stream.job_id, {"ciphertext": "again"}
        )
        is False
    )


async def test_a_frame_that_does_not_authenticate_is_a_retryable_upstream_failure(
    gateway_env,
):
    """F1-f: the *worker's* stream is at fault, so the customer can retry.

    A frame that does not authenticate looks identical whether the worker died
    mid-answer or sent something this session cannot open. Returning 400 told an
    SDK never to retry a request that another worker could have answered; the
    gateway now answers with the retryable ``worker_stream_incomplete`` (503) the
    dead-stream paths already use, and keeps the crypto code as the named cause.
    """
    from app.ai.errors import UnavailableError

    env = gateway_env
    stream = await _stream(env)
    # Not encrypted with this session: the decoder must refuse it.
    await env.ai.coordinator.pull_frames.append(
        stream.job_id, encode_frame(TOKEN_FRAME, b"not-ciphertext")
    )

    with pytest.raises(UnavailableError) as info:
        async for _event in stream.events:
            pass
    assert info.value.status_code == 503
    assert info.value.code == "worker_stream_incomplete"
    assert info.value.details["cause"] == "aead_auth_failed"
    assert await env.ai.coordinator.pull_frames.exists(stream.job_id) is False


async def test_a_genuine_aead_failure_is_still_a_client_error():
    """F1-f's other half: the crypto class itself did not become retryable.

    Only the gateway's relay of a worker frame is an upstream failure. Where the
    customer's own input is decoded (the worker's request decrypt, tickets,
    receipts) an unauthentic ciphertext is still a 400 ``aead_auth_failed``.
    """
    with pytest.raises(crypto.CryptoError) as info:
        crypto.aead_decrypt(b"k" * 32, b"not-ciphertext", b"")
    assert info.value.status_code == 400
    assert info.value.code == "aead_auth_failed"


async def test_a_pull_placement_through_the_gateway_is_scheduled_once(gateway_env):
    env = gateway_env
    stream = await _stream(env)

    job = await env.ai.store.get_job(stream.job_id)
    assert job is not None
    assert job.dispatched_at is not None
    assert job.node_id == env.node.node_id
    record = await env.pull.claim_record(stream.job_id)
    assert record is not None and record["node_id"] == env.node.node_id
    # Only one handoff exists for the job.
    key = QUEUE_KEY.format(node_id=env.node.node_id, park_id=env.park_id)
    assert await env.redis.llen(key) == 1
    await stream.events.aclose()
