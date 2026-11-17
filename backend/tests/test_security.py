"""
Unit tests for the security hardening behavior:

1. POST /auth/setup gating (ADMIN_SETUP_ENABLED bootstrap mode)
2. IP+email login lockout (Redis primary, in-memory fallback)
3. Fail-closed JWT configuration (rejects 'changeme' / short secrets)
4. In-memory rate-limit fallbacks (auth login/forgot, files public, analytics, global middleware)
"""
import time
from io import BytesIO
from unittest.mock import AsyncMock
from uuid import UUID

import pytest


def _mock_bcrypt_user(mock_conn, email="user@example.com", password="securePass123"):
    """Set mock_conn.fetchrow to a bcrypt-hashed user that passes password verification."""
    from app.auth import hash_password
    mock_conn.fetchrow.return_value = {
        "id": UUID("11111111-1111-4111-8111-111111111111"),
        "email": email,
        "password_hash": hash_password(password),
        "verified": True,
    }


class TestCacheControlHeader:
    """Every API response must be marked Cache-Control: no-store.

    Sensitive JSON (/auth/me, /files, /billing, /admin/*) must never be served
    stale from a shared intermediary (Vercel edge, CDN, corporate proxy). The
    header is set centrally in CSPMiddleware.dispatch, so this guards every
    route — public health checks included.
    """

    def test_health_response_is_no_store(self, client):
        """Even the unauthenticated health endpoint gets no-store."""
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"

    def test_authed_sensitive_endpoint_is_no_store(self, client, auth_headers, mock_conn):
        """/auth/me (account payload) must never be cacheable."""
        mock_conn.fetchrow.return_value = {
            "id": UUID("11111111-1111-4111-8111-111111111111"),
            "email": "user@example.com",
            "plan": "free",
            "created_at": "2026-01-01T00:00:00Z",
        }
        resp = client.get("/auth/me", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"

    def test_admin_endpoint_is_no_store(self, client, admin_headers, mock_conn):
        """/admin/* payloads must never be cacheable."""
        mock_conn.fetchrow.return_value = {"is_admin": True}
        mock_conn.fetchval.return_value = 0
        mock_conn.fetch.return_value = []
        resp = client.get("/admin/users", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"


class TestAuthSetupGating:
    """POST /auth/setup must only promote admins while ADMIN_SETUP_ENABLED=true."""

    URL = "/auth/setup"

    @staticmethod
    def _enable_setup(monkeypatch, enabled: bool, token: str = ""):
        """Patch the route's get_settings to return a fake settings with admin_setup_enabled
        (and optionally a configured ADMIN_SETUP_TOKEN)."""
        import app.routes.auth

        class _FakeSettings:
            admin_setup_enabled = enabled
            admin_setup_token = token

        monkeypatch.setattr(app.routes.auth, "get_settings", lambda: _FakeSettings())

    def test_setup_disabled_returns_403(self, client, auth_headers, monkeypatch):
        """With ADMIN_SETUP_ENABLED unset/false, /auth/setup is locked down."""
        self._enable_setup(monkeypatch, enabled=False)
        resp = client.post(self.URL, headers=auth_headers)
        assert resp.status_code == 403
        assert "Admin setup is disabled" in resp.json()["detail"]

    def test_setup_requires_auth(self, client, monkeypatch):
        """Even with setup enabled, an unauthenticated request gets 401."""
        self._enable_setup(monkeypatch, enabled=True)
        resp = client.post(self.URL)
        assert resp.status_code == 401

    def test_setup_promotes_user_by_email_when_no_admin_exists(self, client, auth_headers, mock_conn, monkeypatch):
        """Bootstrap mode: no admin yet → requesting email gets promoted."""
        self._enable_setup(monkeypatch, enabled=True)
        mock_conn.fetchval.return_value = False  # no admin exists
        mock_conn.fetchrow.return_value = {
            "id": UUID("11111111-1111-4111-8111-111111111111"),
            "email": "newadmin@example.com",
            "is_admin": False,
        }
        resp = client.post(self.URL, headers=auth_headers, params={"email": "newadmin@example.com"})
        assert resp.status_code == 200
        assert "promoted to admin" in resp.json()["detail"]
        statements = [c.args[0] for c in mock_conn.execute.call_args_list]
        assert any("SET is_admin = TRUE" in q for q in statements), statements
        # R-06: the promotion rotates every earlier session token, so the caller's
        # own pre-promotion token cannot carry the new authority.
        assert any("security_stamp = NOW()" in q for q in statements), statements

    def test_setup_no_email_promotes_first_user(self, client, auth_headers, mock_conn, monkeypatch):
        """Bootstrap mode without email → promotes the first registered user."""
        self._enable_setup(monkeypatch, enabled=True)
        mock_conn.fetchval.side_effect = [
            False,  # no admin exists
            UUID("11111111-1111-4111-8111-111111111111"),  # first user id
        ]
        resp = client.post(self.URL, headers=auth_headers)
        assert resp.status_code == 200
        assert "First user promoted to admin" in resp.json()["detail"]

    def test_setup_admin_exists_non_admin_blocked(self, client, auth_headers, mock_conn, monkeypatch):
        """Once an admin exists, a non-admin requester cannot promote anyone."""
        self._enable_setup(monkeypatch, enabled=True)
        mock_conn.fetchval.return_value = True  # admin exists
        mock_conn.fetchrow.return_value = {"is_admin": False}  # requester is not admin
        resp = client.post(self.URL, headers=auth_headers, params={"email": "someone@example.com"})
        assert resp.status_code == 403
        assert "An admin account already exists" in resp.json()["detail"]
        mock_conn.execute.assert_not_called()  # no promotion may happen

    def test_setup_admin_can_promote_another_user(self, client, admin_headers, mock_conn, monkeypatch):
        """An existing admin can promote additional users."""
        self._enable_setup(monkeypatch, enabled=True)
        mock_conn.fetchval.return_value = True  # admin exists
        mock_conn.fetchrow.side_effect = [
            {"is_admin": True},  # requester IS admin
            {"id": UUID("33333333-3333-4333-8333-333333333333"), "email": "target@example.com", "is_admin": False},
        ]
        resp = client.post(self.URL, headers=admin_headers, params={"email": "target@example.com"})
        assert resp.status_code == 200
        assert "promoted to admin" in resp.json()["detail"]

    def test_setup_email_not_found(self, client, auth_headers, mock_conn, monkeypatch):
        """Requesting promotion for an unknown email is a no-op (no error) —
        generic message prevents user enumeration."""
        self._enable_setup(monkeypatch, enabled=True)
        mock_conn.fetchval.return_value = False
        mock_conn.fetchrow.return_value = None
        resp = client.post(self.URL, headers=auth_headers, params={"email": "ghost@example.com"})
        assert resp.status_code == 200
        assert "User not found or already an admin" in resp.json()["detail"]

    def test_setup_email_already_admin(self, client, auth_headers, mock_conn, monkeypatch):
        """Promoting an existing admin returns the same generic message as not-found
        (prevents user enumeration via setup endpoint)."""
        self._enable_setup(monkeypatch, enabled=True)
        mock_conn.fetchval.return_value = False
        mock_conn.fetchrow.return_value = {
            "id": UUID("11111111-1111-4111-8111-111111111111"),
            "email": "admin@example.com",
            "is_admin": True,
        }
        resp = client.post(self.URL, headers=auth_headers, params={"email": "admin@example.com"})
        assert resp.status_code == 200
        assert "User not found or already an admin" in resp.json()["detail"]

    def test_setup_requires_token_when_configured(self, client, auth_headers, mock_conn, monkeypatch):
        """With ADMIN_SETUP_TOKEN configured, a missing header blocks the promotion —
        an accidentally-left-on flag can't be used to self-promote."""
        self._enable_setup(monkeypatch, enabled=True, token="s3cret-bootstrap")
        mock_conn.fetchval.return_value = False  # no admin exists
        resp = client.post(self.URL, headers=auth_headers, params={"email": "newadmin@example.com"})
        assert resp.status_code == 403
        assert "ADMIN_SETUP_TOKEN" in resp.json()["detail"]
        mock_conn.execute.assert_not_called()  # no promotion may happen

    def test_setup_wrong_token_rejected(self, client, auth_headers, mock_conn, monkeypatch):
        """A wrong token is rejected the same way as a missing one."""
        self._enable_setup(monkeypatch, enabled=True, token="s3cret-bootstrap")
        mock_conn.fetchval.return_value = False
        resp = client.post(
            self.URL,
            headers={**auth_headers, "X-Admin-Setup-Token": "wrong-token"},
            params={"email": "newadmin@example.com"},
        )
        assert resp.status_code == 403
        assert "ADMIN_SETUP_TOKEN" in resp.json()["detail"]
        mock_conn.execute.assert_not_called()

    def test_setup_correct_token_promotes(self, client, auth_headers, mock_conn, monkeypatch):
        """The configured token unlocks the bootstrap promotion via the header."""
        self._enable_setup(monkeypatch, enabled=True, token="s3cret-bootstrap")
        mock_conn.fetchval.return_value = False  # no admin exists
        mock_conn.fetchrow.return_value = {
            "id": UUID("11111111-1111-4111-8111-111111111111"),
            "email": "newadmin@example.com",
            "is_admin": False,
        }
        resp = client.post(
            self.URL,
            headers={**auth_headers, "X-Admin-Setup-Token": "s3cret-bootstrap"},
            params={"email": "newadmin@example.com"},
        )
        assert resp.status_code == 200
        assert "promoted to admin" in resp.json()["detail"]
        statements = [c.args[0] for c in mock_conn.execute.call_args_list]
        assert any("SET is_admin = TRUE" in q for q in statements), statements
        assert any("security_stamp = NOW()" in q for q in statements), statements

    def test_an_api_key_cannot_promote_anyone(self, client, mock_conn, monkeypatch):
        """R-06: /auth/setup takes a session JWT only.

        An admin's long-lived `tcdn_` key used to satisfy this route's dependency
        (A-04 fixed that for /admin/*), so a leaked key could make a new admin.
        """
        self._enable_setup(monkeypatch, enabled=True)
        mock_conn.fetchval.return_value = False
        resp = client.post(
            self.URL,
            headers={"Authorization": "Bearer tcdn_not_a_session_token"},
            params={"email": "attacker@example.com"},
        )
        assert resp.status_code == 403, resp.text
        assert "session token" in resp.json()["detail"]
        statements = [c.args[0] for c in mock_conn.execute.call_args_list]
        assert not any("SET is_admin = TRUE" in q for q in statements), statements


class TestLoginLockout:
    """Login rate limiting is keyed by IP + email (attacker can't lock out a victim)."""

    LOGIN_URL = "/auth/login"

    def test_lockout_key_scoped_by_email(self, client, mock_conn, mock_redis):
        """Flooding attacker@example.com from an IP must NOT block user@example.com on the same IP."""
        def fake_get(key):
            if key == "login_attempts:testclient:attacker@example.com":
                return "5"  # attacker already at the limit
            return None

        mock_redis.get.side_effect = fake_get

        # Attacker is blocked
        resp = client.post(self.LOGIN_URL, json={"email": "attacker@example.com", "password": "x"})
        assert resp.status_code == 429

        # Victim on the SAME IP still logs in fine (different email = different key)
        _mock_bcrypt_user(mock_conn, email="user@example.com")
        resp = client.post(self.LOGIN_URL, json={"email": "user@example.com", "password": "securePass123"})
        assert resp.status_code == 200

    def test_lockout_after_five_failed_attempts(self, client, mock_conn, mock_redis):
        """5 failed attempts for the same IP+email → 6th attempt is 429."""
        rate_key = "login_attempts:testclient:user@example.com"

        # 4 failures already recorded → this attempt is the 5th → 401 (counter goes to 5)
        mock_redis.get.side_effect = lambda key: "4" if key == rate_key else None
        resp = client.post(self.LOGIN_URL, json={"email": "user@example.com", "password": "wrongPass1"})
        assert resp.status_code == 401

        # Counter now at 5 → blocked
        mock_redis.get.side_effect = lambda key: "5" if key == rate_key else None
        resp = client.post(self.LOGIN_URL, json={"email": "user@example.com", "password": "wrongPass1"})
        assert resp.status_code == 429
        assert "Too many login attempts" in resp.json()["detail"]

    def test_rate_key_includes_ip_and_email(self, client, mock_conn, mock_redis):
        """The rate-limit key must be `login_attempts:{ip}:{email}`."""
        resp = client.post(self.LOGIN_URL, json={"email": "user@example.com", "password": "wrongPass1"})
        assert resp.status_code == 401  # mock_conn has no user → invalid creds

        mock_redis.get.assert_any_call("login_attempts:testclient:user@example.com")
        mock_redis.incr.assert_any_call("login_attempts:testclient:user@example.com")

    def test_successful_login_resets_counter(self, client, mock_conn, mock_redis):
        """A successful login clears the failed-attempt counter."""
        _mock_bcrypt_user(mock_conn)
        rate_key = "login_attempts:testclient:user@example.com"
        mock_redis.get.side_effect = lambda key: "4" if key == rate_key else None

        resp = client.post(self.LOGIN_URL, json={"email": "user@example.com", "password": "securePass123"})
        assert resp.status_code == 200
        mock_redis.delete.assert_any_call(rate_key)

    def test_lockout_keyed_on_xff_client_ip(self, client, mock_conn, mock_redis, monkeypatch):
        """Behind Render's two proxies, the X-Forwarded-For client drives the
        lockout key, not the shared proxy hop (request.client.host)."""
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 2)
        rate_key = "login_attempts:203.0.113.9:user@example.com"
        mock_redis.get.side_effect = lambda key: "5" if key == rate_key else None

        resp = client.post(
            self.LOGIN_URL,
            json={"email": "user@example.com", "password": "wrongPass1"},
            headers={"X-Forwarded-For": "203.0.113.9, 198.51.100.1"},
        )
        assert resp.status_code == 429
        assert "Too many login attempts" in resp.json()["detail"]

    def test_lockout_ignores_forged_xff(self, client, mock_conn, mock_redis):
        """A malformed X-Forwarded-For (e.g. attacker junk) falls back to the peer IP."""
        rate_key = "login_attempts:testclient:user@example.com"
        mock_redis.get.side_effect = lambda key: "5" if key == rate_key else None

        resp = client.post(
            self.LOGIN_URL,
            json={"email": "user@example.com", "password": "wrongPass1"},
            headers={"X-Forwarded-For": "not-an-ip<script>"},
        )
        assert resp.status_code == 429  # keyed on the peer (testclient), not the junk

    def test_forged_xff_ignored_when_no_hops_configured(
        self, client, mock_conn, mock_redis, monkeypatch
    ):
        """With TRUSTED_PROXY_HOPS=0 nothing is trusted to have written XFF, so
        the peer IP keys the lockout — a forged header can't rotate it."""
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 0)
        rate_key = "login_attempts:testclient:user@example.com"  # peer, NOT the forged IP
        mock_redis.get.side_effect = lambda key: "5" if key == rate_key else None

        resp = client.post(
            self.LOGIN_URL,
            json={"email": "user@example.com", "password": "wrongPass1"},
            headers={"X-Forwarded-For": "1.2.3.4"},  # forged — nothing trusts XFF
        )
        assert resp.status_code == 429
        assert "Too many login attempts" in resp.json()["detail"]


