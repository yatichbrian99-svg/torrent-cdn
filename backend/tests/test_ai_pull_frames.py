# ruff: noqa: F811 — fixtures are imported from test_ai_pull for reuse.
"""C4/F1: the streaming frame upload, its proof and its caps.

Real Redis (database 14) because the frames live in a stream; the claim,
placement and job records stay in the in-memory store, which is what the claim
logic itself uses. The route is exercised through ASGI so header parsing, body
streaming and error mapping are all real.
"""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.ai import crypto
from app.ai import routes as ai_routes
from app.ai.clock import now_unix
from app.ai.errors import AIError
from app.ai.pull import PARK_KEY, PullStore
from app.ai.pull_frames import FRAMES_KEY, PullFrameStream
from app.ai.service import PULL_START_DOMAIN
from tcdn_ai_sdk.protocol import (
    FINAL_FRAME,
    MAX_FRAME_BYTES,
    TOKEN_FRAME,
    encode_frame,
)
from tests.test_ai_pull import (  # noqa: F401
    _place,
    pull_env,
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


def _final_frame(**overrides) -> bytes:
    document = {"job_id": "j", "sig": "signed"}
    document.update(overrides)
    return encode_frame(FINAL_FRAME, json.dumps(document).encode())


def _headers(agent, job_id: str, claim_id: str, *, signer=None, node_id=None):
    payload = {
        "node_id": node_id or agent.identity.node_id,
        "job_id": job_id,
        "claim_id": claim_id,
        "sent_at": int(now_unix()),
    }
    signer = signer or agent
    return {
        "X-TCDN-Node-Id": payload["node_id"],
        "X-TCDN-Claim-Id": claim_id,
        "X-TCDN-Sent-At": str(payload["sent_at"]),
        "X-TCDN-Signature": crypto.sign(
            PULL_START_DOMAIN, payload, signer.identity.identity_private_key
        ),
    }


@pytest_asyncio.fixture
async def frames(pull_env):
    from redis.asyncio import Redis

    env = pull_env
    redis = Redis.from_url(LIVE_URL, decode_responses=False)
    await redis.flushdb()
    settings = env.ai.settings.model_copy(
        update={
            "pull_transport_enabled": True,
            "pull_park_pool_size": 2,
            "pull_claim_ttl_seconds": 120,
            "pull_upload_max_bytes": 4096,
            "pull_frame_stream_maxlen": 16,
            "pull_frame_backpressure_seconds": 5.0,
        }
    )
    store = PullStore(redis, settings)
    store.on_lost_handoff = env.ai.coordinator.pull.on_lost_handoff
    env.pull = store
    env.ai.coordinator.pull = store
    env.ai.coordinator.settings = settings
    env.ai.coordinator.pull_frames = PullFrameStream(redis, settings)
    app = FastAPI()
    app.include_router(ai_routes.pull_router)
    app.add_exception_handler(AIError, ai_routes.ai_error_handler)
    app.dependency_overrides[ai_routes.authenticate] = lambda: env.ai.auth
    app.dependency_overrides[ai_routes.get_coordinator] = lambda: env.ai.coordinator
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            yield client, env
        finally:
            await redis.flushdb()
            await redis.aclose()


async def _started(env):
    await env.pull._set_park(
        PARK_KEY.format(node_id=env.node_id),
        json.dumps({"park_id": "p-frames", "instance_id": "t", "parked_at": 1}),
    )
    placement = await _place(env)
    assert await env.ai.coordinator.claim_pull_job(
        env.node_id, placement.job_id, {"ciphertext": "sealed"}
    )
    claim = await env.pull.claim_record(placement.job_id)
    assert claim is not None
    assert await env.ai.coordinator.mark_pull_started(
        placement.job_id, claim["claim_id"]
    )
    return placement.job_id, claim["claim_id"]


async def test_a_complete_upload_lands_token_and_final(frames):
    client, env = frames
    job_id, claim_id = await _started(env)
    body = encode_frame(TOKEN_FRAME, b"ciphertext-1") + _final_frame()

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=body,
        headers=_headers(env.agent, job_id, claim_id),
    )

    assert response.status_code == 200, response.text
    assert response.json()["frames"] == 2
    assert await env.ai.coordinator.pull_frames.length(job_id) == 2
    assert await env.ai.coordinator.pull_frames.in_flight() == 1
    key = FRAMES_KEY.format(job_id=job_id)
    assert await env.ai.coordinator.pull_frames.redis.ttl(key) > 0


