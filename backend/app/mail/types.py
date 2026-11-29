"""Shared types for the TorrentCDN mail subsystem.

Deliberately dependency-free (dataclasses + stdlib) so the abstraction can be
imported from a request handler, a background task or a test without pulling in
httpx or a provider SDK.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

# Where a message came from. Used for routing, logging and rate-limit buckets;
# it is NOT a Posta concept, so it never reaches the provider payload.
EmailCategory = Literal[
    "account_verification",
    "password_reset",
    "security",
    "support",
    "billing",
    "infrastructure",
    "partnerships",
    "abuse",
    "system",
]

ProviderName = Literal["posta", "resend", "none"]


class MailError(Exception):
    """Base class for every failure the mail layer raises."""


class MailConfigError(MailError):
    """The mail subsystem is misconfigured (missing/invalid settings).

    Raised at startup or on first use in production so a broken deployment
    fails loudly instead of silently dropping password-reset mail.
    """


class MailValidationError(MailError):
    """A message was rejected before it reached a provider.

    Never retried: the payload itself is the problem (bad address, CRLF in a
    header, oversized attachment), so a retry would fail identically.
    """


class MailDeliveryError(MailError):
    """A provider refused or could not accept the message.

    ``retryable`` distinguishes "the network/queue was unavailable" (retry) from
    "the provider rejected this payload" (do not retry) — the distinction the
    caller needs to decide between a backoff and an operator alert.
    """

    def __init__(self, message: str, *, retryable: bool = False, status_code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


@dataclass(frozen=True)
class EmailMessage:
    """A provider-neutral outbound message.

    ``html`` and ``text`` are built by TorrentCDN (see ``mail.templates``), never
    passed through from a customer, so the body is trusted markup. Inbound mail
    is a separate path with its own sanitizer.
    """

    to: tuple[str, ...]
    subject: str
    html: str
    text: str | None = None
    from_address: str | None = None
    reply_to: str | None = None
    category: EmailCategory = "system"
    headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Tolerate a single address string at construction time; providers want
        # a list and the caller should not have to remember that.
        if isinstance(self.to, str):  # type: ignore[unreachable]
            object.__setattr__(self, "to", (self.to,))


@dataclass(frozen=True)
class SendResult:
    """Outcome of one send attempt.

    ``ok`` is the only field callers should branch on; the rest exists for
    logging and the admin health view. A failed send is not an exception here —
    email must never break the request that triggered it — but it is always
    visible in the result and in the log line the service writes.
    """

    ok: bool
    provider: ProviderName
    message_id: str | None = None
    status: str | None = None
    error: str | None = None
    retryable: bool = False

    @classmethod
    def skipped(cls, reason: str) -> SendResult:
        return cls(ok=False, provider="none", error=reason)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "provider": self.provider,
            "message_id": self.message_id,
            "status": self.status,
            "error": self.error,
            "retryable": self.retryable,
        }


@dataclass(frozen=True)
class HealthReport:
    """Result of ``EmailService.health_check()``.

    ``reachable`` is None when the provider could not be probed at all (not
    configured), which is distinct from a probe that failed.
    """

    provider: ProviderName
    configured: bool
    reachable: bool | None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "configured": self.configured,
            "reachable": self.reachable,
            "detail": self.detail,
        }