class TestGetClientIp:
    """get_client_ip() resolves the client by HOP COUNT from the right of
    X-Forwarded-For (verified Render chain: client → Cloudflare → Render LB →
    app, so 2 hops). A client-supplied leftmost entry is never believed, and a
    header that is shorter than the configured chain falls back to the socket
    peer rather than guessing."""

    @staticmethod
    def _make_request(xff: str | None = None, peer: str = "198.51.100.10", auth: str | None = None):
        from starlette.requests import Request

        headers = []
        if xff is not None:
            headers.append((b"x-forwarded-for", xff.encode()))
        if auth is not None:
            headers.append((b"x-edge-proxy-auth", auth.encode()))
        scope = {"type": "http", "headers": headers, "client": (peer, 12345)}
        return Request(scope)

    @staticmethod
    def _patch(monkeypatch, hops: int = 2, edge_secret: str = "", auth_hops: int = 1):
        """Point app.security's get_settings() at a per-test namespace
        (config.get_settings is lru_cached — env patches can't reach it)."""
        from types import SimpleNamespace

        from app import security

        ns = SimpleNamespace(
            trusted_proxy_hops=hops,
            edge_proxy_auth=edge_secret,
            edge_proxy_auth_hops=auth_hops,
        )
        monkeypatch.setattr(security, "get_settings", lambda: ns)
        return security

    def test_zero_hops_ignores_xff_entirely(self, monkeypatch):
        """TRUSTED_PROXY_HOPS=0 trusts nothing — the peer wins, XFF is unused."""
        sec = self._patch(monkeypatch, hops=0)
        req = self._make_request(xff="1.2.3.4, 5.6.7.8")
        assert sec.get_client_ip(req) == "198.51.100.10"

    def test_two_hops_takes_second_entry_from_right(self, monkeypatch):
        """The verified Render shape: `<client>, <cloudflare edge>` → client."""
        sec = self._patch(monkeypatch, hops=2)
        req = self._make_request(xff="99.61.165.29, 104.22.17.40")
        assert sec.get_client_ip(req) == "99.61.165.29"

    def test_forged_leading_entries_do_not_change_the_result(self, monkeypatch):
        """A client can prepend anything; only the Nth-from-right entry counts."""
        sec = self._patch(monkeypatch, hops=2)
        req = self._make_request(
            xff="8.8.8.8, 1.1.1.1, 203.0.113.9, 104.22.17.40"
        )
        assert sec.get_client_ip(req) == "203.0.113.9"

    def test_header_shorter_than_chain_falls_back_to_peer(self, monkeypatch):
        """Fewer entries than the configured hops → peer, never an earlier entry."""
        sec = self._patch(monkeypatch, hops=2)
        req = self._make_request(xff="203.0.113.9", peer="10.0.0.7")
        assert sec.get_client_ip(req) == "10.0.0.7"

    def test_missing_xff_falls_back_to_peer(self, monkeypatch):
        sec = self._patch(monkeypatch, hops=2)
        req = self._make_request(xff=None, peer="10.0.0.7")
        assert sec.get_client_ip(req) == "10.0.0.7"

    def test_unparseable_selected_entry_falls_back_to_peer(self, monkeypatch):
        """Junk at the counted position can't poison a rate-limit key."""
        sec = self._patch(monkeypatch, hops=2)
        req = self._make_request(xff="not-an-ip<script>, 203.0.113.9", peer="10.0.0.7")
        assert sec.get_client_ip(req) == "10.0.0.7"

    def test_strips_ipv4_port(self, monkeypatch):
        sec = self._patch(monkeypatch, hops=2)
        req = self._make_request(xff="203.0.113.9:5678, 104.22.17.40")
        assert sec.get_client_ip(req) == "203.0.113.9"

    def test_ipv6_address_preserved(self, monkeypatch):
        sec = self._patch(monkeypatch, hops=2)
        req = self._make_request(xff="2001:db8::1, 2606:4700::6810:1129")
        assert sec.get_client_ip(req) == "2001:db8::1"

    def test_no_client_falls_back_to_unknown(self, monkeypatch):
        sec = self._patch(monkeypatch, hops=0)
        req = self._make_request(xff=None, peer=None)
        assert sec.get_client_ip(req) == "unknown"


