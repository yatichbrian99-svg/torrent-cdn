"""Mail observability: counters exist, move for the right reasons, and never
carry content.

The point of these tests is not that a dict increments, it is that the
distinctions the operator needs are preserved: an accepted send is not a failed
one, a rejected webhook is not a processed one, and a duplicate is not a
rejection.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.mail import service as mail_service
from app.mail.metrics import COUNTERS, METRICS
from app.mail.security import compute_posta_signature
from app.mail.types import EmailMessage
from app.routes import mail as mail_routes

SECRET = "metrics-test-secret-0123456789abcdef"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    METRICS.reset()
    mail_routes._reset_state_for_tests()
    monkeypatch.setenv("POSTA_BASE_URL", "https://posta.internal.example")
    monkeypatch.setenv("POSTA_API_KEY", "posta_test_key")
    monkeypatch.setenv("MAIL_INBOUND_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("MAIL_INBOUND_ENABLED", "true")
    monkeypatch.delenv("POSTA_INBOUND_WEBHOOK_SECRET", raising=False)
    mail_service.reset_email_service()
    yield
    METRICS.reset()
    mail_routes._reset_state_for_tests()
    mail_service.reset_email_service()


@pytest.fixture
def api() -> TestClient:
    app = FastAPI()
    app.include_router(mail_routes.router)
    return TestClient(app)


def _message() -> EmailMessage:
    return EmailMessage(
        to=("customer@example.com",),
        subject="Metrics test",
        html="<p>hello</p>",
        text="hello",
        category="system",
    )


def _signed(payload: dict, *, secret: str = SECRET) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload).encode()
    sig = compute_posta_signature(body, secret)
    return body, {"X-Posta-Signature": f"sha256={sig}", "Content-Type": "application/json"}


def _payload(**overrides) -> dict:
    payload = {
        "event": "email.inbound",
        "timestamp": "2026-11-14T10:00:00Z",
        "inbound_id": "7d3f9a12-0000-4000-8000-000000009999",
        "from": "customer@example.com",
        "to": ["support@torrentcdn.store"],
        "subject": "Metrics",
        "text_body": "hello",
    }
    payload.update(overrides)
    return payload


class TestCounters:
    def test_snapshot_includes_every_counter_at_zero(self):
        snapshot = METRICS.snapshot()
        assert set(snapshot) == set(COUNTERS)
        assert all(value == 0 for value in snapshot.values())

    def test_unknown_counter_is_a_programming_error(self):
        with pytest.raises(KeyError):
            METRICS.incr("not_a_counter")

    def test_counters_are_monotonic(self):
        METRICS.incr("send_accepted")
        METRICS.incr("send_accepted", 2)
        assert METRICS.snapshot()["send_accepted"] == 3

    def test_counters_carry_no_content(self):
        """A counter is a number; nothing about a recipient may leak into it."""
        snapshot = METRICS.snapshot()
        assert all(isinstance(v, int) for v in snapshot.values())
        assert not any("@" in name for name in snapshot)


class TestOutboundCounters:
    @pytest.mark.asyncio
    async def test_unconfigured_provider_counts_skipped_not_failed(self, monkeypatch):
        monkeypatch.setenv("MAIL_PROVIDER", "none")
        mail_service.reset_email_service()

        result = await mail_service.get_email_service().send(_message())

        snapshot = METRICS.snapshot()
        assert result.ok is False
        assert snapshot["send_skipped"] == 1
        assert snapshot["send_attempted"] == 0
        assert snapshot["send_failed"] == 0

    @pytest.mark.asyncio
    async def test_validation_failure_counts_failed(self):
        bad = EmailMessage(
            to=("not-an-address",),
            subject="x",
            html="<p>x</p>",
            text="x",
            category="system",
        )
        result = await mail_service.get_email_service().send(bad)
        assert result.ok is False
        assert METRICS.snapshot()["send_failed"] == 1

    @pytest.mark.asyncio
    async def test_provider_failure_counts_attempted_and_failed(self):
        svc = mail_service.get_email_service()

        async def boom(_message):
            raise mail_service.MailDeliveryError("Posta returned 503", retryable=True)

        svc._send_via_posta = boom  # type: ignore[assignment]
        result = await svc.send(_message())

        snapshot = METRICS.snapshot()
        assert result.ok is False
        assert snapshot["send_attempted"] == 1
        assert snapshot["send_failed"] == 1
        # A retryable transport error is what "Posta unavailable" means.
        assert snapshot["posta_unavailable"] == 1
        assert snapshot["send_accepted"] == 0

    @pytest.mark.asyncio
    async def test_non_retryable_rejection_is_not_counted_as_outage(self):
        svc = mail_service.get_email_service()

        async def reject(_message):
            raise mail_service.MailDeliveryError("Posta rejected (422)", retryable=False)

        svc._send_via_posta = reject  # type: ignore[assignment]
        await svc.send(_message())

        snapshot = METRICS.snapshot()
        assert snapshot["send_failed"] == 1
        assert snapshot["posta_unavailable"] == 0


class TestWebhookCounters:
    def test_accepted_webhook_counts_received_and_processed(self, api):
        body, headers = _signed(_payload())
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)

        snapshot = METRICS.snapshot()
        assert response.status_code == 202
        assert snapshot["webhook_received"] == 1
        assert snapshot["inbound_processed"] == 1
        assert snapshot["webhook_rejected"] == 0

    def test_bad_signature_counts_received_and_rejected(self, api):
        body, headers = _signed(_payload(), secret="wrong-secret")
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)

        snapshot = METRICS.snapshot()
        assert response.status_code == 401
        assert snapshot["webhook_received"] == 1
        assert snapshot["webhook_rejected"] == 1
        assert snapshot["inbound_processed"] == 0

    def test_malformed_payload_counts_rejected(self, api):
        body, headers = _signed(_payload(to=["someone@evil.example"]))
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)

        snapshot = METRICS.snapshot()
        assert response.status_code == 400
        assert snapshot["webhook_rejected"] == 1

    def test_duplicate_is_counted_separately_from_rejection(self, api):
        body, headers = _signed(_payload())
        api.post("/api/internal/mail/inbound", content=body, headers=headers)
        second = api.post("/api/internal/mail/inbound", content=body, headers=headers)

        snapshot = METRICS.snapshot()
        assert second.status_code == 202
        assert snapshot["webhook_duplicate"] == 1
        assert snapshot["webhook_rejected"] == 0
        # The duplicate did not create a second notification.
        assert snapshot["inbound_processed"] == 1

    def test_unconfigured_secret_counts_rejected(self, api, monkeypatch):
        monkeypatch.delenv("MAIL_INBOUND_SIGNING_SECRET", raising=False)
        body, headers = _signed(_payload())
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)

        snapshot = METRICS.snapshot()
        assert response.status_code == 503
        assert snapshot["webhook_rejected"] == 1
        assert snapshot["webhook_received"] == 0
