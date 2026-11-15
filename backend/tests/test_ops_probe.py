"""The staging-only hop probe: gate, absence in production, and no header echo.

SECURITY ASSESSMENT §O.3 asks for the X-Forwarded-For entry count to be
observed rather than assumed. That tool is a measurement endpoint, so the tests
that matter are the ones proving it cannot be used as a foothold:

* with the flag off (the default) the path is not routed at all;
* with the flag on and no ``STAGING_DEPLOYMENT=true`` the process refuses to
  start rather than serving it;
* the response carries counts and the caller's own resolved address, never any
  other header value.
"""

from __future__ import annotations

import pytest

from app.routes import ops_probe
from app.routes.admin import require_admin_jwt

GOOD_SECRET = "this-is-a-32-char-secret-for-testing-only!!"
PROBE_PATH = "/api/internal/hop-probe"


def _fresh_settings(monkeypatch, **env):
    """Clear the settings cache with a controlled environment."""
    from app.config import get_settings

    monkeypatch.setenv("JWT_SECRET", env.pop("jwt_secret", GOOD_SECRET))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return get_settings


def _production_env(monkeypatch, **overrides):
    """Everything production requires, so a test fails on the gate it targets."""
    env = {
        "APP_ENV": "production",
        "APP_URL": "https://www.torrentcdn.store",
        "TRUSTED_HOSTS": "www.torrentcdn.store,.onrender.com",
        "MEDIAMTX_HOOK_SECRET": "test-hook-secret-0123456789",
        "ADMIN_SETUP_ENABLED": "false",
    }
    env.update(overrides)
    return _fresh_settings(monkeypatch, **env)


class TestProbeGate:
    """config.get_settings() decides whether the route may exist."""

    def test_default_is_off_and_nothing_raises(self, monkeypatch):
        get_settings = _fresh_settings(monkeypatch)
        monkeypatch.delenv("TRUSTED_PROXY_HOPS_PROBE", raising=False)
        settings = get_settings()
        assert settings.trusted_proxy_hops_probe is False
        get_settings.cache_clear()

    def test_production_refuses_to_boot_with_the_probe_on(self, monkeypatch):
        """The whole point: an operator cannot leave it on in production."""
        get_settings = _production_env(monkeypatch, TRUSTED_PROXY_HOPS_PROBE="true")
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "TRUSTED_PROXY_HOPS_PROBE=true without STAGING_DEPLOYMENT=true" in str(
            exc.value
        )
        get_settings.cache_clear()

    def test_staging_deployment_may_turn_it_on(self, monkeypatch):
        get_settings = _production_env(
            monkeypatch,
            TRUSTED_PROXY_HOPS_PROBE="true",
            STAGING_DEPLOYMENT="true",
        )
        settings = get_settings()
        assert settings.trusted_proxy_hops_probe is True
        get_settings.cache_clear()

    def test_development_may_turn_it_on(self, monkeypatch):
        """Local proxy work is the other legitimate user."""
        get_settings = _fresh_settings(
            monkeypatch, APP_ENV="development", TRUSTED_PROXY_HOPS_PROBE="true"
        )
        assert get_settings().trusted_proxy_hops_probe is True
        get_settings.cache_clear()


class TestProbeRouteAbsent:
    """With the flag off there is no handler to reach."""

    def test_not_mounted_on_the_real_app(self):
        """The shipped app is imported with the default env (flag off)."""
        from app.main import app

        paths = {getattr(route, "path", None) for route in app.routes}
        assert PROBE_PATH not in paths

    def test_unknown_path_behaviour(self):
        from starlette.testclient import TestClient

        from app.main import app

        with TestClient(app) as client:
            response = client.get(PROBE_PATH)
        assert response.status_code == 404


class TestProbeHandler:
    """The handler's shape: counts and one address, never the header."""

    USER_ID = "11111111-1111-4111-8111-111111111111"

    @staticmethod
    def _app(authenticated: bool = True):
        from uuid import UUID

        from fastapi import FastAPI

        application = FastAPI()
        application.include_router(ops_probe.router)
        if authenticated:
            application.dependency_overrides[require_admin_jwt] = lambda: UUID(
                TestProbeHandler.USER_ID
            )
        return application

    @pytest.fixture
    def probe_env(self, monkeypatch):
        get_settings = _fresh_settings(
            monkeypatch,
            APP_ENV="development",
            TRUSTED_PROXY_HOPS="2",
            EDGE_PROXY_AUTH="edge-shared-secret",
            EDGE_PROXY_AUTH_HOPS="1",
            TRUSTED_PROXY_HOPS_PROBE="true",
        )
        yield get_settings
        get_settings.cache_clear()

    def test_direct_render_chain_reports_two_entries(self, probe_env):
        from starlette.testclient import TestClient

        headers = {"x-forwarded-for": "198.51.100.7, 203.0.113.254"}
        with TestClient(self._app()) as client:
            body = client.get(PROBE_PATH, headers=headers).json()

        assert body["entries"] == 2
        assert body["expected_hops"] == 2
        assert body["matches_expected"] is True
        assert body["edge_authenticated"] is False
        assert body["effective_hops"] == 2
        assert body["resolved_ip"] == "198.51.100.7"

    def test_frontend_rewrite_adds_one_hop_only_with_the_secret(self, probe_env):
        from starlette.testclient import TestClient

        headers = {
            "x-forwarded-for": "198.51.100.7, 203.0.113.254, 10.0.0.9",
            "x-edge-proxy-auth": "edge-shared-secret",
        }
        with TestClient(self._app()) as client:
            body = client.get(PROBE_PATH, headers=headers).json()

        assert body["edge_authenticated"] is True
        assert body["effective_hops"] == 3
        assert body["expected_hops"] == 3
        assert body["resolved_ip"] == "198.51.100.7"

    def test_a_forged_edge_header_does_not_buy_the_extra_hop(self, probe_env):
        from starlette.testclient import TestClient

        headers = {
            "x-forwarded-for": "198.51.100.7, 203.0.113.254, 10.0.0.9",
            "x-edge-proxy-auth": "wrong-secret",
        }
        with TestClient(self._app()) as client:
            body = client.get(PROBE_PATH, headers=headers).json()

        assert body["edge_authenticated"] is False
        assert body["effective_hops"] == 2

    def test_no_header_value_is_echoed(self, probe_env):
        """The edge and peer addresses must not appear anywhere in the body."""
        from starlette.testclient import TestClient

        headers = {"x-forwarded-for": "198.51.100.7, 203.0.113.254"}
        with TestClient(self._app()) as client:
            raw = client.get(PROBE_PATH, headers=headers).text

        assert "203.0.113.254" not in raw, "the hop we do not resolve was echoed"
        assert "198.51.100.7" in raw, (
            "the caller's own resolved address should be there"
        )

    def test_requires_admin_auth(self, probe_env):
        from starlette.testclient import TestClient

        with TestClient(self._app(authenticated=False)) as client:
            response = client.get(PROBE_PATH)
        assert response.status_code in (401, 403)

    def test_handler_404s_if_the_flag_is_turned_off_under_a_mounted_router(
        self, probe_env
    ):
        """Defence in depth: mount and flag drifting apart still yields 404."""
        from starlette.testclient import TestClient

        probe_env.cache_clear()
        import os

        os.environ["TRUSTED_PROXY_HOPS_PROBE"] = "false"
        try:
            with TestClient(self._app()) as client:
                response = client.get(PROBE_PATH)
            assert response.status_code == 404
        finally:
            os.environ["TRUSTED_PROXY_HOPS_PROBE"] = "true"
            probe_env.cache_clear()