class TestEdgeProxyHops:
    """Requests proxied by our own Vercel frontend carry one more hop
    (browser → Vercel → Cloudflare → Render). That hop is granted ONLY to
    requests carrying a valid EDGE_PROXY_AUTH secret, so a client cannot ask
    for it and shift the count onto an entry it controls."""

    @staticmethod
    def _make_request(xff=None, peer="198.51.100.10", auth=None):
        from starlette.requests import Request

        headers = []
        if xff is not None:
            headers.append((b"x-forwarded-for", xff.encode()))
        if auth is not None:
            headers.append((b"x-edge-proxy-auth", auth.encode()))
        scope = {"type": "http", "headers": headers, "client": (peer, 12345)}
        return Request(scope)

    @staticmethod
    def _patch(monkeypatch, auth_secret: str, hops: int = 2, auth_hops: int = 1):
        from types import SimpleNamespace

        from app import security

        ns = SimpleNamespace(
            trusted_proxy_hops=hops,
            edge_proxy_auth=auth_secret,
            edge_proxy_auth_hops=auth_hops,
        )
        monkeypatch.setattr(security, "get_settings", lambda: ns)
        return security

    def test_secret_adds_the_extra_hop(self, monkeypatch):
        sec = self._patch(monkeypatch, "s3cret")
        req = self._make_request(
            xff="203.0.113.9, 198.51.100.77, 104.22.17.40",
            peer="203.0.113.200",
            auth="s3cret",
        )
        assert sec.get_client_ip(req) == "203.0.113.9"

    def test_wrong_secret_does_not_shift_the_count(self, monkeypatch):
        sec = self._patch(monkeypatch, "s3cret")
        req = self._make_request(
            xff="203.0.113.9, 198.51.100.77, 104.22.17.40",
            peer="203.0.113.200",
            auth="nope",
        )
        # Unauthenticated → normal Render chain → entries[-2].
        assert sec.get_client_ip(req) == "198.51.100.77"

    def test_missing_header_does_not_shift_the_count(self, monkeypatch):
        sec = self._patch(monkeypatch, "s3cret")
        req = self._make_request(xff="203.0.113.9, 104.22.17.40", peer="203.0.113.200")
        assert sec.get_client_ip(req) == "203.0.113.9"

    def test_secret_unset_never_adds_a_hop(self, monkeypatch):
        """EDGE_PROXY_AUTH unset → the header can never match (empty secret)."""
        sec = self._patch(monkeypatch, "")
        req = self._make_request(
            xff="203.0.113.9, 198.51.100.77, 104.22.17.40",
            peer="203.0.113.200",
            auth="",
        )
        assert sec.get_client_ip(req) == "198.51.100.77"

    def test_short_chain_with_secret_falls_back_to_peer(self, monkeypatch):
        sec = self._patch(monkeypatch, "s3cret")
        req = self._make_request(xff="203.0.113.9, 104.22.17.40", peer="10.0.0.7", auth="s3cret")
        assert sec.get_client_ip(req) == "10.0.0.7"

    def test_zero_hops_stays_zero_even_with_secret(self, monkeypatch):
        """If the base chain is untrusted (0), the +1 hop must not resurrect
        header parsing out of thin air."""
        sec = self._patch(monkeypatch, "s3cret", hops=0)
        req = self._make_request(xff="203.0.113.9, 104.22.17.40", peer="10.0.0.7", auth="s3cret")
        assert sec.get_client_ip(req) == "10.0.0.7"


