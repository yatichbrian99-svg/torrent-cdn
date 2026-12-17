"""C3a: the park route long-polls, returns 204, and refuses at capacity."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.ai import routes as ai_routes
from app.ai.errors import AIError
from tests.test_ai_pull import _claim, _envelope, _place, pull_env  # noqa: F401


@pytest_asyncio.fixture
async def park_client(pull_env):  # noqa: F811
    app = FastAPI()
    app.include_router(ai_routes.pull_router)
    app.add_exception_handler(AIError, ai_routes.ai_error_handler)
    app.dependency_overrides[ai_routes.authenticate] = lambda: pull_env.ai.auth
    app.dependency_overrides[ai_routes.get_coordinator] = lambda: (
        pull_env.ai.coordinator
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, pull_env


async def _wait(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


@pytest.mark.asyncio
async def test_park_returns_the_claimed_envelope(park_client):
    client, env = park_client
    envelope = _envelope(env.agent, wait_seconds=5)
    request = asyncio.create_task(
        client.post(
            f"/api/ai/v1/nodes/{env.node_id}/pull",
            json=envelope.model_dump(mode="json"),
        )
    )
    await _wait(lambda: env.pull.is_parked(env.node_id))

    placement = await _place(env)
    assert await _claim(env, placement.job_id, {"ciphertext": "abc"}) is True

    response = await asyncio.wait_for(request, 3)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["job_id"] == placement.job_id
    assert body["sealed"] == {"ciphertext": "abc"}
    assert await env.pull.is_parked(env.node_id) is False


@pytest.mark.asyncio
async def test_park_times_out_with_204(park_client):
    client, env = park_client
    envelope = _envelope(env.agent, wait_seconds=1)
    response = await client.post(
        f"/api/ai/v1/nodes/{env.node_id}/pull",
        json=envelope.model_dump(mode="json"),
    )
    assert response.status_code == 204
    assert response.content == b""
    assert await env.pull.is_parked(env.node_id) is False


@pytest.mark.asyncio
async def test_capacity_refuses_before_parking(park_client):
    client, env = park_client
    for _ in range(env.pull.capacity):
        assert env.pull.try_acquire_park()
    try:
        envelope = _envelope(env.agent)
        response = await client.post(
            f"/api/ai/v1/nodes/{env.node_id}/pull",
            json=envelope.model_dump(mode="json"),
        )
    finally:
        for _ in range(env.pull.capacity):
            env.pull.release_park()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "pull_capacity"
    assert response.headers["Retry-After"] == "1"
    assert await env.pull.is_parked(env.node_id) is False
    assert env.pull.metrics.snapshot()["skipped_parks"] == 1
