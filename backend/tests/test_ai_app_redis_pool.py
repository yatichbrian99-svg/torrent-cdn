"""C6b/A2: a burst of health checks must not replace the CDN Redis client.

``get_redis`` pings on every call. With a non-waiting pool, the ping is the
first command to be refused when the pool is busy, and the old code treated
that as "Redis is gone": it closed the client and built another one. Fifty
concurrent requests therefore created dozens of pools — the smoke measured 67
connections named ``app-cdn`` against a cap of 4. A waiting pool plus "busy is
not dead" keeps one client and one bounded set of connections.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest

REDIS_URL = os.environ.get("TEST_REDIS_URL") or os.environ.get("REDIS_URL")
pytestmark = pytest.mark.skipif(
    not REDIS_URL, reason="TEST_REDIS_URL/REDIS_URL not set — real-Redis lane only"
)


@pytest.mark.asyncio
async def test_concurrent_health_checks_keep_one_client(monkeypatch):
    # The suite-wide autouse fixture replaces ``app.database.get_redis`` with a
    # mock; this test is about the real function, so undo that patch here.
    monkeypatch.undo()
    monkeypatch.setenv("TCDN_AI_REDIS_APP_POOL_SIZE", "4")
    import app.database as database

    old_client = database.redis_client
    old_settings = database.settings
    database.redis_client = None
    database.settings = SimpleNamespace(redis_url=REDIS_URL)
    try:
        clients = await asyncio.gather(*(database.get_redis() for _ in range(60)))
        assert all(client is not None for client in clients)
        assert len({id(client) for client in clients}) == 1
        client = clients[0]
        assert client.connection_pool.max_connections == 4
        assert client.connection_pool.connection_kwargs["client_name"].startswith(
            "app-cdn:"
        )
    finally:
        client = database.redis_client
        if client is not None:
            await client.aclose()
        database.redis_client = old_client
        database.settings = old_settings
