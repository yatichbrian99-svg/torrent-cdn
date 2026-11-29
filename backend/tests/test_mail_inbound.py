"""Inbound mail: signature verification, payload validation, webhook route.

Covers cases 8, 9, 10, 11, 13 and 14 of the integration contract. The route is
mounted on a throwaway FastAPI app so the whole module boots without a database,
Redis, or the rest of the backend.
"""

from __future__ import annotations

import json
import time

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.mail.inbound import parse_inbound_event
from app.mail.security import (
    check_attachment_budget,
    compute_posta_signature,
    html_to_text,
    sanitize_html,
    verify_posta_signature,
)
from app.mail.types import MailValidationError
from app.routes import mail as mail_routes

SECRET = "inbound-secret-for-tests-0123456789"


@pytest.fixture(autouse=True)
def _inbound_env(monkeypatch):
    monkeypatch.setenv("POSTA_BASE_URL", "https://posta.internal.example")
    monkeypatch.setenv("POSTA_API_KEY", "posta_test_key")
    monkeypatch.setenv("MAIL_INBOUND_SIGNING_SECRET", SECRET)
    monkeypatch.delenv("POSTA_INBOUND_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("MAIL_INBOUND_ENABLED", "true")
    mail_routes._reset_state_for_tests()
    yield
    mail_routes._reset_state_for_tests()


@pytest.fixture
def api() -> TestClient:
    app = FastAPI()
    app.include_router(mail_routes.router)
    return TestClient(app)


def _payload(**overrides) -> dict:
    payload = {
        "event": "email.inbound",
        "timestamp": "2026-11-14T10:00:00Z",
        "inbound_id": "7d3f9a12-0000-4000-8000-000000000001",
        "from": "customer@example.com",
        "to": ["support@torrentcdn.store"],
        "subject": "Cannot upload a 400MB file",
        "text_body": "The upload stalls at 90%.",
        "html_body": "<p>The upload stalls at <b>90%</b>.</p>",
        "headers": {"Reply-To": "customer@example.com"},
        "attachments": [],
    }
    payload.update(overrides)
    return payload


def _signed(payload: dict, secret: str = SECRET) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload).encode()
    return body, {"X-Posta-Signature": f"sha256={compute_posta_signature(body, secret)}"}


# ── 8. Webhook signature verification ──────────────────────────────────────

class TestSignatureVerification:
    def test_valid_signature_passes(self):
        body = b'{"event":"email.inbound"}'
        assert verify_posta_signature(body, f"sha256={compute_posta_signature(body, SECRET)}", SECRET)

    def test_bare_hex_digest_is_accepted(self):
        body = b"payload"
        assert verify_posta_signature(body, compute_posta_signature(body, SECRET), SECRET)

    def test_tampered_body_fails(self):
        body = b'{"event":"email.inbound"}'
        header = f"sha256={compute_posta_signature(body, SECRET)}"
        assert not verify_posta_signature(body + b" ", header, SECRET)

    def test_wrong_secret_fails(self):
        body = b"payload"
        assert not verify_posta_signature(body, compute_posta_signature(body, "other"), SECRET)

    def test_missing_header_or_secret_fails(self):
        assert not verify_posta_signature(b"x", None, SECRET)
        assert not verify_posta_signature(b"x", "sha256=deadbeef", "")

    def test_stale_timestamp_is_rejected(self):
        body = b"payload"
        header = compute_posta_signature(body, SECRET)
        old = str(time.time() - 3600)
        assert not verify_posta_signature(body, header, SECRET, timestamp=old)
        fresh = str(time.time())
        assert verify_posta_signature(body, header, SECRET, timestamp=fresh)


# ── 9. Inbound message handling ────────────────────────────────────────────

