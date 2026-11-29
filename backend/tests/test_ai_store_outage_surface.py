"""A Redis outage must not become a 503 on the money-in or admin surfaces (R1).

The coordinator's Redis-backed limiter is on the inference paths only. Two
surfaces must stay reachable while it is down:

* the Paystack webhook — both the CDN subscription webhook and the AI credit
  webhook are signature-authenticated and cannot ask a client to retry with a
  key; a 503 there delays money from landing and invites duplicate deliveries;
* every admin route — a session JWT, no API key, no limiter.

The admin test uses a **real session token** minted the way
``test_admin_jwt_only.py`` mints it (``create_access_token`` + the mocked admin
lookup), not a dependency override, so it also proves the route's credential
path end to end (R6).
"""

from __future__ import annotations

import pytest
from starlette.requests import Request

from app.ai import routes as ai_routes
from app.ai.errors import AIError, UnavailableError
from app.ai.routes import ai_error_handler


class BrokenLimiter:
    """Stands in for a Redis-backed limiter that cannot reach Redis."""

    async def allow(self, key: str, *, cost: int = 1):
        raise UnavailableError(
            "rate limit store is unavailable", code="rate_limit_unavailable"
        )


@pytest.fixture
def ai_override(ai_env):
    if not ai_env:
        pytest.skip("ENABLE_TCDN_AI is off: /api/ai/v1 is not mounted")
    ai_routes.set_coordinator_for_tests(ai_env.coordinator)
    try:
        yield ai_env
    finally:
        ai_routes.set_coordinator_for_tests(None)
        ai_routes.reset_for_tests()


def _break_redis_limiter(coordinator) -> None:
    coordinator._rate_limiter = BrokenLimiter()


class TestAdminSurvivesRedisOutage:
    def test_a_real_admin_session_reaches_the_store_posture_with_redis_down(
        self, client, ai_override, mock_conn, admin_headers, ai_surface_mounted
    ):
        _break_redis_limiter(ai_override.coordinator)
        mock_conn.fetchrow.return_value = {"is_admin": True}

        # admin_headers is a genuine session JWT (conftest mints it with
        # create_access_token); only the coordinator is overridden.
        response = client.get("/api/ai/v1/admin/stores", headers=admin_headers)

        assert response.status_code == 200, response.text
        assert set(response.json()) == {"ephemeral_state", "redis_failures"}

    def test_the_admin_routes_do_not_depend_on_the_rate_limiter(self):
        # Structural guard: an admin route that later gains authenticate() would
        # acquire a Redis-backed 503 surface. Walk the dependency trees instead
        # of trusting this test's fixtures.
        for route in ai_routes.admin_router.routes:
            names: set[str] = set()
            stack = [route.dependant]
            while stack:
                current = stack.pop()
                if current.call is not None:
                    names.add(getattr(current.call, "__name__", ""))
                stack.extend(current.dependencies)
            assert "authenticate" not in names, (route.path, sorted(names))
            assert "require_admin_jwt" in names, (route.path, sorted(names))


class TestWebhooksSurviveRedisOutage:
    def test_the_ai_credit_webhook_is_not_503_with_redis_down(
        self, client, ai_override, ai_surface_mounted
    ):
        _break_redis_limiter(ai_override.coordinator)

        response = client.post(
            "/api/ai/v1/billing/webhook",
            content=b'{"event":"charge.success"}',
            headers={"x-paystack-signature": "not-a-real-signature"},
        )

        assert response.status_code != 503, response.text
        assert response.json()["error"]["code"] != "rate_limit_unavailable"

    def test_the_cdn_paystack_webhook_is_not_503_with_redis_down(
        self, client, ai_override
    ):
        _break_redis_limiter(ai_override.coordinator)

        response = client.post(
            "/billing/webhook",
            content=b'{"event":"charge.success"}',
            headers={"x-paystack-signature": "not-a-real-signature"},
        )

        assert response.status_code != 503, response.text

    def test_neither_webhook_depends_on_the_api_key_limiter(self):
        for router in (ai_routes.router,):
            for route in router.routes:
                path = getattr(route, "path", "")
                if not path.endswith("/billing/webhook"):
                    continue
                names: set[str] = set()
                stack = [route.dependant]
                while stack:
                    current = stack.pop()
                    if current.call is not None:
                        names.add(getattr(current.call, "__name__", ""))
                    stack.extend(current.dependencies)
                assert "authenticate" not in names, (path, sorted(names))


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/ai/v1/jobs",
            "headers": [],
            "query_string": b"",
        }
    )


class TestRetryAfterOnStoreOutages:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "code", ["rate_limit_unavailable", "ticket_store_unavailable"]
    )
    async def test_a_store_outage_says_when_to_retry(self, code):
        response = await ai_error_handler(
            _request(),
            UnavailableError("store unavailable", code=code),
        )
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "2"

    @pytest.mark.asyncio
    async def test_a_replayed_ticket_is_not_advertised_as_retryable(self):
        # A replay is the client's mistake, not a transient outage: retrying it
        # must not be encouraged with Retry-After.
        from app.ai.errors import ReplayError

        response = await ai_error_handler(
            _request(), ReplayError("ticket has already been used")
        )
        assert response.status_code == 400
        assert "Retry-After" not in response.headers

    @pytest.mark.asyncio
    async def test_an_explicit_retry_after_still_wins(self):
        response = await ai_error_handler(
            _request(),
            AIError(
                "busy",
                code="rate_limit_unavailable",
                details={"retry_after": 11},
            ),
        )
        assert response.headers["Retry-After"] == "11"