class TestFailClosedConfig:
    """get_settings() must fail closed on insecure JWT secrets."""

    GOOD_SECRET = "this-is-a-32-char-secret-for-testing-only!!"

    @staticmethod
    def _fresh_settings(monkeypatch, jwt_secret: str):
        monkeypatch.setenv("JWT_SECRET", jwt_secret)
        monkeypatch.delenv("JWT_VERIFY_SECRET", raising=False)
        monkeypatch.delenv("JWT_RESET_SECRET", raising=False)
        from app.config import get_settings
        get_settings.cache_clear()
        return get_settings

    def test_default_changeme_secret_rejected(self, monkeypatch):
        get_settings = self._fresh_settings(monkeypatch, jwt_secret="changeme")
        with pytest.raises(ValueError, match="JWT_SECRET"):
            get_settings()
        get_settings.cache_clear()

    def test_short_secret_rejected(self, monkeypatch):
        get_settings = self._fresh_settings(monkeypatch, jwt_secret="tooshort")
        with pytest.raises(ValueError, match="at least 32"):
            get_settings()
        get_settings.cache_clear()

    def test_valid_secret_accepted(self, monkeypatch):
        get_settings = self._fresh_settings(monkeypatch, jwt_secret=self.GOOD_SECRET)
        settings = get_settings()
        assert settings.jwt_secret == self.GOOD_SECRET
        get_settings.cache_clear()

    def test_verify_and_reset_secrets_auto_derived(self, monkeypatch):
        """When not set, verify/reset secrets are derived from the main JWT secret
        (unique, deterministic) — by HKDF with a purpose label, not a suffix hash
        of the secret (V-11)."""
        from app.keyderivation import derive_purpose_key

        secret = "x" * 40
        get_settings = self._fresh_settings(monkeypatch, jwt_secret=secret)
        settings = get_settings()

        expected_verify = derive_purpose_key(secret, "email-verification").hex()
        expected_reset = derive_purpose_key(secret, "password-reset").hex()
        assert settings.jwt_verify_secret == expected_verify
        assert settings.jwt_reset_secret == expected_reset
        assert settings.jwt_verify_secret != secret
        assert settings.jwt_reset_secret != secret
        assert settings.jwt_verify_secret != settings.jwt_reset_secret
        get_settings.cache_clear()

    def test_explicit_verify_reset_secrets_respected(self, monkeypatch):
        """Explicitly configured verify/reset secrets are used as-is (not overwritten)."""
        monkeypatch.setenv("JWT_SECRET", self.GOOD_SECRET)
        monkeypatch.setenv("JWT_VERIFY_SECRET", "custom-verify-secret")
        monkeypatch.setenv("JWT_RESET_SECRET", "custom-reset-secret")
        from app.config import get_settings
        get_settings.cache_clear()
        settings = get_settings()
        assert settings.jwt_verify_secret == "custom-verify-secret"
        assert settings.jwt_reset_secret == "custom-reset-secret"
        get_settings.cache_clear()

    def test_prod_admin_setup_without_token_refuses_to_boot(self, monkeypatch):
        """ADMIN_SETUP_ENABLED=true with no token must REFUSE STARTUP, not log.

        An error line scrolls past in a deploy log while the process keeps
        serving an open admin-promotion door.
        """
        import pytest

        get_settings = self._fresh_settings(monkeypatch, jwt_secret=self.GOOD_SECRET)
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("APP_URL", "https://www.torrentcdn.store")
        monkeypatch.delenv("EMAIL_VERIFICATION_REQUIRED", raising=False)
        # Production boot also requires an explicit host allow-list, a real
        # hook secret and a non-zero hop count now; set them so these tests
        # exercise the admin gate only.
        monkeypatch.setenv("TRUSTED_HOSTS", "www.torrentcdn.store,.onrender.com")
        monkeypatch.setenv("MEDIAMTX_HOOK_SECRET", "test-hook-secret-0123456789")
        monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
        monkeypatch.setenv("ADMIN_SETUP_ENABLED", "true")
        monkeypatch.delenv("ADMIN_SETUP_TOKEN", raising=False)
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "ADMIN_SETUP_ENABLED=true without ADMIN_SETUP_TOKEN" in str(exc.value)
        get_settings.cache_clear()

    def test_prod_admin_setup_with_token_no_error(self, monkeypatch, caplog):
        """With the token configured, the fail-loud startup ERROR is gone."""
        import logging

        get_settings = self._fresh_settings(monkeypatch, jwt_secret=self.GOOD_SECRET)
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("APP_URL", "https://www.torrentcdn.store")
        monkeypatch.delenv("EMAIL_VERIFICATION_REQUIRED", raising=False)
        # Production boot also requires an explicit host allow-list, a real
        # hook secret and a non-zero hop count now; set them so these tests
        # exercise the admin gate only.
        monkeypatch.setenv("TRUSTED_HOSTS", "www.torrentcdn.store,.onrender.com")
        monkeypatch.setenv("MEDIAMTX_HOOK_SECRET", "test-hook-secret-0123456789")
        monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
        monkeypatch.setenv("ADMIN_SETUP_ENABLED", "true")
        monkeypatch.setenv("ADMIN_SETUP_TOKEN", "super-secret-bootstrap")
        with caplog.at_level(logging.ERROR, logger="app.config"):
            get_settings()
        assert not any("ADMIN_SETUP_ENABLED=true without ADMIN_SETUP_TOKEN" in r.message for r in caplog.records)
        get_settings.cache_clear()


class TestProductionAppUrlGuard:
    """In production, get_settings() must never let APP_URL point at a dead domain
    (torrentcdn.com) or a plain http:// URL — those silently break email
    verification/reset links, billing redirects, and embed URLs."""

    GOOD_SECRET = "this-is-a-32-char-secret-for-testing-only!!"

    @staticmethod
    def _fresh_prod_settings(monkeypatch, app_url: str):
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("JWT_SECRET", TestProductionAppUrlGuard.GOOD_SECRET)
        monkeypatch.setenv("APP_URL", app_url)
        monkeypatch.delenv("JWT_VERIFY_SECRET", raising=False)
        monkeypatch.delenv("JWT_RESET_SECRET", raising=False)
        monkeypatch.delenv("EMAIL_VERIFICATION_REQUIRED", raising=False)
        monkeypatch.setenv("TRUSTED_HOSTS", "www.torrentcdn.store,.onrender.com")
        monkeypatch.setenv("MEDIAMTX_HOOK_SECRET", "test-hook-secret-0123456789")
        monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
        from app.config import get_settings
        get_settings.cache_clear()
        return get_settings

    def test_dead_apex_domain_overridden(self, monkeypatch):
        """https://torrentcdn.com (dead DNS) → corrected to the canonical frontend."""
        get_settings = self._fresh_prod_settings(monkeypatch, "https://torrentcdn.com")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_dead_www_domain_overridden(self, monkeypatch):
        """https://www.torrentcdn.com (dead DNS) → corrected to the canonical frontend."""
        get_settings = self._fresh_prod_settings(monkeypatch, "https://www.torrentcdn.com")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_http_scheme_upgraded_to_https(self, monkeypatch):
        """http:// APP_URL → upgraded to https:// (HSTS would block http links)."""
        get_settings = self._fresh_prod_settings(monkeypatch, "http://www.torrentcdn.store")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_http_dead_domain_combined_ordering(self, monkeypatch):
        """http:// + dead domain: the dead-domain override must win over the http upgrade."""
        get_settings = self._fresh_prod_settings(monkeypatch, "http://torrentcdn.com")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_trailing_slash_dead_domain(self, monkeypatch):
        """A trailing slash must not defeat the dead-domain override (hostname parsed clean)."""
        get_settings = self._fresh_prod_settings(monkeypatch, "https://torrentcdn.com/")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_port_variant_dead_domain(self, monkeypatch):
        """A port must not defeat the dead-domain override (hostname excludes the port)."""
        get_settings = self._fresh_prod_settings(monkeypatch, "https://torrentcdn.com:443")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_combined_www_port_slash_dead_domain(self, monkeypatch):
        """www + port + trailing slash on the dead domain → still canonicalized."""
        get_settings = self._fresh_prod_settings(monkeypatch, "https://www.torrentcdn.com:8443/")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_uppercase_host_dead_domain(self, monkeypatch):
        """Uppercase hostname is lowercased by urlparse, so the dead-domain override still fires."""
        get_settings = self._fresh_prod_settings(monkeypatch, "HTTPS://TORRENTCDN.COM")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_trailing_slash_canonical_domain(self, monkeypatch):
        """A correct domain with a trailing slash is left alone — the canonical form wins."""
        get_settings = self._fresh_prod_settings(monkeypatch, "https://www.torrentcdn.store/")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store/"
        get_settings.cache_clear()

    def test_localhost_refuses_to_boot(self, monkeypatch):
        """localhost APP_URL in production refuses startup, and is not guessed."""
        import pytest

        get_settings = self._fresh_prod_settings(monkeypatch, "http://localhost:3000")
        with pytest.raises(ValueError) as exc:
            get_settings()
        message = str(exc.value)
        assert "APP_URL points at localhost" in message
        # Never invents a domain: the operator has to say which one is real.
        assert "torrentcdn.store" not in message
        get_settings.cache_clear()

    def test_canonical_domain_untouched(self, monkeypatch):
        """A correct https://www.torrentcdn.store APP_URL passes through unchanged."""
        get_settings = self._fresh_prod_settings(monkeypatch, "https://www.torrentcdn.store")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_uppercase_http_scheme_upgraded(self, monkeypatch):
        """HTTP:// (uppercase) is still treated as insecure and upgraded to https://."""
        get_settings = self._fresh_prod_settings(monkeypatch, "HTTP://www.torrentcdn.store")
        settings = get_settings()
        assert settings.app_url == "https://www.torrentcdn.store"
        get_settings.cache_clear()

    def test_scheme_less_app_url_refuses_to_boot(self, monkeypatch):
        """APP_URL without a scheme/hostname refuses startup (don't guess)."""
        import pytest

        get_settings = self._fresh_prod_settings(monkeypatch, "torrentcdn.store")
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "no usable scheme/hostname" in str(exc.value)
        get_settings.cache_clear()

    def test_scheme_without_host_refuses_to_boot(self, monkeypatch):
        """A bare scheme like 'http://' refuses startup instead of being rewritten."""
        import pytest

        get_settings = self._fresh_prod_settings(monkeypatch, "http://")
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "no usable scheme/hostname" in str(exc.value)
        get_settings.cache_clear()

    def test_verification_required_defaults_on_in_production(self, monkeypatch):
        """Production with EMAIL_VERIFICATION_REQUIRED unset → verification gate on."""
        get_settings = self._fresh_prod_settings(monkeypatch, "https://www.torrentcdn.store")
        settings = get_settings()
        assert settings.email_verification_required is True
        get_settings.cache_clear()


