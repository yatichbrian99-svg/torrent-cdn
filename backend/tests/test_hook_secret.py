"""The MediaMTX hook secret: compared in constant time, never logged.

Two separate weaknesses in one place:

* the secret was compared with ``==``, which returns at the first differing
  byte, so an attacker who can time the auth hook learns the prefix;
* MediaMTX 1.11 cannot send custom headers, so the secret travels as
  ``?secret=`` — and uvicorn's access log prints the request target, so the
  shared secret was written to the log file (and to anything that scrapes it).
"""

from __future__ import annotations

import logging
from typing import ClassVar

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.log_redaction import AccessLogRedactionFilter, redact_url
from app.routes import live_internal

SECRET = "s3cr3t-hook-value"


def _settings_with(edge_secret: str):
    """Stand-in for get_settings() exposing only what the guard reads."""
    from types import SimpleNamespace

    return lambda: SimpleNamespace(edge_proxy_auth=edge_secret)


def _request(headers: dict[str, str] | None = None, query: bytes = b"") -> Request:
    raw_headers = [
        (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
    ]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/internal/mediamtx/auth",
            "query_string": query,
            "headers": raw_headers,
            "client": ("203.0.113.9", 1234),
        }
    )


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(live_internal, "_HOOK_SECRET", SECRET)
    live_internal._hook_bad_attempts.clear()


class TestEdgeHeaderIsValueBound:
    """V-08: `_reject_public` refused any request that *carried*
    `x-edge-proxy-auth`, without looking at its value — the inverse of the
    value-bound check `get_client_ip` uses. With `EDGE_PROXY_AUTH` set (every
    real deployment) it now refuses only a genuinely edge-stamped request, so a
    stale header from a rotated secret no longer breaks the hooks."""

    def test_a_request_carrying_the_real_edge_secret_is_refused(self, monkeypatch):
        monkeypatch.setattr(live_internal, "get_settings", _settings_with("edge-secret"))
        with pytest.raises(HTTPException) as exc:
            live_internal._reject_public(_request({"X-Edge-Proxy-Auth": "edge-secret"}))
        assert exc.value.status_code == 404

    def test_a_stale_or_wrong_edge_value_is_not_mistaken_for_the_edge(
        self, monkeypatch
    ):
        monkeypatch.setattr(live_internal, "get_settings", _settings_with("edge-secret"))
        # No raise: this is what a rotated-secret deployment looks like, and the
        # hook still has to work (it is then gated by the hook secret + the
        # source allowlist, exactly as a request without the header is).
        live_internal._reject_public(_request({"X-Edge-Proxy-Auth": "old-secret"}))

    def test_with_no_edge_secret_configured_presence_still_refuses(
        self, monkeypatch
    ):
        """Nothing to compare against, so the only signal we have is presence —
        kept deliberately, because this guard's job is to keep public-origin
        traffic out of the hooks and an unset secret means we cannot tell."""
        monkeypatch.setattr(live_internal, "get_settings", _settings_with(""))
        with pytest.raises(HTTPException) as exc:
            live_internal._reject_public(_request({"X-Edge-Proxy-Auth": "anything"}))
        assert exc.value.status_code == 404

    def test_a_hook_without_the_header_passes_the_guard(self, monkeypatch):
        monkeypatch.setattr(live_internal, "get_settings", _settings_with("edge-secret"))
        live_internal._reject_public(_request())


