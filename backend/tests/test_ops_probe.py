"""The staging-only hop probe: gate, absence with the flag off, and no header echo.

``TRUSTED_PROXY_HOPS`` is only correct if it was observed, so this endpoint exists
to be run once on a disposable deployment. The tests that matter are the ones
proving it cannot become a foothold:

* with the flag off (the default) the path is not routed at all;
* with the flag on and no ``STAGING_DEPLOYMENT=true`` the process refuses to start
  instead of serving it;
* the response carries counts, per-position LABELS and the caller's own resolved
  address — never another party's address, and never the raw header.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import get_settings
from app.routes import ops_probe

GOOD_SECRET = "this-is-a-32-char-secret-for-testing-only!!"
#: Direct to the backend, and the path the frontend proxy rewrites it to
#: (proxy.ts strips `/api` on the way through).
PROBE_PATH = "/api/internal/hop-probe"
PROXIED_PATH = "/internal/hop-probe"

#: A realistic arrival: the operator's own address, a frontend egress address,
#: then Cloudflare's edge. Rendered values are never echoed by the handler.
BROWSER = "102.68.3.19"
VERCEL_EGRESS = "18.192.26.40"
CLOUDFLARE_EDGE = "104.22.72.42"
THREE_HOP_XFF = f"{BROWSER}, {VERCEL_EGRESS}, {CLOUDFLARE_EDGE}"


def _fresh_settings(monkeypatch, **env: str):
    """Clear the settings cache with a controlled environment."""
    monkeypatch.setenv("JWT_SECRET", GOOD_SECRET)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return get_settings


def _production_env(monkeypatch, **overrides: str):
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


@pytest.fixture()
def probe_app(monkeypatch):
    """The router on a throwaway app, with the flag forced on in settings."""

    def _build(**settings_overrides):
        get_settings.cache_clear()
        settings = get_settings()
        settings.trusted_proxy_hops_probe = True
        for key, value in settings_overrides.items():
            setattr(settings, key, value)
        application = FastAPI()
        application.include_router(ops_probe.router)
        return TestClient(application)

    yield _build
    get_settings.cache_clear()


class TestProbeGate:
    """config.get_settings() decides whether the route may exist at all."""

    def test_default_is_off(self, monkeypatch):
        monkeypatch.delenv("TRUSTED_PROXY_HOPS_PROBE", raising=False)
        settings = _fresh_settings(monkeypatch)()
        assert settings.trusted_proxy_hops_probe is False
        get_settings.cache_clear()

    def test_production_refuses_to_boot_with_the_probe_on(self, monkeypatch):
        get_settings_fn = _production_env(monkeypatch, TRUSTED_PROXY_HOPS_PROBE="true")
        with pytest.raises(ValueError) as exc:
            get_settings_fn()
        assert "TRUSTED_PROXY_HOPS_PROBE=true without STAGING_DEPLOYMENT=true" in str(
            exc.value
        )
        get_settings.cache_clear()

    def test_staging_deployment_may_turn_it_on(self, monkeypatch):
        get_settings_fn = _production_env(
            monkeypatch, TRUSTED_PROXY_HOPS_PROBE="true", STAGING_DEPLOYMENT="true"
        )
        assert get_settings_fn().trusted_proxy_hops_probe is True
        get_settings.cache_clear()

    def test_development_may_turn_it_on(self, monkeypatch):
        settings = _fresh_settings(
            monkeypatch, APP_ENV="development", TRUSTED_PROXY_HOPS_PROBE="true"
        )()
        assert settings.trusted_proxy_hops_probe is True
        get_settings.cache_clear()


class TestProbeAbsent:
    """With the flag off there is no handler to reach."""

    def test_not_mounted_on_the_real_app(self):
        from app.main import app

        paths = {getattr(r, "path", None) for r in app.routes}
        assert PROBE_PATH not in paths
        assert PROXIED_PATH not in paths

    def test_the_path_404s(self):
        from app.main import app

        with TestClient(app) as client:
            assert client.get(PROBE_PATH).status_code == 404

    def test_handler_refuses_when_the_flag_is_off(self, monkeypatch):
        """Defence in depth if the mount and the flag ever drift."""
        get_settings.cache_clear()
        settings = get_settings()
        settings.trusted_proxy_hops_probe = False
        application = FastAPI()
        application.include_router(ops_probe.router)
        with TestClient(application) as client:
            assert client.get(PROBE_PATH).status_code == 404
        get_settings.cache_clear()


class TestProbeShape:
    """Counts and labels, never an address other than the caller's own."""

    def test_direct_chain_two_entries(self, probe_app):
        client = probe_app(trusted_proxy_hops=2, edge_proxy_auth="")
        resp = client.get(
            PROBE_PATH, headers={"x-forwarded-for": f"{BROWSER}, {CLOUDFLARE_EDGE}"}
        )
        body = resp.json()
        assert resp.status_code == 200
        assert body["entries"] == 2
        assert body["hops_configured"] == 2
        assert body["edge_authenticated"] is False
        assert body["effective_hops"] == 2
        assert body["resolved_from"] == "xff[-2]"
        assert body["resolved_ip"] == BROWSER
        assert body["entries_shape"] == ["public", "cloudflare"]

    def test_via_frontend_without_the_secret_picks_the_egress_hop(self, probe_app):
        """The production bug this tool exists to find: three entries, two hops."""
        client = probe_app(trusted_proxy_hops=2, edge_proxy_auth=GOOD_SECRET)
        resp = client.get(PROBE_PATH, headers={"x-forwarded-for": THREE_HOP_XFF})
        body = resp.json()
        assert body["entries"] == 3
        assert body["edge_proxy_auth_configured"] is True
        assert body["edge_authenticated"] is False
        assert body["effective_hops"] == 2
        # The Vercel egress address, not the browser: exactly the wrong answer.
        assert body["resolved_from"] == "xff[-2]"
        assert body["resolved_ip"] == VERCEL_EGRESS
        assert body["entries_shape"] == ["public", "public", "cloudflare"]

    def test_via_frontend_with_the_secret_picks_the_client(self, probe_app):
        client = probe_app(trusted_proxy_hops=2, edge_proxy_auth=GOOD_SECRET)
        resp = client.get(
            PROBE_PATH,
            headers={"x-forwarded-for": THREE_HOP_XFF, "x-edge-proxy-auth": GOOD_SECRET},
        )
        body = resp.json()
        assert body["edge_authenticated"] is True
        assert body["effective_hops"] == 3
        assert body["resolved_from"] == "xff[-3]"
        assert body["resolved_ip"] == BROWSER

    def test_a_wrong_secret_does_not_claim_the_hop(self, probe_app):
        client = probe_app(trusted_proxy_hops=2, edge_proxy_auth=GOOD_SECRET)
        resp = client.get(
            PROBE_PATH,
            headers={"x-forwarded-for": THREE_HOP_XFF, "x-edge-proxy-auth": GOOD_SECRET + "x"},
        )
        body = resp.json()
        assert body["edge_authenticated"] is False
        assert body["effective_hops"] == 2
        assert body["resolved_from"] == "xff[-2]"

    def test_no_addresses_are_echoed(self, probe_app):
        """Only the CALLER's own resolved address comes back — never the chain."""
        client = probe_app(trusted_proxy_hops=2)
        resp = client.get(PROBE_PATH, headers={"x-forwarded-for": THREE_HOP_XFF})
        text = resp.text
        # The browser's address is one hop further left than the resolver takes,
        # and the edge address is never reported at all.
        assert BROWSER not in text, text
        assert CLOUDFLARE_EDGE not in text, text
        assert THREE_HOP_XFF not in text, text

    def test_short_header_falls_back_to_the_peer(self, probe_app):
        client = probe_app(trusted_proxy_hops=2)
        body = client.get(PROBE_PATH, headers={"x-forwarded-for": BROWSER}).json()
        assert body["entries"] == 1
        assert body["resolved_from"].startswith("socket-peer")

    def test_unparseable_header_falls_back_to_the_peer(self, probe_app):
        client = probe_app(trusted_proxy_hops=2)
        body = client.get(PROBE_PATH, headers={"x-forwarded-for": f"junk, {BROWSER}"}).json()
        assert body["entries_shape"] == ["unparseable", "public"]
        assert body["resolved_from"].startswith("socket-peer")

    def test_zero_hops_never_reads_the_header(self, probe_app):
        client = probe_app(trusted_proxy_hops=0, edge_proxy_auth="")
        body = client.get(PROBE_PATH, headers={"x-forwarded-for": THREE_HOP_XFF}).json()
        assert body["effective_hops"] == 0
        assert body["resolved_from"] == "socket-peer"

    def test_private_hops_are_labelled(self, probe_app):
        client = probe_app(trusted_proxy_hops=2)
        body = client.get(
            PROBE_PATH, headers={"x-forwarded-for": f"{BROWSER}, 10.20.30.40"}
        ).json()
        assert body["entries_shape"] == ["public", "private"]

    def test_both_entry_paths_answer(self, probe_app):
        """Direct keeps /api; the proxied path arrives with it stripped."""
        client = probe_app(trusted_proxy_hops=2, edge_proxy_auth="")
        headers = {"x-forwarded-for": f"{BROWSER}, {CLOUDFLARE_EDGE}"}
        for path in (PROBE_PATH, PROXIED_PATH):
            resp = client.get(path, headers=headers)
            assert resp.status_code == 200, path
            assert resp.json()["resolved_ip"] == BROWSER

    def test_response_is_not_cacheable(self, probe_app):
        client = probe_app(trusted_proxy_hops=2)
        resp = client.get(PROBE_PATH, headers={"x-forwarded-for": f"{BROWSER}, 10.1.1.1"})
        assert resp.headers["cache-control"] == "no-store"