class TestRenderProxyConfigGuard:
    """TRUSTED_PROXY_HOPS drives client-IP resolution, so production must say
    how many proxies it has. A missing count is a loud warning (every user ends
    up in Render's single proxy bucket); nothing about it re-opens the forgery
    hole the old TRUSTED_PROXIES scheme had."""

    GOOD_SECRET = "this-is-a-32-char-secret-for-testing-only!!"

    @staticmethod
    def _fresh_prod_settings(monkeypatch, **env: str):
        from app.config import get_settings

        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("JWT_SECRET", TestRenderProxyConfigGuard.GOOD_SECRET)
        monkeypatch.setenv("APP_URL", "https://www.torrentcdn.store")
        monkeypatch.setenv("TRUSTED_HOSTS", "www.torrentcdn.store,.onrender.com")
        monkeypatch.setenv("MEDIAMTX_HOOK_SECRET", "test-hook-secret-0123456789")
        monkeypatch.delenv("JWT_VERIFY_SECRET", raising=False)
        monkeypatch.delenv("JWT_RESET_SECRET", raising=False)
        monkeypatch.delenv("EMAIL_VERIFICATION_REQUIRED", raising=False)
        # A non-zero hop count is part of a valid production boot now (0 is a
        # refused boot unless explicitly acknowledged), so the default here is
        # the verified Render chain and the tests below override it to 0.
        monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
        monkeypatch.delenv("TRUSTED_PROXY_HOPS_ZERO_OK", raising=False)
        for name in ("EDGE_PROXY_AUTH", "IS_PULL_REQUEST"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()
        return get_settings

    @pytest.mark.parametrize("app_env", ["production", "staging"])
    def test_zero_hops_refuses_to_boot(self, monkeypatch, app_env):
        """0 does not degrade per-IP limiting, it removes it: every user lands
        in one bucket and the R-02 ceiling becomes a single global budget. A
        warning scrolls past in a deploy log while the process keeps serving,
        so a real deployment must refuse."""
        get_settings = self._fresh_prod_settings(
            monkeypatch, APP_ENV=app_env, TRUSTED_PROXY_HOPS="0"
        )
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "TRUSTED_PROXY_HOPS is 0" in str(exc.value)
        assert "TRUSTED_PROXY_HOPS_ZERO_OK" in str(exc.value)
        get_settings.cache_clear()

    def test_unset_hops_also_refuses_to_boot(self, monkeypatch):
        """The default IS 0, so forgetting the variable is the same failure."""
        get_settings = self._fresh_prod_settings(monkeypatch)
        monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "TRUSTED_PROXY_HOPS is 0" in str(exc.value)
        get_settings.cache_clear()

    def test_zero_hops_with_override_boots_and_stays_loud(self, monkeypatch, caplog):
        """The escape hatch exists for deployments that really have no proxy
        (CI containers, the ZAP stack). It must boot — and keep saying what it
        costs."""
        import logging

        get_settings = self._fresh_prod_settings(
            monkeypatch, TRUSTED_PROXY_HOPS="0", TRUSTED_PROXY_HOPS_ZERO_OK="true"
        )
        with caplog.at_level(logging.WARNING, logger="app.config"):
            settings = get_settings()
        assert settings.trusted_proxy_hops == 0
        assert settings.trusted_proxy_hops_zero_ok is True
        assert any("TRUSTED_PROXY_HOPS_ZERO_OK" in r.message for r in caplog.records)
        get_settings.cache_clear()

    def test_development_does_not_need_the_gate(self, monkeypatch):
        """Development never runs the production gates (unset hops included)."""
        get_settings = self._fresh_prod_settings(
            monkeypatch, APP_ENV="development", TRUSTED_PROXY_HOPS="0"
        )
        assert get_settings().trusted_proxy_hops == 0
        get_settings.cache_clear()

    def test_hops_configured_no_warning(self, monkeypatch, caplog):
        import logging

        get_settings = self._fresh_prod_settings(monkeypatch, TRUSTED_PROXY_HOPS="2")
        with caplog.at_level(logging.WARNING, logger="app.config"):
            get_settings()
        assert not any("TRUSTED_PROXY_HOPS" in r.message for r in caplog.records)
        get_settings.cache_clear()

    def test_unexpected_hop_count_warns(self, monkeypatch, caplog):
        """A count other than the verified 2 is not silently accepted."""
        import logging

        get_settings = self._fresh_prod_settings(monkeypatch, TRUSTED_PROXY_HOPS="5")
        with caplog.at_level(logging.WARNING, logger="app.config"):
            get_settings()
        assert any("TRUSTED_PROXY_HOPS=5" in r.message for r in caplog.records)
        get_settings.cache_clear()

    def test_default_hook_secret_refuses_to_boot(self, monkeypatch):
        """The MediaMTX hooks are public on Render — a placeholder secret is
        the same as no secret, so production refuses to start."""
        import pytest

        get_settings = self._fresh_prod_settings(
            monkeypatch, MEDIAMTX_HOOK_SECRET="local-dev-hook-secret-0123456789abcdef"
        )
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "MEDIAMTX_HOOK_SECRET" in str(exc.value)
        get_settings.cache_clear()

    def test_empty_trusted_hosts_refuses_to_boot(self, monkeypatch):
        """TrustedHostMiddleware would accept any Host header when the list is
        empty; production must not fall back to that."""
        import pytest

        get_settings = self._fresh_prod_settings(monkeypatch, TRUSTED_HOSTS="")
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "TRUSTED_HOSTS is empty" in str(exc.value)
        get_settings.cache_clear()


class TestAppEnvFailClosed:
    """Strictness is gated on an explicit APP_ENV, never on "looks like Render".
    Unset or unknown values are production, because the difference between the
    environments is which SAFETY GATES run."""

    GOOD_SECRET = "this-is-a-32-char-secret-for-testing-only!!"

    @staticmethod
    def _fresh(monkeypatch, **env: str):
        from app.config import get_settings

        monkeypatch.delenv("APP_ENV", raising=False)
        monkeypatch.setenv("JWT_SECRET", TestAppEnvFailClosed.GOOD_SECRET)
        monkeypatch.setenv("APP_URL", "https://www.torrentcdn.store")
        monkeypatch.setenv("TRUSTED_HOSTS", "www.torrentcdn.store,.onrender.com")
        monkeypatch.setenv("MEDIAMTX_HOOK_SECRET", "test-hook-secret-0123456789")
        # Production/staging refuse TRUSTED_PROXY_HOPS=0; these tests are about
        # the APP_ENV resolution, so boot with the verified chain.
        monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
        monkeypatch.delenv("TRUSTED_PROXY_HOPS_ZERO_OK", raising=False)
        monkeypatch.delenv("JWT_VERIFY_SECRET", raising=False)
        monkeypatch.delenv("JWT_RESET_SECRET", raising=False)
        monkeypatch.delenv("EMAIL_VERIFICATION_REQUIRED", raising=False)
        monkeypatch.delenv("IS_PULL_REQUEST", raising=False)
        monkeypatch.delenv("STAGING_DEPLOYMENT", raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()
        return get_settings

    def test_unset_app_env_is_production(self, monkeypatch):
        get_settings = self._fresh(monkeypatch)
        settings = get_settings()
        assert settings.app_env == "production"
        assert settings.strict_env is True
        get_settings.cache_clear()

    def test_unknown_app_env_is_production(self, monkeypatch):
        get_settings = self._fresh(monkeypatch, APP_ENV="prodduction")
        settings = get_settings()
        assert settings.app_env == "production"
        get_settings.cache_clear()

    def test_empty_app_env_is_production(self, monkeypatch):
        get_settings = self._fresh(monkeypatch, APP_ENV="  ")
        assert get_settings().app_env == "production"
        get_settings.cache_clear()

    def test_aliases_resolve(self, monkeypatch):
        get_settings = self._fresh(monkeypatch, APP_ENV="dev")
        assert get_settings().app_env == "development"
        get_settings.cache_clear()

    def test_staging_is_strict(self, monkeypatch):
        """staging gets every gate production does, without pretending to be it."""
        get_settings = self._fresh(monkeypatch, APP_ENV="staging")
        settings = get_settings()
        assert settings.strict_env is True
        assert settings.email_verification_required is True
        get_settings.cache_clear()

    def test_development_is_not_strict(self, monkeypatch):
        get_settings = self._fresh(monkeypatch, APP_ENV="development")
        assert get_settings().strict_env is False
        get_settings.cache_clear()

    def test_preview_with_live_paystack_key_refuses_to_boot(self, monkeypatch):
        get_settings = self._fresh(
            monkeypatch,
            APP_ENV="production",
            IS_PULL_REQUEST="true",
            PAYSTACK_SECRET_KEY="sk_" + "live_previewkey",
        )
        import pytest

        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "pull-request preview" in str(exc.value)
        get_settings.cache_clear()

    def test_preview_with_admin_setup_refuses_to_boot(self, monkeypatch):
        """/auth/setup must never be open on an instance any PR can reach."""
        import pytest

        get_settings = self._fresh(
            monkeypatch,
            APP_ENV="production",
            IS_PULL_REQUEST="true",
            ADMIN_SETUP_ENABLED="true",
            ADMIN_SETUP_TOKEN="bootstrap-token",
        )
        with pytest.raises(ValueError) as exc:
            get_settings()
        assert "ADMIN_SETUP_ENABLED" in str(exc.value)
        get_settings.cache_clear()


class TestClockSkewGuard:
    """check_clock_skew() must fail loudly (ERROR) when the app clock drifts
    from an NTP reference beyond the threshold, stay quiet within it, and never
    raise when the reference is unreachable (fail-open)."""

    @staticmethod
    def _prod_settings():
        from app.config import Settings
        return Settings(app_env="production", clock_skew_max_minutes=5)

    def test_skipped_outside_production(self, caplog):
        """In development the guard is a no-op — no fetch, no logs."""
        import logging

        from app.config import Settings, check_clock_skew

        s = Settings(app_env="development")
        with caplog.at_level(logging.WARNING, logger="app.config"):
            check_clock_skew(s)
        assert not any("clock skew" in r.message.lower() for r in caplog.records)

    def test_logs_error_when_clock_ahead(self, caplog, monkeypatch):
        """Clock 2h AHEAD of real time → ERROR."""
        import logging

        from app.config import check_clock_skew

        monkeypatch.setattr("app.config._fetch_reference_epoch", lambda: time.time() + 7200)
        with caplog.at_level(logging.ERROR, logger="app.config"):
            check_clock_skew(self._prod_settings())
        assert any("CLOCK SKEW" in r.message for r in caplog.records)

    def test_logs_error_when_clock_behind(self, caplog, monkeypatch):
        """Clock 2h BEHIND real time → ERROR (direction doesn't matter)."""
        import logging

        from app.config import check_clock_skew

        monkeypatch.setattr("app.config._fetch_reference_epoch", lambda: time.time() - 7200)
        with caplog.at_level(logging.ERROR, logger="app.config"):
            check_clock_skew(self._prod_settings())
        assert any("CLOCK SKEW" in r.message for r in caplog.records)

    def test_no_error_within_threshold(self, caplog, monkeypatch):
        """Skew under the threshold → no ERROR (info-level only)."""
        import logging

        from app.config import check_clock_skew

        monkeypatch.setattr("app.config._fetch_reference_epoch", lambda: time.time() + 30)
        with caplog.at_level(logging.ERROR, logger="app.config"):
            check_clock_skew(self._prod_settings())
        assert not any("CLOCK SKEW" in r.message for r in caplog.records)

    def test_fail_open_when_reference_unreachable(self, caplog, monkeypatch):
        """No NTP reference → warning, no raise, no ERROR."""
        import logging

        from app.config import check_clock_skew

        monkeypatch.setattr("app.config._fetch_reference_epoch", lambda: None)
        with caplog.at_level(logging.WARNING, logger="app.config"):
            check_clock_skew(self._prod_settings())  # must not raise
        assert any("no NTP reference reachable" in r.message for r in caplog.records)

    def test_fail_open_when_fetch_raises(self, caplog, monkeypatch):
        """A raising reference fetch → warning, no crash."""
        import logging

        from app.config import check_clock_skew

        def boom():
            raise OSError("network down")

        monkeypatch.setattr("app.config._fetch_reference_epoch", boom)
        with caplog.at_level(logging.WARNING, logger="app.config"):
            check_clock_skew(self._prod_settings())  # must not raise
        assert any("skipped" in r.message for r in caplog.records)

    def test_reference_epoch_never_raises(self, monkeypatch):
        """_fetch_reference_epoch() returns None (never raises) when every source fails."""
        from app.config import _fetch_reference_epoch

        def _raise(*args, **kwargs):
            raise OSError("network down")

        monkeypatch.setattr("urllib.request.urlopen", _raise)
        assert _fetch_reference_epoch(timeout=0.001) is None

    def test_settings_default_threshold(self):
        """CLOCK_SKEW_MAX_MINUTES defaults to 5 minutes."""
        from app.config import Settings

        assert Settings().clock_skew_max_minutes == 5


class TestInMemoryRateLimitFallbacks:
    """When Redis is unavailable, in-memory stores must still enforce rate limits."""

    LOGIN_URL = "/auth/login"
    FORGOT_URL = "/auth/forgot-password"

    def _disable_redis(self, monkeypatch, route_module):
        """Force a route module's get_redis to return None (Redis down)."""
        monkeypatch.setattr(route_module, "get_redis", AsyncMock(return_value=None))

    def test_login_lockout_in_memory_fallback(self, client, mock_conn, monkeypatch):
        """Login lockout still works with the in-memory store when Redis is down."""
        import app.routes.auth as auth_route
        self._disable_redis(monkeypatch, auth_route)

        saved = dict(auth_route._login_attempts)
        auth_route._login_attempts.clear()
        try:
            for _ in range(5):
                resp = client.post(self.LOGIN_URL, json={"email": "user@example.com", "password": "wrongPass1"})
                assert resp.status_code == 401
            resp = client.post(self.LOGIN_URL, json={"email": "user@example.com", "password": "wrongPass1"})
            assert resp.status_code == 429
            assert "Too many login attempts" in resp.json()["detail"]
        finally:
            auth_route._login_attempts.clear()
            auth_route._login_attempts.update(saved)

    def test_login_in_memory_keyed_by_ip_and_email(self, client, mock_conn, monkeypatch):
        """In-memory fallback keeps the IP+email scoping: attacker can't block victim."""
        import app.routes.auth as auth_route
        self._disable_redis(monkeypatch, auth_route)

        saved = dict(auth_route._login_attempts)
        auth_route._login_attempts.clear()
        try:
            for _ in range(5):
                client.post(self.LOGIN_URL, json={"email": "attacker@example.com", "password": "wrongPass1"})
            # Victim's account (different email, same IP) is NOT locked out
            _mock_bcrypt_user(mock_conn, email="user@example.com")
            resp = client.post(self.LOGIN_URL, json={"email": "user@example.com", "password": "securePass123"})
            assert resp.status_code == 200
        finally:
            auth_route._login_attempts.clear()
            auth_route._login_attempts.update(saved)

    def test_forgot_password_in_memory_fallback(self, client, monkeypatch):
        """forgot-password is limited to 1 request/60s per IP even without Redis."""
        import app.routes.auth as auth_route
        self._disable_redis(monkeypatch, auth_route)

        saved = dict(auth_route._forgot_requests)
        auth_route._forgot_requests.clear()
        try:
            resp = client.post(self.FORGOT_URL, json={"email": "user@example.com"})
            assert resp.status_code == 200
            resp = client.post(self.FORGOT_URL, json={"email": "user@example.com"})
            assert resp.status_code == 429
            assert "Please wait" in resp.json()["detail"]
        finally:
            auth_route._forgot_requests.clear()
            auth_route._forgot_requests.update(saved)

    def test_forgot_password_email_failure_still_returns_200(self, client, mock_conn, monkeypatch):
        """A raising email service must NOT 500 the endpoint — the anti-enumeration
        success response is always returned (a 200/500 split would leak which
        emails are registered, and users would see a generic frontend error)."""
        import app.routes.auth as auth_route

        # A registered user exists, so the route takes the email-send path.
        mock_conn.fetchrow.return_value = {
            "id": UUID("11111111-1111-4111-8111-111111111111"),
            "email": "user@example.com",
        }

        async def _boom(*args, **kwargs):
            raise RuntimeError("resend down")

        monkeypatch.setattr(auth_route, "send_password_reset_email", _boom)

        resp = client.post(self.FORGOT_URL, json={"email": "user@example.com"})
        assert resp.status_code == 200
        assert "password reset link has been sent" in resp.json()["detail"]

    def test_forgot_password_in_memory_keyed_on_xff(self, client, monkeypatch):
        """In-memory forgot-password limit keys on the resolved XFF client IP."""
        import app.routes.auth as auth_route
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 2)
        self._disable_redis(monkeypatch, auth_route)

        saved = dict(auth_route._forgot_requests)
        auth_route._forgot_requests.clear()
        try:
            # Seed the store with a recent request from the XFF client IP
            auth_route._forgot_requests["203.0.113.9"] = time.time()
            resp = client.post(
                self.FORGOT_URL,
                json={"email": "user@example.com"},
                headers={"X-Forwarded-For": "203.0.113.9, 104.22.17.40"},
            )
            assert resp.status_code == 429
            assert "Please wait" in resp.json()["detail"]
        finally:
            auth_route._forgot_requests.clear()
            auth_route._forgot_requests.update(saved)

    def test_public_file_rate_limit_in_memory_fallback(self, client, monkeypatch):
        """GET /files/public/{id} is rate limited (120/min) even without Redis."""
        import app.routes.files as files_route
        self._disable_redis(monkeypatch, files_route)

        saved = dict(files_route._public_file_requests)
        files_route._public_file_requests.clear()
        try:
            # Seed the in-memory store AT the configured cap for this IP
            files_route._public_file_requests["testclient"] = [time.time()] * files_route.PUBLIC_FILE_LIMIT
            resp = client.get("/files/public/11111111-1111-4111-8111-111111111111")
            assert resp.status_code == 429
            assert "Rate limit exceeded" in resp.json()["detail"]
        finally:
            files_route._public_file_requests.clear()
            files_route._public_file_requests.update(saved)

    def test_analytics_get_rate_limit_in_memory_fallback(self, client, auth_headers, monkeypatch):
        """GET /analytics/{file_id} is rate limited (120/min) even without Redis."""
        import app.routes.analytics as analytics_route
        self._disable_redis(monkeypatch, analytics_route)

        saved = dict(analytics_route._analytics_get_requests)
        analytics_route._analytics_get_requests.clear()
        try:
            analytics_route._analytics_get_requests["testclient"] = [time.time()] * analytics_route.ANALYTICS_GET_LIMIT
            resp = client.get("/analytics/11111111-1111-4111-8111-111111111111", headers=auth_headers)
            assert resp.status_code == 429
            assert "Rate limit exceeded" in resp.json()["detail"]
        finally:
            analytics_route._analytics_get_requests.clear()
            analytics_route._analytics_get_requests.update(saved)

    def test_upload_rate_limit_in_memory_fallback(self, client, auth_headers, mock_conn, monkeypatch):
        """POST /upload is limited (10/hour per IP) even without Redis."""
        import app.routes.upload as upload_route
        self._disable_redis(monkeypatch, upload_route)

        # The limiter fires after validation/usage checks — provide a user row
        # so the request reaches the storage-bound limiter.
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},
            None,  # no usage record
        ]

        saved = dict(upload_route._upload_requests)
        upload_route._upload_requests.clear()
        try:
            upload_route._upload_requests["testclient"] = [time.time()] * 10
            resp = client.post(
                "/upload",
                headers=auth_headers,
                files={"file": ("test.mp4", BytesIO(b"test"), "video/mp4")},
            )
            assert resp.status_code == 429
            assert "Upload limit reached" in resp.json()["detail"]
        finally:
            upload_route._upload_requests.clear()
            upload_route._upload_requests.update(saved)

    def test_global_middleware_in_memory_fallback(self, client, monkeypatch):
        """The global middleware limiter still works when Redis is down.

        Note: the FastAPI app is a module singleton, so mw._memory_store persists for
        the whole session. Only this test forces app.database.get_redis → None, so
        save/clear/restore around it keeps other tests safe. Any future test that
        patches get_redis to None must do the same.
        """
        import app.database
        monkeypatch.setattr(app.database, "get_redis", AsyncMock(return_value=None))

        mw = self._find_rate_limit_middleware(client.app)
        assert mw is not None, "RateLimitMiddleware not found in middleware stack"

        saved = dict(mw._memory_store)
        mw._memory_store.clear()
        try:
            limit = mw._limit
            responses = []
            for _ in range(limit + 1):
                # /files is not rate-limit-exempt (unlike /health); auth returns 401,
                # but the middleware still counts the request before the route runs.
                responses.append(client.get("/files"))
            assert [r.status_code for r in responses[:limit]] == [401] * limit
            assert responses[limit].status_code == 429
            assert "Rate limit exceeded" in responses[limit].json()["detail"]
        finally:
            mw._memory_store.clear()
            mw._memory_store.update(saved)

    def test_global_middleware_exempts_public_rate_limited_endpoints(self, client, auth_headers, monkeypatch):
        """The already-route-limited public endpoints (/analytics/event,
        /analytics/public/*, /files/public/*) are exempt from the GLOBAL
        middleware limiter.

        The embed player posts chunk_downloaded analytics up to 1/sec per
        viewer and the demo page polls public stats every 5s — legitimate high
        frequency traffic that would otherwise 429 every request on a shared
        (NAT) IP. Each of these already has its own dedicated per-IP route
        limiter, so the global burst cap must not double-count them.
        """
        import app.database
        monkeypatch.setattr(app.database, "get_redis", AsyncMock(return_value=None))

        mw = self._find_rate_limit_middleware(client.app)
        assert mw is not None, "RateLimitMiddleware not found in middleware stack"

        saved = dict(mw._memory_store)
        mw._memory_store.clear()
        try:
            # Saturate the IP's global budget: the full window of requests already recorded.
            mw._memory_store["testclient"] = [time.time()] * mw._limit

            # A non-exempt endpoint is still blocked.
            resp = client.get("/files")
            assert resp.status_code == 429

            # /analytics/event sails through the global limiter — it reaches the
            # route and is rejected there (invalid event type) instead of being
            # 429'd by middleware.
            resp = client.post("/analytics/event", json={
                "file_id": "22222222-2222-4222-8222-222222222222",
                "event_type": "not_a_real_event",
            })
            assert resp.status_code == 400
            assert "Invalid event type" in resp.json()["detail"]

            # /analytics/public/{id} passes the middleware (route returns 404
            # for the unknown file, not a middleware 429).
            resp = client.get("/analytics/public/22222222-2222-4222-8222-222222222222")
            assert resp.status_code == 404

            # /files/public/{id} passes the middleware too.
            resp = client.get("/files/public/22222222-2222-4222-8222-222222222222")
            assert resp.status_code == 404
        finally:
            mw._memory_store.clear()
            mw._memory_store.update(saved)

    def test_global_middleware_exempts_chunk_uploads(self, client, auth_headers, monkeypatch):
        """POST /upload/chunk/* is exempt from the global middleware limiter.

        A real file ships one request per ≤4MB chunk (a 100MB video = 25+), so
        counting every chunk against the global per-IP budget would 429 the
        upload mid-stream. The chunk endpoints keep their own protection (JWT,
        session ownership, index bounds, size cap, per-IP upload limiter at
        finalize) — only the bursty chunk data path is exempt.
        """
        import app.database
        monkeypatch.setattr(app.database, "get_redis", AsyncMock(return_value=None))

        mw = self._find_rate_limit_middleware(client.app)
        assert mw is not None, "RateLimitMiddleware not found in middleware stack"

        saved = dict(mw._memory_store)
        mw._memory_store.clear()
        try:
            # Saturate the IP's global budget: the full window of requests already recorded.
            mw._memory_store["testclient"] = [time.time()] * mw._limit

            # A non-exempt endpoint is still blocked (6th request in the window).
            resp = client.get("/files")
            assert resp.status_code == 429

            # A chunk PUT sails through the global limiter — it reaches the
            # route and is rejected there (no session) instead of being 429'd
            # by middleware. 404 (session not found) proves the middleware let
            # it pass; a 429 would mean the exemption failed.
            resp = client.post(
                "/upload/chunk/22222222-2222-4222-8222-222222222222/0",
                headers=auth_headers,
                files={"chunk": ("c", BytesIO(b"data"), "application/octet-stream")},
            )
            assert resp.status_code == 404
            assert "Upload session not found" in resp.json()["detail"]
        finally:
            mw._memory_store.clear()
            mw._memory_store.update(saved)

    def test_global_middleware_exempts_auth_endpoints(self, client, auth_headers, monkeypatch):
        """/auth/* is exempt from the GLOBAL middleware limiter.

        Every auth endpoint carries a DEDICATED, tighter per-IP control than
        this burst cap: login (5 failed / 15 min per IP+email), register
        (10/hr), forgot-password (1/60s), MFA confirm (5/15 min), and the rest
        are token/session-gated. The global budget used to double-count them
        and 429'd legitimate logins on busy shared (NAT) IPs with a
        "Try again in 10s" that never cleared while other traffic on the
        shared key kept the bucket full — the exact production symptom this
        exemption fixes.
        """
        import app.database
        monkeypatch.setattr(app.database, "get_redis", AsyncMock(return_value=None))

        mw = self._find_rate_limit_middleware(client.app)
        assert mw is not None, "RateLimitMiddleware not found in middleware stack"

        saved = dict(mw._memory_store)
        mw._memory_store.clear()
        try:
            # Saturate the IP's global budget: the full window of requests already recorded.
            mw._memory_store["testclient"] = [time.time()] * mw._limit

            # A non-exempt endpoint is still blocked.
            resp = client.get("/files")
            assert resp.status_code == 429

            # /auth/login sails through the global limiter — it reaches the
            # route and returns 401 (no such user) instead of a middleware 429.
            resp = client.post("/auth/login", json={
                "email": "nobody@example.com",
                "password": "wrongPass123",
            })
            assert resp.status_code == 401
            assert resp.json()["detail"] == "Invalid email or password"

            # /auth/me passes the middleware too (route returns 401 unauth'd).
            resp = client.get("/auth/me")
            assert resp.status_code == 401
        finally:
            mw._memory_store.clear()
            mw._memory_store.update(saved)

    def test_a_latched_redis_counter_cannot_lock_an_ip_out_for_ever(
        self, client, monkeypatch
    ):
        """A counter with no TTL is an expired window, not a life sentence.

        Real symptom, found by the capacity run (2026-10-29):
        `ratelimit:127.0.0.1:global` sat at exactly the limit with TTL -1 and
        every subsequent request from that address was 429'd — including the
        worker's heartbeat, which then made the node look dead. The INCR had
        landed and the EXPIRE had not (a Redis blip between the two commands,
        or a restored snapshot), so the window could never end. The middleware
        must drop such a key and start a new window instead of escalating a
        stuck counter.
        """
        import app.database

        redis = AsyncMock()
        redis.get = AsyncMock(return_value="300")
        redis.ttl = AsyncMock(return_value=-1)  # no expiry: latched
        redis.incr = AsyncMock(return_value=1)
        redis.delete = AsyncMock(return_value=True)
        redis.expire = AsyncMock(return_value=True)
        monkeypatch.setattr(app.database, "get_redis", AsyncMock(return_value=redis))

        mw = self._find_rate_limit_middleware(client.app)
        assert mw is not None
        resp = client.get("/files")

        assert resp.status_code != 429, resp.json()
        redis.delete.assert_awaited_with("ratelimit:testclient:global")
        redis.expire.assert_awaited_with("ratelimit:testclient:global", mw._window)

    def test_a_redis_counter_inside_its_window_still_blocks(self, client, monkeypatch):
        """The latch fix must not disarm the limiter for a healthy window."""
        import app.database

        redis = AsyncMock()
        redis.get = AsyncMock(return_value="300")
        redis.ttl = AsyncMock(return_value=7)
        redis.incr = AsyncMock(return_value=301)
        redis.delete = AsyncMock(return_value=True)
        redis.expire = AsyncMock(return_value=True)
        monkeypatch.setattr(app.database, "get_redis", AsyncMock(return_value=redis))

        resp = client.get("/files")
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "7"
        redis.delete.assert_not_awaited()

    @staticmethod
    def _find_rate_limit_middleware(app):
        """Walk the ASGI middleware chain to find the RateLimitMiddleware instance."""
        from app.main import RateLimitMiddleware
        stack = getattr(app, "middleware_stack", None)
        depth = 0
        while stack is not None and depth < 20:
            if isinstance(stack, RateLimitMiddleware):
                return stack
            stack = getattr(stack, "app", None)
            depth += 1
        return None



