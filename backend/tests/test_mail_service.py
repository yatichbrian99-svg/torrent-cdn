"""EmailService / Posta client behaviour.

Covers the integration contract's cases 1-7, 12 and 15. No test here touches a
network: ``httpx.MockTransport`` stands in for Posta, so a send in CI is a
function call, never a delivery.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.mail import EmailMessage, EmailService, MailConfigError, MailConfiguration
from app.mail.client import PostaClient
from app.mail.service import reset_email_service, validate_mail_configuration
from app.mail.templates import TEMPLATES, render
from app.mail.types import MailValidationError, SendResult

POSTA_ENV = {
    "POSTA_BASE_URL": "https://posta.internal.example",
    "POSTA_API_KEY": "posta_test_key",
    "POSTA_WORKSPACE_ID": "7",
}


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def posta_env(monkeypatch):
    for key, value in POSTA_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("MAIL_PROVIDER", "posta")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    reset_email_service()
    yield
    reset_email_service()


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    """Retries must not actually sleep — the suite pins attempt counts instead."""
    async def _sleep(*args, **kwargs):
        return None
    monkeypatch.setattr(PostaClient, "_sleep", staticmethod(_sleep))


def _service(handler, *, max_attempts: int = 3) -> EmailService:
    client = PostaClient(
        POSTA_ENV["POSTA_BASE_URL"],
        POSTA_ENV["POSTA_API_KEY"],
        workspace_id="7",
        max_attempts=max_attempts,
        transport=httpx.MockTransport(handler),
    )
    return EmailService(config=MailConfiguration(), client=client)


def _message(**overrides) -> EmailMessage:
    defaults: dict[str, object] = {
        "to": ("viewer@example.com",),
        "subject": "Hello",
        "html": "<p>Hi</p>",
        "category": "system",
    }
    defaults.update(overrides)
    return EmailMessage(**defaults)


# ── 1. Initialization / provider resolution ────────────────────────────────

class TestInitialization:
    def test_posta_is_selected_when_credentials_are_present(self, posta_env):
        assert MailConfiguration().resolve_provider() == "posta"

    def test_no_provider_when_nothing_is_configured(self, monkeypatch):
        for key in ("POSTA_BASE_URL", "POSTA_API_KEY", "RESEND_API_KEY", "MAIL_PROVIDER"):
            monkeypatch.delenv(key, raising=False)
        assert MailConfiguration().resolve_provider() == "none"

    def test_pinned_posta_without_credentials_degrades_to_none(self, monkeypatch):
        monkeypatch.setenv("MAIL_PROVIDER", "posta")
        monkeypatch.delenv("POSTA_BASE_URL", raising=False)
        monkeypatch.delenv("POSTA_API_KEY", raising=False)
        monkeypatch.delenv("RESEND_API_KEY", raising=False)
        assert MailConfiguration().resolve_provider() == "none"

    def test_send_without_provider_is_skipped_not_raised(self, monkeypatch):
        for key in ("POSTA_BASE_URL", "POSTA_API_KEY", "RESEND_API_KEY", "MAIL_PROVIDER"):
            monkeypatch.delenv(key, raising=False)
        result = _run(EmailService(config=MailConfiguration()).send(_message()))
        assert result.ok is False
        assert result.provider == "none"
        assert "no email provider" in (result.error or "")


# ── 2. API authentication ──────────────────────────────────────────────────

class TestApiAuthentication:
    def test_bearer_key_and_workspace_header_are_sent(self, posta_env):
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update({k.lower(): v for k, v in request.headers.items()})
            seen["path"] = request.url.path
            return httpx.Response(200, json={"id": "abc", "status": "queued"})

        result = _run(_service(handler).send(_message()))
        assert result.ok
        assert seen["authorization"] == "Bearer posta_test_key"
        assert seen["x-posta-workspace-id"] == "7"
        assert seen["path"] == "/api/v1/emails/send"

    def test_missing_key_produces_no_request(self, monkeypatch):
        monkeypatch.setenv("POSTA_BASE_URL", "https://posta.internal.example")
        monkeypatch.setenv("MAIL_PROVIDER", "posta")
        monkeypatch.delenv("POSTA_API_KEY", raising=False)
        monkeypatch.delenv("RESEND_API_KEY", raising=False)

        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
            raise AssertionError("no request may be made without an API key")

        result = _run(_service(handler).send(_message()))
        assert result.ok is False

    def test_401_is_not_retried(self, posta_env):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(401, json={"error": "invalid api key"})

        result = _run(_service(handler).send(_message()))
        assert result.ok is False
        assert result.retryable is False
        assert calls["n"] == 1


# ── 3. Transactional sending ───────────────────────────────────────────────

class TestTransactionalSend:
    def test_send_template_delivers_rendered_body(self, posta_env):
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            captured.update(json.loads(request.content))
            return httpx.Response(202, json={"id": "msg_1", "status": "queued"})

        result = _run(
            _service(handler).send_template(
                "support_acknowledgement",
                to=["user@example.com"],
                variables={"reference": "TC-1042", "subject": "Uploads failing", "name": "Ada"},
            )
        )
        assert result.ok is True
        assert result.message_id == "msg_1"
        assert captured["to"] == ["user@example.com"]
        assert captured["subject"] == "We've got your message"
        assert "TC-1042" in captured["html"]
        assert "notifications@torrentcdn.store" in captured["from"]

    def test_send_transactional_kwargs_path(self, posta_env):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"id": "x", "status": "queued"})

        result = _run(
            _service(handler).send_transactional(
                "system_notification", to="a@example.com", title="Maintenance", body="Tonight"
            )
        )
        assert result.ok is True


# ── 4. Invalid recipient handling ──────────────────────────────────────────

class TestInvalidRecipients:
    @pytest.mark.parametrize(
        "bad",
        ["not-an-address", "a@b", "user@example.com\r\nBcc: evil@example.com", "", "space here@example.com"],
    )
    def test_invalid_addresses_never_reach_the_provider(self, posta_env, bad):
        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
            raise AssertionError("invalid recipient must be rejected before any HTTP call")

        result = _run(_service(handler).send(_message(to=(bad,))))
        assert result.ok is False

    def test_header_injection_in_subject_is_rejected(self, posta_env):
        result = _run(_service(lambda r: httpx.Response(200)).send(_message(subject="Hi\r\nBcc: x@y.com")))
        assert result.ok is False
        assert "control characters" in (result.error or "")

    def test_too_many_recipients_is_rejected(self, posta_env):
        many = tuple(f"user{i}@example.com" for i in range(60))
        result = _run(_service(lambda r: httpx.Response(200)).send(_message(to=many)))
        assert result.ok is False


# ── 5 & 6. Timeout / provider unavailable ──────────────────────────────────

class TestFailureModes:
    def test_timeout_is_retryable_and_bounded(self, posta_env):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            raise httpx.ConnectTimeout("simulated timeout")

        result = _run(_service(handler, max_attempts=3).send(_message()))
        assert result.ok is False
        assert result.retryable is True
        assert calls["n"] == 3

    def test_unavailable_provider_surfaces_as_error_not_exception(self, posta_env):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        result = _run(_service(handler).send(_message()))
        assert result.ok is False
        assert result.retryable is True
        assert "unreachable" in (result.error or "").lower()

    def test_health_check_reports_unreachable(self, posta_env):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        report = _run(_service(handler).health_check())
        assert report.provider == "posta"
        assert report.reachable is False

    def test_health_check_ok(self, posta_env):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/healthz"
            return httpx.Response(200, text="ok")

        report = _run(_service(handler).health_check())
        assert report.reachable is True


# ── 7. Retry behaviour ─────────────────────────────────────────────────────

class TestRetry:
    def test_5xx_is_retried_then_succeeds(self, posta_env):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(503, json={"error": "queue full"})
            return httpx.Response(200, json={"id": "after_retry", "status": "queued"})

        result = _run(_service(handler).send(_message()))
        assert result.ok is True
        assert result.message_id == "after_retry"
        assert calls["n"] == 2

    def test_429_is_retried(self, posta_env):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] < 3:
                return httpx.Response(429, headers={"Retry-After": "0"}, json={})
            return httpx.Response(200, json={"id": "ok"})

        result = _run(_service(handler, max_attempts=3).send(_message()))
        assert result.ok is True
        assert calls["n"] == 3

    def test_exhausted_retries_reports_retryable(self, posta_env):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "boom"})

        result = _run(_service(handler, max_attempts=2).send(_message()))
        assert result.ok is False
        assert result.retryable is True


# ── 12. Template rendering ─────────────────────────────────────────────────

class TestTemplates:
    def test_every_catalogue_template_renders(self):
        samples = {
            "account_verification": {"email": "a@example.com", "verify_url": "https://x.dev/v?t=1"},
            "password_reset": {"email": "a@example.com", "reset_url": "https://x.dev/r?t=1"},
            "security_login_alert": {"email": "a@example.com", "when": "today", "ip": "203.0.113.9"},
            "support_acknowledgement": {"reference": "TC-1", "subject": "help"},
            "billing_notification": {"email": "a@example.com", "plan": "Pro", "amount": "KES 4,000"},
            "infrastructure_alert": {"title": "Redis down", "service": "redis", "severity": "critical"},
            "partnership_contact": {"name": "Ada", "email": "ada@example.com", "message": "hi"},
            "abuse_report_acknowledgement": {"reference": "AB-1", "target": "file/123"},
            "system_notification": {"title": "Notice", "body": "Body"},
        }
        assert set(samples) == set(TEMPLATES)
        for name, variables in samples.items():
            subject, html, text = render(name, variables)
            assert subject and html.startswith("<!DOCTYPE html>") and text.strip()

    def test_values_are_html_escaped(self):
        _, html, _ = render(
            "support_acknowledgement",
            {"reference": "<script>alert(1)</script>", "subject": "x", "name": "<b>Ada</b>"},
        )
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_javascript_url_is_refused(self):
        with pytest.raises(MailValidationError):
            render(
                "account_verification",
                {"email": "a@example.com", "verify_url": "javascript:alert(1)"},
            )

    def test_unknown_template_raises(self):
        with pytest.raises(MailValidationError):
            render("does_not_exist", {})

    def test_send_template_with_missing_variable_fails_softly(self, posta_env):
        result = _run(_service(lambda r: httpx.Response(200)).send_template("account_verification", to=["a@example.com"]))
        assert result.ok is False
        assert "missing template variable" in (result.error or "")


# ── 15. Secret / config validation ─────────────────────────────────────────

class TestConfigValidation:
    def test_production_rejects_pinned_posta_without_credentials(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("MAIL_PROVIDER", "posta")
        monkeypatch.delenv("POSTA_BASE_URL", raising=False)
        monkeypatch.delenv("POSTA_API_KEY", raising=False)
        with pytest.raises(MailConfigError):
            validate_mail_configuration()

    def test_development_only_warns(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        monkeypatch.setenv("MAIL_PROVIDER", "posta")
        monkeypatch.delenv("POSTA_BASE_URL", raising=False)
        monkeypatch.delenv("POSTA_API_KEY", raising=False)
        validate_mail_configuration()  # must not raise

    def test_invalid_provider_name_is_rejected_everywhere(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        monkeypatch.setenv("MAIL_PROVIDER", "mailgun")
        with pytest.raises(MailConfigError):
            validate_mail_configuration()

    def test_plain_http_to_a_public_host_is_rejected_in_production(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("MAIL_PROVIDER", "posta")
        monkeypatch.setenv("POSTA_BASE_URL", "http://posta.example.com")
        monkeypatch.setenv("POSTA_API_KEY", "posta_key")
        with pytest.raises(MailConfigError):
            validate_mail_configuration()

    def test_http_to_a_private_compose_host_is_allowed(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("MAIL_PROVIDER", "posta")
        monkeypatch.setenv("POSTA_BASE_URL", "http://posta:9000")
        monkeypatch.setenv("POSTA_API_KEY", "posta_key")
        validate_mail_configuration()


def test_send_result_skipped_helper():
    result = SendResult.skipped("nope")
    assert result.ok is False and result.provider == "none" and result.as_dict()["error"] == "nope"
