"""Authorization matrix: every route, every caller class.

Two layers:

1. **Structural sweep** -- enumerate every FastAPI route and assert that an
   anonymous caller cannot get a 2xx from anything not on the explicit public
   allowlist. This catches a newly added endpoint that forgot its auth
   dependency, which per-route tests do not.
2. **Role matrix for /api/ai/v1** -- anonymous, inference key, worker-only key,
   another tenant's key, and admin JWT are exercised against the endpoints that
   matter. Cross-tenant object access must be indistinguishable from "not
   found", never a 403 that confirms the object exists.

The allowlist is data, with a reason per entry, so adding a public endpoint is a
deliberate review decision rather than a test edit.
"""

from __future__ import annotations

import re

import pytest
from fastapi.routing import APIRoute

from app.main import app

# (regex, reason) -- every entry is an intentional unauthenticated surface.
PUBLIC_ROUTES: list[tuple[str, str]] = [
    (r"^/health$", "liveness probe"),
    (r"^/api/health/live$", "liveness probe"),
    (r"^/\.well-known/security\.txt$", "security contact (RFC 9116)"),
    (r"^/csp-report$", "browser CSP violation reports (no credentials by design)"),
    (r"^/$", "landing page"),
    (r"^/docs$|^/redoc$|^/openapi\.json$", "API documentation"),
    (r"^/auth/register$", "account creation"),
    (r"^/auth/login$", "authentication"),
    (r"^/auth/refresh$", "token refresh"),
    (r"^/auth/verify-email$", "email verification link"),
    (r"^/auth/resend-verification$", "email verification resend"),
    (r"^/auth/forgot-password$", "password reset request"),
    (r"^/auth/reset-password$", "password reset completion"),
    (r"^/auth/mfa/.*$", "second-factor challenge (session-bound)"),
    (r"^/share/.*$", "public share pages"),
    (r"^/api/share/.*$", "public share API"),
    (r"^/public/.*$", "public assets"),
    (r"^/api/public/.*$", "public CDN API"),
    (r"^/files/public/.*$", "public download of a shareable file (opaque id)"),
    (r"^/files/share/.*$", "share-link resolution by token (the token is the auth)"),
    (r"^/analytics/event$", "viewer analytics beacon (no account, no PII)"),
    (r"^/analytics/public/.*$", "public analytics for a shareable file"),
    (r"^/api/ai/v1/keys/coordinator$", "public key bundle (signature is the auth)"),
    (
        r"^/api/ai/v1/status$",
        "deployment liveness: counts and heartbeat ages only, no ids or secrets",
    ),
    (
        r"^/api/ai/v1/console/status$",
        (
            "feature probe: flag, counts and heartbeat ages only; the console "
            "needs it before a session exists to decide whether to render"
        ),
    ),
    (
        r"^/api/ai/v1/billing/webhook$",
        "signed payment callback (signature is the auth)",
    ),
    (r"^/api/ai/v1/jobs/\{job_id\}/receipt$", "worker receipt (signature is the auth)"),
    (r"^/api/ai/v1/nodes/heartbeat$", "worker heartbeat (signature is the auth)"),
    (r"^/api/ai/v1/attestations$", "attestation submission (signature is the auth)"),
    (
        r"^/api/internal/mail/inbound$",
        (
            "Posta inbound webhook (HMAC-SHA256 over the raw body is the auth; "
            "503 while the shared secret is unset, 401 on a bad signature)"
        ),
    ),
    (
        r"^/api/internal/mail/health$",
        "mail liveness probe: provider name and a boolean only, no credentials",
    ),
    (r"^/metrics$", "Prometheus scrape (deployment-gated)"),
    (r"^/webhooks?/.*$", "signed third-party callbacks"),
]

PUBLIC = [(re.compile(pattern), reason) for pattern, reason in PUBLIC_ROUTES]

SKIP_PARAM_ROUTES = True


def _is_public(path: str) -> bool:
    return any(pattern.match(path) for pattern, _ in PUBLIC)


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "00000000-0000-4000-8000-000000000000", path)


