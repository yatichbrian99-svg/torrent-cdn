"""V-03 regression tests — client IP resolution on the verified Render chain.

The deployed topology (verified 2026-11, see docs/security/ASSESSMENT.md §V-03)
is::

    client → Cloudflare edge → Render load balancer → app

Render APPENDS the address it saw to ``X-Forwarded-For`` and never strips the
inbound header, so a client-supplied value always sits to the LEFT of the two
entries our infrastructure appends. These tests pin the two properties that
matter:

1. a forged leading ``X-Forwarded-For`` entry cannot change the resolved IP;
2. per-IP rate limiting keys on that resolved IP (unit resolution is covered in
   tests/test_security.py::TestGetClientIp).
"""

from __future__ import annotations

import pytest
from starlette.requests import Request


def _request(xff: str | None, peer: str, auth: str | None = None) -> Request:
    headers = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode()))
    if auth is not None:
        headers.append((b"x-edge-proxy-auth", auth.encode()))
    return Request({"type": "http", "headers": headers, "client": (peer, 12345)})


@pytest.fixture
def render_chain(monkeypatch):
    """Point the resolver at the production Render shape (2 hops)."""
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "trusted_proxy_hops", 2)
    monkeypatch.setattr(settings, "edge_proxy_auth", "")
    return settings


class TestForgedXffDoesNotMoveTheClient:
    def test_forged_leading_entry_is_ignored(self, render_chain):
        """The exact attack the old scheme allowed: prepend an IP, rotate the key."""
        from app.security import get_client_ip

        honest = _request("198.51.100.29, 104.22.17.40", peer="10.21.157.68")
        forged = _request(
            "203.0.113.77, 198.51.100.29, 104.22.17.40", peer="10.21.157.68"
        )
        assert get_client_ip(honest) == "198.51.100.29"
        assert get_client_ip(forged) == "198.51.100.29"

    def test_repeated_forgeries_all_resolve_to_the_same_client(self, render_chain):
        """Ten different forged prefixes, one identity — no rotation possible."""
        from app.security import get_client_ip

        resolved = {
            get_client_ip(
                _request(f"203.0.{i}.{i}, 198.51.100.29, 104.22.17.40", peer="10.21.157.68")
            )
            for i in range(1, 11)
        }
        assert resolved == {"198.51.100.29"}

    def test_socket_peer_is_used_when_the_chain_is_incomplete(self, render_chain):
        """A short header means the chain is not what we think it is — never
        fall back to an entry the client may have written."""
        from app.security import get_client_ip

        req = _request("203.0.113.77", peer="10.21.157.68")
        assert get_client_ip(req) == "10.21.157.68"


class TestRateLimitsKeyOnTheResolvedIp:
    """The login lockout is the per-IP control an attacker would most like to
    rotate past, so it is the integration point these tests drive."""

    LOGIN_URL = "/auth/login"

    @pytest.fixture
    def locked_out_for(self, mock_redis):
        def _arm(ip: str, email: str = "user@example.com") -> str:
            key = f"login_attempts:{ip}:{email}"
            mock_redis.get.side_effect = lambda k: "5" if k == key else None
            return key

        return _arm

    def test_forged_xff_entry_cannot_rotate_the_lockout_key(
        self, client, mock_conn, mock_redis, monkeypatch, locked_out_for
    ):
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 2)
        locked_out_for("198.51.100.29")

        resp = client.post(
            self.LOGIN_URL,
            json={"email": "user@example.com", "password": "wrongPass1"},
            headers={"X-Forwarded-For": "203.0.113.77, 198.51.100.29, 104.22.17.40"},
        )
        assert resp.status_code == 429

    def test_two_different_clients_get_independent_buckets(
        self, client, mock_conn, mock_redis, monkeypatch, locked_out_for
    ):
        """Per-USER limiting has to survive the shared Cloudflare/Render hops."""
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 2)
        locked_out_for("198.51.100.29")  # the OTHER client is locked out

        resp = client.post(
            self.LOGIN_URL,
            json={"email": "user@example.com", "password": "wrongPass1"},
            headers={"X-Forwarded-For": "203.0.113.50, 104.22.17.40"},
        )
        # Not 429: the lockout belongs to 198.51.100.29, not to the shared hop.
        assert resp.status_code != 429