class TestLoginPerIpBudget:
    """R-02: a per-IP ceiling over FAILED logins that a rotating email cannot dodge.

    The existing lockout is keyed by (IP, email), which is right for account
    protection and useless as a cost ceiling: changing the address every request
    never trips it, yet each request still pays a full bcrypt. Failures are what an
    attack produces, and carrier-grade NAT means successes must not count.
    """

    URL = "/auth/login"

    @staticmethod
    def _force_in_memory(monkeypatch):
        import app.routes.auth as auth_routes

        async def _no_redis():
            return None

        monkeypatch.setattr(auth_routes, "get_redis", _no_redis)
        auth_routes._login_ip_failures.clear()

    @staticmethod
    def _limit(monkeypatch, failures: int):
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "rate_limit_login_failures_per_ip", failures)

    def _fail_login(self, client, email="nobody@example.com"):
        return client.post(self.URL, json={"email": email, "password": "WrongPass123"})

    def test_a_rotating_email_hits_the_ip_ceiling(self, client, mock_conn, monkeypatch):
        self._force_in_memory(monkeypatch)
        self._limit(monkeypatch, 2)
        mock_conn.fetchrow.return_value = None
        try:
            last = None
            codes = []
            for i in range(3):
                last = self._fail_login(client, f"nobody{i}@example.com")
                codes.append(last.status_code)
            assert codes[:2] == [401, 401], codes
            assert codes[2] == 429, codes
            assert "failed login attempts from this network" in last.json()["detail"]
        finally:
            import app.routes.auth as auth_routes

            auth_routes._login_ip_failures.clear()

    def test_the_default_ceiling_survives_a_shared_ip(self, client, mock_conn, monkeypatch):
        """A hundred failures is the shipped default; 99 wrong passwords is not it.

        The ceiling exists for a spray, not for a floor of people behind one NAT, so
        the number that ships must leave real shared-network use untouched.
        """
        from app.config import get_settings

        assert get_settings().rate_limit_login_failures_per_ip == 100
        self._force_in_memory(monkeypatch)
        mock_conn.fetchrow.return_value = None
        try:
            for i in range(99):
                assert self._fail_login(client, f"nobody{i}@example.com").status_code == 401
        finally:
            import app.routes.auth as auth_routes

            auth_routes._login_ip_failures.clear()

    def test_successful_logins_do_not_consume_the_budget(self, client, mock_conn, monkeypatch):
        """The ceiling counts failures only — ten good sign-ins from one IP are free."""
        from uuid import UUID

        import app.routes.auth as auth_routes
        from app.auth import hash_password

        self._force_in_memory(monkeypatch)
        self._limit(monkeypatch, 2)
        mock_conn.fetchrow.return_value = {
            "id": UUID("11111111-1111-4111-8111-111111111111"),
            "email": "real@example.com",
            "password_hash": hash_password("RightPass123"),
            "verified": True,
            "mfa_enabled": False,
            "is_admin": False,
        }
        mock_conn.execute.return_value = "UPDATE 1"
        monkeypatch.setattr(
            auth_routes, "get_settings", lambda: type("S", (), {
                "email_verification_required": False,
                "mfa_required": False,
                "rate_limit_login_failures_per_ip": 2,
                "rate_limit_login_failures_window": 900,
                "access_token_expire_minutes": 60,
            })()
        )
        try:
            for _ in range(10):
                resp = client.post(
                    self.URL, json={"email": "real@example.com", "password": "RightPass123"}
                )
                assert resp.status_code == 200, resp.text
            assert not any(auth_routes._login_ip_failures.values()), auth_routes._login_ip_failures
        finally:
            auth_routes._login_ip_failures.clear()
