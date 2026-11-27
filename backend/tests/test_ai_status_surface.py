"""The status surface split (architect ruling C4).

``/api/ai/v1/status`` is public and detail-free. It used to carry the ephemeral
store posture and Redis failure counters, which describe how the fleet's security
controls are deployed. Those moved to ``GET /api/ai/v1/admin/stores``, which is
enumerated by ``test_ai_admin_dependencies.py`` and therefore must depend on
``require_admin_jwt``.

These tests are HTTP-level on purpose: they assert what a caller actually sees,
not what a helper returns.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

from app.ai import routes as ai_routes
from app.ai import status as status_mod
from app.main import app

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _client(coordinator):
    ai_routes.reset_for_tests()
    ai_routes.set_coordinator_for_tests(coordinator)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    ai_routes.set_coordinator_for_tests(None)
    ai_routes.reset_for_tests()


@pytest.fixture
def probes_monkeypatched(monkeypatch):
    async def ok() -> dict:
        return {"status": "ok", "latency_ms": 0}

    monkeypatch.setattr(status_mod, "database_probe", ok)
    monkeypatch.setattr(status_mod, "redis_probe", ok)


class TestPublicStatus:
    async def test_the_public_payload_does_not_carry_the_store_posture(
        self, ai_env, probes_monkeypatched
    ):
        async with _client(ai_env.coordinator) as client:
            response = await client.get("/api/ai/v1/status")

        assert response.status_code == 200, response.text
        payload = response.json()
        # What it exposed before V-12 stays.
        for key in ("service", "database", "redis", "workers", "server_time"):
            assert key in payload
        # What V-12 added to the public surface is gone.
        assert "ephemeral_state" not in payload
        assert "redis_failures" not in payload


class TestAdminPosture:
    async def test_the_admin_route_returns_the_posture_and_counts(self, ai_env):
        from app.routes.admin import require_admin_jwt

        app.dependency_overrides[require_admin_jwt] = lambda: uuid4()
        try:
            async with _client(ai_env.coordinator) as client:
                response = await client.get("/api/ai/v1/admin/stores")
        finally:
            app.dependency_overrides.pop(require_admin_jwt, None)

        assert response.status_code == 200, response.text
        payload = response.json()
        assert set(payload) == {"ephemeral_state", "redis_failures"}

        posture = payload["ephemeral_state"]
        assert posture["nonce_store"] in {"redis", "in-process", "custom"}
        assert isinstance(posture["shared"], bool)
        assert all(isinstance(count, int) for count in payload["redis_failures"].values())

        # Counts and fixed labels only: no connection strings, key material or
        # hostnames anywhere in the serialised payload.
        text = json.dumps(payload)
        assert "redis://" not in text
        assert "tcdn_ai_" not in text
        assert "tcdn-ai:" not in text
        assert "." not in text  # no hostnames/IPs, not even in a detail string

    async def test_the_admin_route_refuses_without_an_admin_session(self, ai_env):
        async with _client(ai_env.coordinator) as client:
            response = await client.get(
                "/api/ai/v1/admin/stores",
                headers={"Authorization": f"Bearer {ai_env.api_key}"},
            )
        assert response.status_code in {401, 403}
