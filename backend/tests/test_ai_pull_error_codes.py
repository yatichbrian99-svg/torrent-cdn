"""C6b/A3: capacity is a stable code, never an unexplained 500.

The 1800 s soak produced 703 ``Internal Server Error`` responses. Every one was
a Redis pool failure escaping as an unhandled exception: ``MaxConnectionsError``
from a saturated pool and ``ConnectionError`` from a recycled socket. These
tests inject each failure at the boundary it was measured on and require a
machine-readable code plus a ``Retry-After``.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import MaxConnectionsError

from app.ai.errors import UnavailableError
from app.ai.pull_frames import PullFrameStream
from app.ai.routes import ai_redis_error_handler
from app.ai.routes_openai import stream_error_payload


class _Exhausted:
    """A Redis client whose every command hits a saturated pool."""

    async def xread(self, *_args, **_kwargs):
        raise MaxConnectionsError("Too many connections")

    async def xadd(self, *_args, **_kwargs):
        raise MaxConnectionsError("Too many connections")


class _Settings:
    pull_frame_stream_maxlen = 16
    pull_frame_ttl_seconds = 60


@pytest.mark.asyncio
async def test_a_burst_of_pool_waits_polls_instead_of_killing_the_stream():
    # A poll with no free connection is "no frames this tick"; the gateway polls
    # again. Only a run of failures is a store outage.
    stream = PullFrameStream(_Exhausted(), _Settings())
    for _ in range(stream.MAX_READ_FAILURES):
        assert await stream.read("job", "0-0") == []
    with pytest.raises(UnavailableError) as caught:
        await stream.read("job", "0-0")
    assert caught.value.code == "pull_frame_store_unavailable"
    assert caught.value.details["retry_after"] == 1


@pytest.mark.asyncio
async def test_a_saturated_pool_on_a_frame_upload_is_the_same_code():
    stream = PullFrameStream(_Exhausted(), _Settings())
    with pytest.raises(UnavailableError) as caught:
        await stream.append("job", b"sealed")
    assert caught.value.code == "pull_frame_store_unavailable"


def _client_raising(exc: BaseException) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(type(exc), ai_redis_error_handler)

    @app.get("/v1/chat/completions")
    async def boom():
        raise exc

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "exc",
    [MaxConnectionsError("Too many connections"), RedisConnectionError("reset")],
)
def test_a_pool_failure_through_http_is_503_with_a_code_and_retry_after(exc):
    response = _client_raising(exc).get("/v1/chat/completions")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["error"]["code"] == "pull_store_unavailable"
    assert response.headers["Retry-After"] == "1"


def test_a_failure_after_the_sse_headers_keeps_a_code():
    # A mid-stream failure cannot become an HTTP status; the only signal left
    # is the error event. A generic exception must not escape the generator.
    payload = stream_error_payload(MaxConnectionsError("Too many connections"))
    assert payload["error"]["code"] == "worker_stream_failed"
    ai = stream_error_payload(
        UnavailableError("pull frame stream went idle", code="worker_stream_incomplete")
    )
    assert ai["error"]["code"] == "worker_stream_incomplete"


def test_the_error_shapes_are_json_serialisable():
    # Regression guard: the error event is written with json.dumps, so a
    # non-serialisable detail would itself become an unhandled stream error.
    json.dumps(stream_error_payload(MaxConnectionsError("x")))