class TestInboundParsing:
    def test_support_mail_maps_to_support_category(self):
        message = parse_inbound_event(_payload())
        assert message.mailbox == "support"
        assert message.category == "support"
        assert message.sender == "customer@example.com"
        assert "stalls" in message.text_preview
        assert message.inbound_id.startswith("7d3f9a12")

    @pytest.mark.parametrize(
        "address,expected",
        [
            ("hello@torrentcdn.store", "system"),
            ("billing@torrentcdn.store", "billing"),
            ("security@torrentcdn.store", "security"),
            ("partnerships@torrentcdn.store", "partnerships"),
            ("abuse@torrentcdn.store", "abuse"),
        ],
    )
    def test_all_six_mailboxes_route(self, address, expected):
        message = parse_inbound_event(_payload(to=[address]))
        assert message.category == expected

    def test_wrong_event_type_is_rejected(self):
        with pytest.raises(MailValidationError):
            parse_inbound_event(_payload(event="email.sent"))

    def test_foreign_domain_is_rejected(self):
        with pytest.raises(MailValidationError):
            parse_inbound_event(_payload(to=["attacker@evil.example"]))

    def test_unknown_mailbox_is_rejected(self):
        with pytest.raises(MailValidationError):
            parse_inbound_event(_payload(to=["ceo@torrentcdn.store"]))

    def test_line_break_in_subject_is_neutralised(self):
        message = parse_inbound_event(_payload(subject="Hi\r\nBcc: evil@example.com"))
        assert "\r" not in message.subject and "\n" not in message.subject

    def test_missing_recipients_is_rejected(self):
        with pytest.raises(MailValidationError):
            parse_inbound_event(_payload(to=[]))


# ── 13. HTML sanitization ──────────────────────────────────────────────────

class TestSanitization:
    def test_script_and_handlers_are_stripped(self):
        dirty = '<p onclick="steal()">Hello<script>alert(1)</script><img src=x onerror=alert(2)></p>'
        clean = sanitize_html(dirty)
        assert "<script" not in clean and "onclick" not in clean and "onerror" not in clean
        assert "<img" not in clean
        assert "Hello" in clean

    def test_iframe_is_dropped_with_content(self):
        assert "evil" not in sanitize_html('<iframe src="https://evil.example">evil</iframe>ok')

    def test_links_are_not_preserved(self):
        # No href survives, so a stored message can never be a click target.
        clean = sanitize_html('<a href="https://evil.example">click</a>')
        assert "href" not in clean and "evil.example" not in clean

    def test_text_content_is_escaped(self):
        # Allowlisted tags survive as markup; text that LOOKS like markup is
        # escaped, so decoded entities cannot re-open a tag.
        clean = sanitize_html("<p>&lt;script&gt;alert(1)&lt;/script&gt; Q&A</p>")
        assert "<script" not in clean
        assert "&lt;script&gt;" in clean
        assert "Q&amp;A" in clean

    def test_unbalanced_tags_are_closed(self):
        clean = sanitize_html("<div><p>unclosed")
        assert clean.count("<div>") == clean.count("</div>")
        assert clean.count("<p>") == clean.count("</p>")

    def test_html_to_text_strips_markup(self):
        assert html_to_text("<p>one</p><p>two</p>") == "one two"


# ── 14. Attachment limits ──────────────────────────────────────────────────

class TestAttachmentLimits:
    def test_oversized_single_attachment_is_rejected(self):
        with pytest.raises(MailValidationError):
            check_attachment_budget([{"filename": "big.bin", "size": 20 * 1024 * 1024}])

    def test_too_many_attachments_is_rejected(self):
        with pytest.raises(MailValidationError):
            check_attachment_budget([{"filename": f"{i}.txt", "size": 10} for i in range(11)])

    def test_total_budget_is_enforced(self):
        with pytest.raises(MailValidationError):
            check_attachment_budget(
                [{"filename": "a.bin", "size": 9 * 1024 * 1024}] * 4,
                max_total_bytes=25 * 1024 * 1024,
            )

    def test_header_injection_in_filename_is_rejected(self):
        with pytest.raises(MailValidationError):
            check_attachment_budget([{"filename": "a\r\nBcc: x@y.com", "size": 1}])

    def test_reasonable_attachments_pass(self):
        assert check_attachment_budget([{"filename": "invoice.pdf", "size": 1234}]) == 1234