async def test_a_frame_over_the_protocol_cap_is_refused(frames):
    client, env = frames
    job_id, claim_id = await _started(env)
    # A header claiming more than the decoder's cap, with no body allocated.
    body = bytes([TOKEN_FRAME]) + (MAX_FRAME_BYTES + 1).to_bytes(4, "big")

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=body,
        headers=_headers(env.agent, job_id, claim_id),
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_frame"
    assert await env.ai.coordinator.pull_frames.exists(job_id) is False


async def test_the_total_cap_stops_the_upload(frames):
    client, env = frames
    job_id, claim_id = await _started(env)
    body = (
        b"".join(encode_frame(TOKEN_FRAME, b"x" * 500) for _ in range(10))
        + _final_frame()
    )

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=body,
        headers=_headers(env.agent, job_id, claim_id),
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "pull_upload_too_large"


async def test_missing_final_is_refused_and_leaves_no_stream(frames):
    client, env = frames
    job_id, claim_id = await _started(env)

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=encode_frame(TOKEN_FRAME, b"only-a-token"),
        headers=_headers(env.agent, job_id, claim_id),
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "missing_final"
    assert await env.ai.coordinator.pull_frames.exists(job_id) is False


async def test_a_tampered_final_frame_is_refused(frames):
    client, env = frames
    job_id, claim_id = await _started(env)
    body = encode_frame(FINAL_FRAME, b"not-a-receipt")

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=body,
        headers=_headers(env.agent, job_id, claim_id),
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_frame"


async def test_another_node_cannot_upload(frames, ai_worker_factory):
    client, env = frames
    job_id, claim_id = await _started(env)
    other = await ai_worker_factory()

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=_final_frame(),
        headers=_headers(other, job_id, claim_id, node_id=env.node_id, signer=other),
    )

    assert response.status_code == 403
    assert await env.ai.coordinator.pull_frames.exists(job_id) is False


async def test_a_replayed_upload_is_refused(frames):
    client, env = frames
    job_id, claim_id = await _started(env)
    headers = _headers(env.agent, job_id, claim_id)
    url = f"/api/ai/v1/jobs/{job_id}/pull-frames"

    first = await client.post(url, content=_final_frame(), headers=headers)
    second = await client.post(url, content=_final_frame(), headers=headers)

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "pull_upload_replayed"


async def test_an_upload_after_failure_is_refused(frames):
    client, env = frames
    job_id, claim_id = await _started(env)
    assert await env.ai.coordinator.fail_pull_job(job_id, "pull_worker_failed")

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=_final_frame(),
        headers=_headers(env.agent, job_id, claim_id),
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "job_failed"


async def test_an_upload_before_the_start_ack_is_refused(frames):
    client, env = frames
    await env.pull._set_park(
        PARK_KEY.format(node_id=env.node_id),
        json.dumps({"park_id": "p-nostart", "instance_id": "t", "parked_at": 1}),
    )
    placement = await _place(env)
    assert await env.ai.coordinator.claim_pull_job(
        env.node_id, placement.job_id, {"ciphertext": "sealed"}
    )
    claim = await env.pull.claim_record(placement.job_id)

    response = await client.post(
        f"/api/ai/v1/jobs/{placement.job_id}/pull-frames",
        content=_final_frame(),
        headers=_headers(env.agent, placement.job_id, claim["claim_id"]),
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "pull_not_started"


async def test_a_full_stream_refuses_with_backpressure(frames):
    client, env = frames
    job_id, claim_id = await _started(env)
    for _ in range(env.ai.settings.pull_frame_stream_maxlen):
        await env.ai.coordinator.pull_frames.append(
            job_id, encode_frame(TOKEN_FRAME, b"x")
        )

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=encode_frame(TOKEN_FRAME, b"y") + _final_frame(),
        headers=_headers(env.agent, job_id, claim_id),
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "pull_backpressure"
    assert env.ai.coordinator.pull.metrics.snapshot()["backpressure_aborts"] == 1
    assert response.headers["Retry-After"] == "2"
    assert env.ai.coordinator.pull.metrics.snapshot()["backpressure_aborts"] == 1


async def test_a_slow_upload_with_no_consumer_is_refused(frames):
    client, env = frames
    job_id, claim_id = await _started(env)
    env.ai.coordinator.settings = env.ai.settings.model_copy(
        update={"pull_frame_backpressure_seconds": 0.05}
    )

    async def trickle():
        yield encode_frame(TOKEN_FRAME, b"a")
        await asyncio.sleep(0.2)
        yield _final_frame()

    response = await client.post(
        f"/api/ai/v1/jobs/{job_id}/pull-frames",
        content=trickle(),
        headers=_headers(env.agent, job_id, claim_id),
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "pull_backpressure"
    assert env.ai.coordinator.pull.metrics.snapshot()["backpressure_aborts"] == 1