def _flatten(routes) -> list[APIRoute]:
    """FastAPI 0.141 wraps included routers; walk into them."""
    found: list[APIRoute] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
            continue
        inner = getattr(route, "original_router", None)
        if inner is not None:
            found.extend(_flatten(inner.routes))
    return found


def _routes() -> list[APIRoute]:
    return _flatten(app.routes)


def _all_paths() -> list[str]:
    paths = []
    for route in app.routes:
        path = getattr(route, "path", None)
        if path:
            paths.append(path)
    paths.extend(route.path for route in _routes())
    return paths


def test_every_route_is_either_public_or_requires_auth(client, ai_env):
    from app.ai import routes as ai_routes

    # The AI router builds its coordinator from the live DB pool. Point it at the
    # in-memory coordinator so this sweep tests authorization, not connectivity.
    ai_routes.set_coordinator_for_tests(ai_env.coordinator)
    failures: list[str] = []
    checked = 0
    for route in _routes():
        path = route.path
        if _is_public(path):
            continue
        if SKIP_PARAM_ROUTES and "{" in path:
            # Path parameters are exercised by the per-feature IDOR tests; the
            # anonymous check below still covers non-param routes structurally.
            continue
        method = min(route.methods - {"HEAD", "OPTIONS"})
        checked += 1
        try:
            response = client.request(method, path, json={})
        except Exception as exc:  # recorded as a finding
            failures.append(f"{method} {path} raised {type(exc).__name__}: {exc}")
            continue
        if response.status_code < 400:
            failures.append(f"{method} {path} -> {response.status_code}")
        elif response.status_code >= 500:
            failures.append(f"{method} {path} -> {response.status_code} (server error)")
    ai_routes.set_coordinator_for_tests(None)
    assert checked > 20, f"only {checked} routes exercised; route discovery is broken"
    assert not failures, "unauthenticated 2xx from protected routes:\n" + "\n".join(
        failures
    )


# Public surfaces that exist in other deployment shapes (CDN front door, metrics
# sidecar, provider callbacks) and therefore have no route in this process.
NOT_ROUTED = {
    r"^/$",
    r"^/share/.*$",
    r"^/api/share/.*$",
    r"^/public/.*$",
    r"^/api/public/.*$",
    r"^/metrics$",
    r"^/webhooks?/.*$",
    r"^/auth/refresh$",
    r"^/auth/mfa/.*$",
}


def _ai_surface_enabled() -> bool:
    """main.py mounts /api/ai/v1 only when ENABLE_TCDN_AI is on."""
    from app.ai.config import get_ai_settings
    from app.config import get_settings

    try:
        return get_ai_settings().is_ai_enabled_for_host(get_settings().app_env)
    except Exception:  # no AI config at all → the app cannot mount the routes
        return False


_AI_OFF = pytest.mark.skipif(
    not _ai_surface_enabled(),
    reason="ENABLE_TCDN_AI is off: the /api/ai/v1 routes are not mounted",
)


@_AI_OFF
def test_no_route_is_public_by_accident():
    """Every allowlist entry must still match a real route or be declared reserved."""
    paths = _all_paths()
    stale = [
        pattern.pattern
        for pattern, _ in PUBLIC
        if pattern.pattern not in NOT_ROUTED
        and not any(pattern.match(path) for path in paths)
    ]
    assert not stale, f"allowlist entries match no route: {stale}"


@pytest.fixture()
def ai_http(ai_env):
    from contextlib import asynccontextmanager

    import httpx

    from app.ai import routes as ai_routes

    @asynccontextmanager
    async def _client():
        ai_routes.reset_for_tests()
        ai_routes.set_coordinator_for_tests(ai_env.coordinator)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
        ai_routes.set_coordinator_for_tests(None)
        ai_routes.reset_for_tests()

    return _client


