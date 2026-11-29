"""Bounded waits and sanitised errors on the Posta integration path.

Two properties are proved here, both of which are about *not* trusting a remote
service:

1. Every call to Posta has a finite connect budget and a finite per-attempt
   deadline, retries are still bounded, and a hung peer cannot make a send hang.
2. Error text that leaves the process (SendResult, health detail, admin status)
   never carries internal hostnames, IPs, URLs, addresses or credentials, while
   still keeping the parts an operator needs: status codes and the failing
   operation.

The SMTP dial itself happens inside Posta's Go worker (no timeout, and not
configurable in 0.20.1 — see docs/posta/smtp.md). These tests bound *our* side
of the boundary; they do not pretend to fix the upstream gap.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from app.mail import service as mail_service
from app.mail.client import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_READ_TIMEOUT_SECONDS,
    PostaClient,
)
from app.mail.security import redact_secrets, sanitize_error_detail
from app.mail.types import MailDeliveryError


def _client(**kwargs) -> PostaClient:
    kwargs.setdefault("base_url", "https://posta.internal.example")
    kwargs.setdefault("api_key", "posta_test_key")
    kwargs.setdefault("max_attempts", 1)
    return PostaClient(**kwargs)


class TestTimeoutConfiguration:
    def test_defaults_are_finite_and_sane(self):
        client = _client()
        assert client.connect_timeout_seconds == DEFAULT_CONNECT_TIMEOUT_SECONDS
        assert client.timeout_seconds == DEFAULT_READ_TIMEOUT_SECONDS
        assert client.request_deadline_seconds == pytest.approx(
            DEFAULT_CONNECT_TIMEOUT_SECONDS + DEFAULT_READ_TIMEOUT_SECONDS
        )
        assert 1 <= client.connect_timeout_seconds <= 10

    def test_timeout_is_per_phase_not_a_single_float(self):
        client = _client(timeout_seconds=7.0, connect_timeout_seconds=3.0)
        timeout = client._timeout()
        assert isinstance(timeout, httpx.Timeout)
        assert timeout.connect == 3.0
        assert timeout.read == 7.0
        assert timeout.write == 7.0
        # Waiting for a connection slot must not be the new unbounded wait.
        assert timeout.pool == 3.0

    @pytest.mark.parametrize("bad", [0, -1, -0.5])
    def test_non_positive_connect_timeout_falls_back_instead_of_disabling(self, bad):
        """0 must never mean "wait forever" — that is the bug being fixed."""
        client = _client(connect_timeout_seconds=bad)
        assert client.connect_timeout_seconds == DEFAULT_CONNECT_TIMEOUT_SECONDS
        assert client._timeout().connect > 0

    @pytest.mark.parametrize("bad", ["", None, "abc"])
    def test_unparseable_timeout_falls_back(self, bad):
        client = _client(connect_timeout_seconds=bad)  # type: ignore[arg-type]
        assert client.connect_timeout_seconds == DEFAULT_CONNECT_TIMEOUT_SECONDS

    def test_deadline_derives_from_connect_plus_read_when_unset(self):
        client = _client(connect_timeout_seconds=2.0, timeout_seconds=3.0)
        assert client.request_deadline_seconds == pytest.approx(5.0)

    def test_explicit_deadline_wins(self):
        client = _client(request_deadline_seconds=1.5)
        assert client.request_deadline_seconds == 1.5

    def test_max_attempts_is_at_least_one(self):
        assert _client(max_attempts=0).max_attempts == 1


class TestBoundedWaiting:
    def test_hanging_transport_is_cut_off_by_the_attempt_deadline(self):
        """A peer that accepts the connection and never answers must not hang."""

        class _Blackhole(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):  # pragma: no cover - hangs
                await asyncio.sleep(30)
                raise AssertionError("should have been cancelled by the deadline")

        client = _client(
            connect_timeout_seconds=0.2,
            timeout_seconds=0.2,
            request_deadline_seconds=0.4,
            transport=_Blackhole(),
        )

        started = time.monotonic()
        with pytest.raises(MailDeliveryError) as excinfo:
            asyncio.run(client.send(
                from_address="notifications@torrentcdn.store",
                to=("customer@example.com",),
                subject="timeout",
                html="<p>x</p>",
            ))
        elapsed = time.monotonic() - started

        assert excinfo.value.retryable is True
        assert elapsed < 3.0, f"attempt was not bounded (took {elapsed:.2f}s)"

    def test_retries_stay_bounded_and_counted(self, monkeypatch):
        attempts: list[int] = []

        class _AlwaysFails(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                attempts.append(1)
                raise httpx.ConnectError("connection refused", request=request)

        client = _client(max_attempts=3, transport=_AlwaysFails())
        monkeypatch.setattr(PostaClient, "_sleep", staticmethod(lambda *a, **k: asyncio.sleep(0)))

        with pytest.raises(MailDeliveryError) as excinfo:
            asyncio.run(client.send(
                from_address="notifications@torrentcdn.store",
                to=("customer@example.com",),
                subject="retry",
                html="<p>x</p>",
            ))

        assert len(attempts) == 3, "attempt count must equal max_attempts"
        assert excinfo.value.retryable is True
        assert "3 attempt(s)" in str(excinfo.value)

    def test_connect_timeout_is_a_retryable_delivery_error(self):
        class _Slow(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                await asyncio.sleep(0.3)
                raise httpx.ConnectTimeout("connect timed out", request=request)

        client = _client(
            connect_timeout_seconds=0.05,
            timeout_seconds=0.05,
            request_deadline_seconds=0.2,
            transport=_Slow(),
        )
        started = time.monotonic()
        with pytest.raises(MailDeliveryError) as excinfo:
            asyncio.run(client.send(
                from_address="notifications@torrentcdn.store",
                to=("customer@example.com",),
                subject="timeout",
                html="<p>x</p>",
            ))
        assert time.monotonic() - started < 3.0
        assert excinfo.value.retryable is True

    def test_health_probe_is_bounded_and_never_raises(self):
        class _Blackhole(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):  # pragma: no cover - hangs
                await asyncio.sleep(30)
                raise AssertionError("unreachable")

        client = _client(
            connect_timeout_seconds=0.2,
            timeout_seconds=0.2,
            request_deadline_seconds=0.4,
            transport=_Blackhole(),
        )
        started = time.monotonic()
        reachable, detail = asyncio.run(client.health())
        elapsed = time.monotonic() - started

        assert reachable is False
        assert elapsed < 3.0
        assert "@" not in detail

    def test_service_passes_the_bounds_to_the_client(self, monkeypatch):
        monkeypatch.setenv("POSTA_BASE_URL", "https://posta.internal.example")
        monkeypatch.setenv("POSTA_API_KEY", "posta_test_key")
        monkeypatch.setenv("POSTA_CONNECT_TIMEOUT_SECONDS", "2")
        monkeypatch.setenv("POSTA_TIMEOUT_SECONDS", "6")
        mail_service.reset_email_service()

        client = mail_service.get_email_service()._posta_client()
        assert client.connect_timeout_seconds == 2.0
        assert client.timeout_seconds == 6.0
        assert client.request_deadline_seconds == pytest.approx(8.0)

    def test_invalid_config_values_cannot_disable_the_bound(self, monkeypatch):
        monkeypatch.setenv("POSTA_BASE_URL", "https://posta.internal.example")
        monkeypatch.setenv("POSTA_API_KEY", "posta_test_key")
        monkeypatch.setenv("POSTA_CONNECT_TIMEOUT_SECONDS", "0")
        monkeypatch.setenv("POSTA_TIMEOUT_SECONDS", "not-a-number")
        mail_service.reset_email_service()

        config = mail_service.MailConfiguration()
        assert config.connect_timeout_seconds > 0
        assert config.timeout_seconds > 0
        assert config.request_deadline_seconds > 0


class TestErrorSanitization:
    def test_internal_host_is_removed_from_a_dial_error(self):
        detail = sanitize_error_detail(
            "SMTP dial failed: dial tcp: lookup posta-db.posta-internal on 127.0.0.11:53: no such host"
        )
        assert "posta-db" not in detail
        assert "127.0.0.11" not in detail
        # The diagnosis survives.
        assert "SMTP dial failed" in detail
        assert "no such host" in detail

    def test_ip_and_port_are_removed(self):
        detail = sanitize_error_detail("dial tcp 10.0.3.7:1026: i/o timeout")
        assert "10.0.3.7" not in detail
        assert "i/o timeout" in detail

    def test_urls_are_removed(self):
        detail = sanitize_error_detail(
            "All connection attempts failed to https://posta.torrentcdn.store/api/v1/emails/send"
        )
        assert "torrentcdn.store" not in detail
        assert "<url>" in detail

    def test_credentials_are_removed_everywhere(self):
        # Built at runtime so the repository contains no key-shaped literal for
        # a scanner to have to whitelist.
        fake_key = "psk_" + "4b3efc96" + "aabbccddeeff0011223"
        raw = f"auth failed for password=SuperSecret123! using key {fake_key}"
        detail = sanitize_error_detail(raw)
        log = redact_secrets(raw)
        for text in (detail, log):
            assert "SuperSecret123" not in text
            assert fake_key not in text
            assert "4b3efc96" not in text
        # Logs keep more context than the response, but never the secret.
        assert "auth failed" in log

    def test_bearer_token_is_removed(self):
        detail = sanitize_error_detail("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.a.b")
        assert "eyJhbGciOiJIUzI1NiJ9" not in detail
        assert "Authorization" in detail

    def test_actionable_parts_are_preserved(self):
        for raw, keep in [
            ("Posta returned 503 after 3 attempt(s)", "503"),
            ("Posta rejected the request (422): bad recipient", "422"),
            ("SMTP dial failed: the connection was refused", "connection was refused"),
            ("duplicate key value violates unique constraint users_email_key", "unique constraint"),
        ]:
            assert keep in sanitize_error_detail(raw)

    def test_message_ids_are_preserved_for_tracing(self):
        raw = "send failed for 8d3960d7-fd8b-403b-a2b2-d85fc680022a via relay"
        assert "8d3960d7-fd8b-403b-a2b2-d85fc680022a" in sanitize_error_detail(raw)

    def test_detail_is_length_limited(self):
        assert len(sanitize_error_detail("x" * 1000, limit=50)) <= 50

    def test_empty_and_none_are_safe(self):
        assert sanitize_error_detail(None) == ""
        assert sanitize_error_detail("") == ""
        assert redact_secrets(None) == ""


class TestSanitizedSurfaces:
    @pytest.mark.asyncio
    async def test_send_result_error_is_sanitized(self, monkeypatch):
        monkeypatch.setenv("POSTA_BASE_URL", "https://posta.internal.example")
        monkeypatch.setenv("POSTA_API_KEY", "posta_test_key")
        mail_service.reset_email_service()
        svc = mail_service.get_email_service()

        async def boom(_message):
            raise mail_service.MailDeliveryError(
                "Posta unreachable after 3 attempt(s): dial tcp 10.0.3.7:1026 refused",
                retryable=True,
            )

        svc._send_via_posta = boom  # type: ignore[assignment]

        from app.mail.types import EmailMessage

        result = await svc.send(
            EmailMessage(
                to=("customer@example.com",),
                subject="s",
                html="<p>x</p>",
                text="x",
                category="system",
            )
        )
        assert result.ok is False
        assert result.error is not None
        assert "10.0.3.7" not in result.error
        assert "refused" in result.error

    @pytest.mark.asyncio
    async def test_health_detail_is_sanitized(self, monkeypatch):
        monkeypatch.setenv("POSTA_BASE_URL", "https://posta.internal.example")
        monkeypatch.setenv("POSTA_API_KEY", "posta_test_key")
        mail_service.reset_email_service()
        svc = mail_service.get_email_service()

        async def bad_health():
            return False, "Posta unreachable: dial tcp 10.0.3.7:9000 refused"

        class _Client:
            async def health(self):
                return await bad_health()

        svc._posta_client = lambda: _Client()  # type: ignore[assignment]
        report = await svc.health_check()
        assert report.reachable is False
        assert "10.0.3.7" not in (report.detail or "")


class TestPublicHealthSurface:
    def test_public_health_endpoint_does_not_leak_topology(self, monkeypatch):
        """`/api/internal/mail/health` is unauthenticated — it must not name hosts."""
        from fastapi import FastAPI
        from starlette.testclient import TestClient

        from app.routes import mail as mail_routes

        monkeypatch.setenv("POSTA_BASE_URL", "https://posta.internal.example")
        monkeypatch.setenv("POSTA_API_KEY", "posta_test_key")
        mail_service.reset_email_service()

        async def fake_health(_self):
            return mail_service.HealthReport(
                provider="posta",
                configured=True,
                reachable=False,
                detail="Posta unreachable: dial tcp 10.0.3.7:9000 -> posta.torrentcdn.store refused",
            )

        monkeypatch.setattr(mail_service.EmailService, "health_check", fake_health)

        app = FastAPI()
        app.include_router(mail_routes.router)
        body = TestClient(app).get("/api/internal/mail/health").json()

        assert body["status"] == "degraded"
        assert "10.0.3.7" not in body["detail"]
        assert "torrentcdn.store" not in body["detail"]
        assert "refused" in body["detail"]