class TestRejectPublicTruthTable:
    """The full six-cell table, stated as a table.

    `x-edge-proxy-auth` is stamped by our Vercel edge on every request it
    proxies. So "the header authenticated against EDGE_PROXY_AUTH" means "this
    came from public traffic through the frontend", and the guard's job is to
    404 exactly those. A MediaMTX hook never carries it and must pass through
    to the hook secret and source allowlist.

    When EDGE_PROXY_AUTH is unset there is no value to compare, so the guard
    falls back to presence — the only signal left, and still the right one,
    because public traffic carries the header either way.
    """

    # (configured edge secret, header value or None, expected outcome)
    CASES: ClassVar[list[tuple[str, str | None, int | None]]] = [
        ("edge-secret", "edge-secret", 404),  # public traffic via Vercel
        ("edge-secret", "old-secret", None),  # stale header: hook must work
        ("edge-secret", None, None),  # a genuine MediaMTX hook
        ("", "edge-secret", 404),  # no value to compare: presence decides
        ("", "anything", 404),
        ("", None, None),
    ]

    @pytest.mark.parametrize("configured,header,expected", CASES)
    def test_cell(self, monkeypatch, configured, header, expected):
        monkeypatch.setattr(
            live_internal, "get_settings", _settings_with(configured)
        )
        request = _request({"X-Edge-Proxy-Auth": header} if header else {})
        if expected is None:
            live_internal._reject_public(request)
        else:
            with pytest.raises(HTTPException) as exc:
                live_internal._reject_public(request)
            assert exc.value.status_code == expected

    @pytest.mark.parametrize("configured,header,expected", CASES)
    def test_agrees_with_the_edge_helper(self, monkeypatch, configured, header, expected):
        """The guard must not reimplement the check it shares with
        `get_client_ip`: with a secret configured, block exactly the requests
        `_edge_authenticated` calls ours. This is what "value-bound" means and
        it is the assertion the V-08 fix stands on."""
        from app.security import _edge_authenticated

        monkeypatch.setattr(
            live_internal, "get_settings", _settings_with(configured)
        )
        request = _request({"X-Edge-Proxy-Auth": header} if header else {})
        if configured:
            assert (_edge_authenticated(request, configured) is True) == (
                expected == 404
            )

    def test_an_empty_header_value_is_not_an_edge_marker(self, monkeypatch):
        """A header sent with no value is not "presence" for this guard; the
        old check used truthiness, so this cell was already permissive and must
        stay that way rather than become a new 404 for hooks."""
        monkeypatch.setattr(live_internal, "get_settings", _settings_with(""))
        live_internal._reject_public(_request({"X-Edge-Proxy-Auth": ""}))


class TestHookSecretComparison:
    def test_the_header_is_accepted(self):
        live_internal._check_hook_secret(_request({"X-Hook-Secret": SECRET}))

    def test_the_query_form_still_works_for_mediamtx(self):
        live_internal._check_hook_secret(_request(query=f"secret={SECRET}".encode()))

    def test_a_wrong_secret_is_refused(self, monkeypatch):
        monkeypatch.setattr(live_internal, "_HOOK_BAD_LIMIT", 100)
        with pytest.raises(HTTPException) as exc:
            live_internal._check_hook_secret(_request({"X-Hook-Secret": "nope"}))
        assert exc.value.status_code == 403

    def test_a_prefix_of_the_secret_is_refused(self, monkeypatch):
        """The old ``==`` gave this away a byte at a time; it must be refused."""
        monkeypatch.setattr(live_internal, "_HOOK_BAD_LIMIT", 100)
        for length in range(len(SECRET)):
            with pytest.raises(HTTPException):
                live_internal._check_hook_secret(
                    _request({"X-Hook-Secret": SECRET[:length]})
                )

    def test_the_comparison_is_constant_time(self):
        """The source uses hmac.compare_digest, not ==."""
        import inspect

        source = inspect.getsource(live_internal._check_hook_secret)
        assert "hmac.compare_digest" in source