@_AI_OFF
class TestAIRoleMatrix:
    @pytest.mark.asyncio
    async def test_worker_only_key_cannot_use_inference_endpoints(
        self, ai_env, ai_http
    ):
        worker_key = await ai_env.coordinator.provision_api_key(
            ai_env.account_id, scopes=("worker",)
        )
        headers = {"Authorization": f"Bearer {worker_key}"}
        async with ai_http() as client:
            placed = await client.post(
                "/api/ai/v1/placements",
                headers=headers,
                json={"model": ai_env.model.model_id, "max_tokens": 8},
            )
            models = await client.get("/api/ai/v1/models", headers=headers)
            balance = await client.get("/api/ai/v1/balance", headers=headers)
        assert placed.status_code == 403
        assert models.status_code == 403
        # Balance is not scope-gated: it is the caller's own account.
        assert balance.status_code == 200
        assert balance.json()["account_id"] == ai_env.account_id

    @pytest.mark.asyncio
    async def test_foreign_account_gets_404_for_someone_elses_node(
        self, ai_env, ai_http
    ):
        foreign_key = await ai_env.coordinator.provision_api_key(
            "22222222-2222-4222-8222-222222222222", scopes=("worker", "inference")
        )
        async with ai_http() as client:
            response = await client.post(
                "/api/ai/v1/nodes/node_someone_else/attestation-nonce",
                headers={"Authorization": f"Bearer {foreign_key}"},
            )
        assert response.status_code == 404
        assert "node_someone_else" not in response.text

    @pytest.mark.asyncio
    async def test_foreign_account_cannot_ack_another_tenants_job(
        self, ai_env, ai_worker_factory, ai_http
    ):
        from app.ai import routes as ai_routes

        worker = await ai_worker_factory()
        async with ai_http() as client:
            placed = await client.post(
                "/api/ai/v1/placements",
                headers={"Authorization": f"Bearer {ai_env.api_key}"},
                json={"model": ai_env.model.model_id, "max_tokens": 4},
            )
            assert placed.status_code == 200, placed.text
            job_id = placed.json()["job_id"]

            foreign_key = await ai_env.coordinator.provision_api_key(
                "33333333-3333-4333-8333-333333333333", scopes=("inference",)
            )
            attack = await client.post(
                f"/api/ai/v1/jobs/{job_id}/ack",
                headers={"Authorization": f"Bearer {foreign_key}"},
                json={
                    "job_id": job_id,
                    "tokens_received": 1,
                    "output_sha256": "a" * 64,
                    "acked_at": 1,
                },
            )
        ai_routes.reset_for_tests()
        assert attack.status_code == 404
        job = await ai_env.store.get_job(job_id)
        assert job is not None and job.status != "settled"
        assert worker.identity.node_id

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path",
        [
            "/api/ai/v1/jobs/job_x/receipt",
            "/api/ai/v1/nodes/heartbeat",
            "/api/ai/v1/attestations",
            "/api/ai/v1/billing/webhook",
        ],
    )
    async def test_signature_only_endpoints_reject_oversized_bodies(
        self, ai_env, ai_http, path
    ):
        oversized = b'{"payload":"' + b"a" * (3 * 1024 * 1024) + b'"}'
        async with ai_http() as client:
            response = await client.post(
                path, content=oversized, headers={"content-type": "application/json"}
            )
        assert response.status_code == 413, response.text
        assert response.json()["error"]["code"] == "body_too_large"

    @pytest.mark.asyncio
    async def test_unknown_api_key_is_401_without_echo(self, ai_env, ai_http):
        secret = "tcdn_ai_this_is_not_a_real_key_0123456789"
        async with ai_http() as client:
            response = await client.get(
                "/api/ai/v1/models", headers={"Authorization": f"Bearer {secret}"}
            )
        assert response.status_code == 401
        assert secret not in response.text


# ── the matrix (checklist 5.3) ──────────────────────────────────────────────


def _dependency_names(dependant) -> set[str]:
    names: set[str] = set()
    stack = [dependant]
    while stack:
        node = stack.pop()
        for dependency in node.dependencies:
            names.add(getattr(dependency.call, "__name__", ""))
            stack.append(dependency)
    return names


