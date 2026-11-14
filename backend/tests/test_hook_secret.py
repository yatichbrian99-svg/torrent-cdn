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

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.log_redaction import AccessLogRedactionFilter, redact_url
from app.routes import live_internal

SECRET = "s3cr3t-hook-value"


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
