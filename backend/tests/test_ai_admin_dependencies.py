"""Every AI admin route, enumerated: admin authority is a session JWT only.

``require_admin_jwt`` on each route is easy to check by eye once and easy to
forget on the next route someone adds. This test enumerates
``admin_router.routes`` instead: a new admin route that does not depend on
``require_admin_jwt`` fails here even if its own tests pass, and every
enumerated route is probed with both credential types the coordinator and the
CDN mint — a valid ``tcdn_ai_`` API key and a ``tcdn_`` CDN API key.

The sharp edge is the refusal happening **before** any database or admin
lookup: neither credential is a JWT, so neither can even probe admin state.
The control at the end proves the probe is not a blanket rejection: with the
dependency overridden, a real admin gets through.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

from app.ai import routes as ai_routes
from app.main import app


def _ai_surface_enabled() -> bool:
    from app.ai.config import get_ai_settings
    from app.config import get_settings

    try:
        return get_ai_settings().is_ai_enabled_for_host(get_settings().app_env)
    except Exception:  # no AI config at all → the routes are not mounted
        return False


pytestmark = pytest.mark.skipif(
    not _ai_surface_enabled(),
    reason="ENABLE_TCDN_AI is off: /api/ai/v1/admin is not mounted",
)

#: A syntactically valid CDN API key (``tcdn_`` + 43 chars). It is not a JWT, so
#: the refusal must come from the credential type, not from a database lookup.
CDN_KEY_HEADERS = {"Authorization": "Bearer tcdn_" + "A" * 43}

#: One call per route, with the shape the handler expects. Query parameters are
#: irrelevant: authentication is resolved first, so these never reach the body.
ADMIN_CALLS: list[tuple[str, str, dict | None]] = [
    (
        "POST",
        "/api/ai/v1/admin/verification",
        {"job_id": "job_probe", "outputs": {}},
    ),
    (
        "POST",
        "/api/ai/v1/admin/api-keys",
        {"account_id": "11111111-1111-4111-8111-111111111111", "scopes": "inference"},
    ),
    ("GET", "/api/ai/v1/admin/kill-switch", None),
    # Ephemeral-store posture (C4): admin-only, authenticated like the rest.
    ("GET", "/api/ai/v1/admin/stores", None),
    # Verification coverage (C6b/Part 3): sampled, completed, lost-by-reason.
    ("GET", "/api/ai/v1/admin/verification-coverage", None),
    # Canonical-count shadow aggregates (B2): read-only, admin-only.
    ("GET", "/api/ai/v1/admin/tokenizer-shadow", None),
    # Push/pull worker health (C2/P4): admin-only, public status keeps its keys.
    ("GET", "/api/ai/v1/admin/workers", None),
    (
        "POST",
        "/api/ai/v1/admin/kill-switch",
        {"paused": True, "reason": "credential probe"},
    ),
    # C10/C-PRIV: load the private canary bank / read registry counts. The
    # load path is server config, so no body or query names a file.
    ("POST", "/api/ai/v1/admin/canaries/load", None),
    ("GET", "/api/ai/v1/admin/canaries", None),
    ("GET", "/api/ai/v1/admin/payments-live", None),
    (
        "POST",
        "/api/ai/v1/admin/payments-live",
        {"paused": True, "reason": "credential probe"},
    ),
    (
        "POST",
        "/api/ai/v1/admin/refunds",
        {
            "account_id": "11111111-1111-4111-8111-111111111111",
            "amount_micro": 1,
            "reason": "credential probe",
            "reference": "credential-probe",
        },
    ),
]

REFUSAL_STATUSES = {401, 403}


@asynccontextmanager
async def ai_api(env):
    ai_routes.reset_for_tests()
    ai_routes.set_coordinator_for_tests(env.coordinator)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    ai_routes.set_coordinator_for_tests(None)
    ai_routes.reset_for_tests()


def _dependency_names(dependant) -> set[str]:
    """Every callable in the route's dependency tree, recursively."""
    names: set[str] = set()
    stack = [dependant]
    while stack:
        current = stack.pop()
        if current.call is not None:
            names.add(getattr(current.call, "__name__", repr(current.call)))
        stack.extend(current.dependencies)
    return names


def _enumerated_routes() -> list[tuple[str, str]]:
    routes: list[tuple[str, str]] = []
    for route in ai_routes.admin_router.routes:
        for method in sorted(route.methods):
            routes.append((method, route.path))
    return routes


class TestEveryAdminRouteRequiresAdminJwt:
    def test_the_enumeration_matches_the_router(self):
        # The snapshot and the router must agree in both directions: a route
        # added without the dependency fails here, and a route added with the
        # dependency fails until it is probed below.
        assert sorted(_enumerated_routes()) == sorted(
            (method, path) for method, path, _ in ADMIN_CALLS
        )

    def test_each_route_depends_on_require_admin_jwt(self):
        missing = []
        for route in ai_routes.admin_router.routes:
            names = _dependency_names(route.dependant)
            if "require_admin_jwt" not in names:
                missing.append((sorted(route.methods), route.path, sorted(names)))
        assert not missing, (
            "admin routes must depend on require_admin_jwt, never on a "
            f"dependency that accepts API keys: {missing}"
        )


class TestBothCredentialTypesAreRefused:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,path,body", ADMIN_CALLS)
    async def test_a_valid_ai_api_key_is_refused(self, ai_env, method, path, body):
        # ai_env's key is real, active, and carries inference+worker scopes: it is
        # exactly what a deployment would hold, and it must not be admin.
        headers = {"Authorization": f"Bearer {ai_env.api_key}"}
        async with ai_api(ai_env) as client:
            response = await client.request(method, path, json=body, headers=headers)
        assert response.status_code in REFUSAL_STATUSES, (
            f"{method} {path} accepted an AI API key: {response.status_code} "
            f"{response.text[:200]}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,path,body", ADMIN_CALLS)
    async def test_a_cdn_api_key_is_refused(self, ai_env, method, path, body):
        async with ai_api(ai_env) as client:
            response = await client.request(
                method, path, json=body, headers=CDN_KEY_HEADERS
            )
        assert response.status_code in REFUSAL_STATUSES, (
            f"{method} {path} accepted a CDN API key: {response.status_code} "
            f"{response.text[:200]}"
        )

    @pytest.mark.asyncio
    async def test_no_credentials_is_refused(self, ai_env):
        async with ai_api(ai_env) as client:
            response = await client.get("/api/ai/v1/admin/kill-switch")
        assert response.status_code in REFUSAL_STATUSES


class TestTheProbeIsNotABlanketRejection:
    @pytest.mark.asyncio
    async def test_an_admin_session_reaches_the_handler(self, ai_env):
        # A control: override the admin dependency and the same route answers.
        # Without this, every refusal above would also pass on a router that is
        # simply broken.
        from app.routes.admin import require_admin_jwt

        admin_id = uuid4()
        app.dependency_overrides[require_admin_jwt] = lambda: admin_id
        try:
            async with ai_api(ai_env) as client:
                response = await client.get(
                    "/api/ai/v1/admin/kill-switch",
                    headers=CDN_KEY_HEADERS,  # ignored: the dependency is overridden
                )
        finally:
            app.dependency_overrides.pop(require_admin_jwt, None)
        assert response.status_code == 200, response.text
        assert "paused" in response.json()