# Classes are DERIVED from the route's dependency tree, in this order, so an
# endpoint that forgets its auth dependency cannot be classified. Only the two
# cases where auth is not a FastAPI dependency need a table entry, and each
# entry has a probe in TestAuthClassRefusals proving it actually refuses.
CLASS_RULES = [
    (
        "admin",
        "require_admin_jwt",
        "admin session JWT only: CDN API keys are refused (audit F-6)",
    ),
    ("admin", "require_admin", "admin JWT: require_admin() after get_current_user_id"),
    ("api-key", "authenticate", "AI API key bearer, scope-checked in the coordinator"),
    # R-06: /auth/setup promotes an account to admin, so it must not accept the
    # long-lived API-key credential that require_admin already refuses. Classified
    # as its own jwt variant rather than folded into the generic jwt rule, so a
    # route that quietly drops back to get_current_user_id is visible here.
    (
        "jwt",
        "get_current_user_id_jwt_only",
        "session JWT only: an API key is refused outright (R-06)",
    ),
    ("jwt", "get_current_user_id", "session JWT"),
]

INTERNAL_HOOK_PREFIX = "/api/internal/mediamtx"
SIGNATURE_PREFIXES = ("/api/ai/v1/", "/v1/", "/billing/webhook")
VIEWER_ROUTES = re.compile(
    r"^/api/live/(play/[^/]+|segments/[^/]+/[^/]+/identity|token|session|heartbeat|leave|segment/availability)$"
)


def _route_class(path: str, names: set[str]) -> tuple[str, str]:
    for cls, dependency, reason in CLASS_RULES:
        if dependency in names:
            return cls, reason
    if _is_public(path):
        return "public", "explicit allowlist entry with a reason"
    if path.startswith(INTERNAL_HOOK_PREFIX):
        return "internal-hook", "X-Hook-Secret, checked in the handler (probed below)"
    if path.startswith(SIGNATURE_PREFIXES):
        return "signature", "signed envelope or webhook HMAC (probed below)"
    if VIEWER_ROUTES.match(path):
        return (
            "viewer",
            "playback token minted by /play, presented by the viewer (probed below)",
        )
    return "unclassified", ""


def test_every_route_is_classified_by_the_credential_it_accepts():
    """The matrix itself: one class per route, derived from the dependency tree.

    A new endpoint with no auth dependency and no allowlist entry lands in
    ``unclassified`` and fails here — it cannot be forgotten, only classified
    deliberately with a probe.
    """
    counts: dict[str, int] = {}
    unclassified: list[str] = []
    for route in _routes():
        cls, _reason = _route_class(route.path, _dependency_names(route.dependant))
        counts[cls] = counts.get(cls, 0) + 1
        if cls == "unclassified":
            unclassified.append(route.path)
    assert not unclassified, f"routes with no identifiable credential: {unclassified}"
    # Vacuity controls: the sweep must see every kind of surface.
    for cls in ("public", "jwt", "admin", "signature", "viewer"):
        assert counts.get(cls, 0) > 0, f"no {cls} routes found: {counts}"
    assert counts.get("internal-hook", 0) > 0, counts


def test_viewer_session_endpoints_are_not_jwt_routes(client):
    """Control for the classification: the viewer endpoints really are public.

    If one of them started requiring a JWT it would be classified ``jwt`` and the
    refusal probe below would still pass; this pins the intended design so the
    matrix cannot drift silently.
    """
    for path in (
        "/api/live/token",
        "/api/live/session",
        "/api/live/heartbeat",
        "/api/live/leave",
        "/api/live/segment/availability",
    ):
        route = next(r for r in _routes() if r.path == path)
        assert "get_current_user_id" not in _dependency_names(route.dependant), path