# ── 10 & 11. Webhook route: auth failures and rate limiting ────────────────

class TestInboundRoute:
    def test_valid_delivery_is_accepted(self, api):
        body, headers = _signed(_payload())
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        assert response.status_code == 202
        assert response.json()["accepted"] is True
        assert response.json()["mailbox"] == "support"

    def test_legacy_posta_style_secret_name_still_works(self, api, monkeypatch):
        """Backwards compatibility for a deployment that used the Posta-style
        variable name; the dedicated name wins when both are set."""
        monkeypatch.delenv("MAIL_INBOUND_SIGNING_SECRET", raising=False)
        monkeypatch.setenv("POSTA_INBOUND_WEBHOOK_SECRET", SECRET)
        body, headers = _signed(_payload())
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        assert response.status_code == 202

    def test_dedicated_secret_name_takes_precedence(self, api, monkeypatch):
        monkeypatch.setenv("POSTA_INBOUND_WEBHOOK_SECRET", "posta-ingestion-secret")
        body, headers = _signed(_payload(), secret="posta-ingestion-secret")
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        assert response.status_code == 401

    def test_missing_signature_is_rejected(self, api):
        response = api.post("/api/internal/mail/inbound", json=_payload())
        assert response.status_code == 401

    def test_unauthorized_webhook_rejection_is_constant_shape(self, api):
        body = json.dumps(_payload()).encode()
        response = api.post(
            "/api/internal/mail/inbound",
            content=body,
            headers={"X-Posta-Signature": "sha256=" + "0" * 64},
        )
        assert response.status_code == 401
        assert "signature" in response.json()["detail"].lower()

    def test_unset_secret_fails_closed(self, api, monkeypatch):
        monkeypatch.delenv("MAIL_INBOUND_SIGNING_SECRET", raising=False)
        monkeypatch.delenv("POSTA_INBOUND_WEBHOOK_SECRET", raising=False)
        body, headers = _signed(_payload(), secret="")
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        assert response.status_code == 503

    def test_disabled_inbound_is_503(self, api, monkeypatch):
        monkeypatch.setenv("MAIL_INBOUND_ENABLED", "false")
        body, headers = _signed(_payload())
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        assert response.status_code == 503

    def test_malformed_json_is_400_not_500(self, api):
        body = b"{not json"
        headers = {"X-Posta-Signature": f"sha256={compute_posta_signature(body, SECRET)}"}
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        assert response.status_code == 400

    def test_unexpected_payload_is_400(self, api):
        body, headers = _signed(_payload(event="email.sent"))
        response = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        assert response.status_code == 400

    def test_replay_is_idempotent(self, api):
        body, headers = _signed(_payload())
        first = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        second = api.post("/api/internal/mail/inbound", content=body, headers=headers)
        assert first.status_code == 202
        assert second.status_code == 202
        assert second.json()["status"] == "duplicate"

    def test_rate_limit_returns_429(self, api, monkeypatch):
        monkeypatch.setattr(mail_routes, "_INBOUND_RATE_LIMIT", 2)
        statuses = []
        for i in range(3):
            payload = _payload(inbound_id=f"7d3f9a12-0000-4000-8000-00000000000{i}")
            body, headers = _signed(payload)
            statuses.append(api.post("/api/internal/mail/inbound", content=body, headers=headers).status_code)
        assert statuses == [202, 202, 429]

    def test_health_endpoint_never_leaks_credentials(self, api, monkeypatch):
        from app.mail.client import PostaClient

        async def _ok(self):
            return False, "connection refused to posta.internal.example"

        monkeypatch.setattr(PostaClient, "health", _ok)
        body = api.get("/api/internal/mail/health").json()
        assert body["status"] == "degraded"
        assert set(body) == {"status", "provider", "reachable", "detail"}
        assert "posta_test_key" not in json.dumps(body)