class TestHookSourceRestriction:
    """The hook secret is the only thing standing between the internet and
    ``/api/internal/mediamtx/*`` on Render, and MediaMTX 1.11's auth hook is a
    URL — it cannot carry a header, so ``?secret=`` has to keep working and the
    value inevitably reaches a proxy log. ``MEDIAMTX_HOOK_ALLOWED_IPS`` is the
    second gate: when it is set, only the media edge's address may call the
    hooks even with the correct secret. It is checked against the RESOLVED
    client IP (V-03), not the socket peer, because the socket peer is Cloudflare.
    """

    URL = "/api/internal/mediamtx/auth"

    @staticmethod
    def _patch_setting(monkeypatch, allowed: str, client_ip: str = "203.0.113.9"):
        from app.config import get_settings

        settings = get_settings()
        monkeypatch.setattr(settings, "mediamtx_hook_allowed_ips", allowed)
        monkeypatch.setattr(live_internal, "get_client_ip", lambda request: client_ip)
        return settings

    def test_an_unlisted_source_is_refused_even_with_the_right_secret(self, monkeypatch):
        self._patch_setting(monkeypatch, "198.51.100.7")
        with pytest.raises(HTTPException) as exc:
            live_internal._check_hook_secret(_request({"X-Hook-Secret": SECRET}))
        # 404, not 403: an unlisted caller should not learn that the endpoint
        # exists but is filtered.
        assert exc.value.status_code == 404

    def test_a_listed_source_with_the_right_secret_is_accepted(self, monkeypatch):
        self._patch_setting(monkeypatch, "198.51.100.0/24, 203.0.113.9")
        live_internal._check_hook_secret(_request({"X-Hook-Secret": SECRET}))

    def test_the_query_form_is_restricted_the_same_way(self, monkeypatch):
        self._patch_setting(monkeypatch, "198.51.100.7")
        with pytest.raises(HTTPException) as exc:
            live_internal._check_hook_secret(_request(query=f"secret={SECRET}".encode()))
        assert exc.value.status_code == 404

    def test_unset_means_no_source_restriction(self, monkeypatch):
        """Default behaviour is unchanged, so an existing deployment does not
        lose ingest when this is not configured."""
        self._patch_setting(monkeypatch, "")
        live_internal._check_hook_secret(_request({"X-Hook-Secret": SECRET}))

    def test_a_malformed_allowlist_fails_closed(self, monkeypatch):
        """A typo'd CIDR must not silently widen the gate to everyone."""
        self._patch_setting(monkeypatch, "not-an-ip")
        with pytest.raises(HTTPException) as exc:
            live_internal._check_hook_secret(_request({"X-Hook-Secret": SECRET}))
        assert exc.value.status_code == 404


class TestEdgeStampedRequestAtTheRoute:
    """The guard at the route, not just the unit — the stated intent is that
    public traffic proxied through Vercel (which stamps the header) cannot
    reach a live-control hook, while a MediaMTX hook still can."""

    URL = "/api/internal/mediamtx/not-ready"

    def test_a_vercel_proxied_request_is_refused(self, client, mock_conn, monkeypatch):
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "edge_proxy_auth", "edge-secret")
        resp = client.post(
            self.URL, data={"slug": "live/mychan"},
            headers={"X-Edge-Proxy-Auth": "edge-secret"},
        )
        assert resp.status_code == 404
        assert resp.json() == {"detail": "Not Found"}

    def test_the_same_request_without_the_edge_stamp_is_served(
        self, client, mock_conn, monkeypatch
    ):
        """A hook (or a direct origin caller holding the hook secret) gets
        through: the edge guard must not be the thing that stops it."""
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "edge_proxy_auth", "edge-secret")
        resp = client.post(
            self.URL, data={"slug": "live/mychan"},
            headers={"X-Hook-Secret": SECRET},
        )
        assert resp.status_code == 200


class TestAccessLogRedaction:
    def test_the_secret_query_value_is_redacted(self):
        assert redact_url("/api/internal/mediamtx/auth?secret=abc123&x=1") == (
            "/api/internal/mediamtx/auth?secret=[redacted]&x=1"
        )

    def test_a_secret_with_no_query_is_untouched(self):
        assert redact_url("/billing/payouts") == "/billing/payouts"

    def test_the_uvicorn_access_record_is_rewritten(self):
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("203.0.113.9:1", "POST", f"/api/internal/mediamtx/auth?secret={SECRET}", "1.1", 200),
            None,
        )
        AccessLogRedactionFilter().filter(record)
        rendered = record.getMessage()
        assert SECRET not in rendered
        assert "secret=[redacted]" in rendered
        assert "203.0.113.9:1" in rendered and "200" in rendered

    def test_other_loggers_are_left_alone(self):
        record = logging.LogRecord(
            "app.upload", logging.INFO, __file__, 1, "uploaded %s", ("file.mp4",), None
        )
        AccessLogRedactionFilter().filter(record)
        assert record.getMessage() == "uploaded file.mp4"