class TestAuthClassRefusals:
    """Every credential class refuses a caller that does not present it."""

    def test_public_health_answers_without_credentials(self, client):
        assert client.get("/health").status_code == 200

    def test_admin_setup_refuses_an_anonymous_caller(self, client):
        """R-06: the promotion route is a jwt route, not an open bootstrap."""
        assert client.post("/auth/setup").status_code == 401

    def test_jwt_routes_refuse_an_anonymous_caller(self, client):
        for path in ("/notifications", "/auth/verification-status"):
            response = client.get(path)
            assert response.status_code in (401, 403), (path, response.status_code)

    def test_admin_routes_refuse_a_non_admin_session(
        self, client, auth_headers, mock_conn
    ):
        # The DB says this user is not an admin (conftest's fetchrow → None).
        response = client.get("/admin/health", headers=auth_headers)
        assert response.status_code == 403, response.text

    def test_internal_hooks_refuse_a_request_without_the_secret(
        self, client, monkeypatch
    ):
        from app.routes import live_internal

        monkeypatch.setattr(live_internal, "_HOOK_SECRET", "unit-test-hook-secret")
        payload = "slug=live%2Fno-such-channel"
        headers = {"content-type": "application/x-www-form-urlencoded"}
        response = client.post(
            "/api/internal/mediamtx/not-ready", content=payload, headers=headers
        )
        assert response.status_code == 403, response.text

        # Control: the same request WITH the secret is accepted, so the 403 above
        # is the secret check and not a blanket rejection.
        response = client.post(
            "/api/internal/mediamtx/not-ready",
            content=payload,
            headers={**headers, "X-Hook-Secret": "unit-test-hook-secret"},
        )
        assert response.status_code == 200, response.text

    def test_viewer_endpoints_refuse_an_unissued_token(self, client):
        response = client.post(
            "/api/live/session",
            json={"channel_slug": "no-such-channel", "session_id": "session-123"},
        )
        # Same-404: an unknown channel and an unauthorised one are indistinguishable.
        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Channel not found"

    @_AI_OFF
    def test_signature_only_ai_endpoints_refuse_an_unsigned_body(self, client, ai_env):
        from app.ai import routes as ai_routes

        ai_routes.set_coordinator_for_tests(ai_env.coordinator)
        try:
            response = client.post(
                "/api/ai/v1/jobs/job_unsigned/receipt",
                # Well-formed envelope, unsigned junk: it must fail the
                # signature check, not the parser (a 422 would prove nothing).
                json={
                    "payload": {"job_id": "job_unsigned"},
                    "key_id": "nope",
                    "alg": "Ed25519",
                    "sig": "A" * 88,
                },
            )
        finally:
            ai_routes.set_coordinator_for_tests(None)
        assert response.status_code in (400, 401, 403, 404), response.text


class TestTenantScoping:
    """Object-level authorisation on the legacy CDN routes (no IDOR, no oracle).

    Each test asserts the *query* is scoped by the caller, not merely that the
    mock returned nothing: a handler that fetches by id and filters afterwards
    would pass a status-code-only test and still leak existence through timing.
    """

    def test_live_channel_lookup_binds_the_caller_and_404s(
        self, client, auth_headers, mock_conn, test_user_id
    ):
        channel_id = "11111111-2222-4333-8444-555555555555"
        mock_conn.fetchrow.return_value = None
        response = client.get(f"/api/live/channels/{channel_id}", headers=auth_headers)
        assert response.status_code == 404
        sql, *args = mock_conn.fetchrow.call_args.args
        assert "owner_id" in sql.lower(), sql
        assert test_user_id in args, args

    def test_file_lookup_binds_the_caller_and_404s(
        self, client, auth_headers, mock_conn, test_user_id
    ):
        file_id = "22222222-3333-4444-8555-666666666666"
        mock_conn.fetchrow.return_value = None
        response = client.get(f"/files/{file_id}", headers=auth_headers)
        assert response.status_code == 404
        sql, *args = mock_conn.fetchrow.call_args.args
        assert "user_id" in sql.lower(), sql
        assert test_user_id in args, args

    def test_marking_a_foreign_notification_read_404s(
        self, client, auth_headers, mock_conn, test_user_id
    ):
        mock_conn.execute.return_value = "UPDATE 0"
        response = client.post(
            "/notifications/mark-read/33333333-4444-4555-8666-777777777777",
            headers=auth_headers,
        )
        assert response.status_code == 404
        sql, *args = mock_conn.execute.call_args.args
        assert "user_id" in sql.lower(), sql
        assert test_user_id in args, args
