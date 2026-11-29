"""Inbound mail processing.

Posta receives mail (SMTP listener or an upstream MX POSTing to its ingestion
webhook), stores it, and fans out an ``email.inbound`` webhook. This module turns
that event into something TorrentCDN can act on, without ever trusting the
payload:

1. parse and type-check the envelope,
2. reject recipients outside our verified mailboxes,
3. sanitize the HTML body and cap text/attachment sizes,
4. derive the mailbox category (support/billing/security/...),
5. hand it to the caller to record.

Deliberately no ticket table: per the integration contract, TorrentCDN must not
grow a second ticketing system. The record of an inbound conversation lives in
Posta (bodies, threads, attachments, retries) and the backend keeps only an
in-app notification pointing at it. If a real support inbox is ever needed, this
module is the single place that changes.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .metrics import METRICS
from .security import check_attachment_budget, html_to_text, sanitize_html
from .service import mailbox_for_address
from .types import EmailCategory, MailValidationError

logger = logging.getLogger(__name__)

# Only addresses on the verified domain are accepted. Anything else means the
# event is either misrouted or spoofed at the ingestion boundary.
ACCEPTED_DOMAIN = "torrentcdn.store"
ACCEPTED_MAILBOXES = {"support", "hello", "billing", "security", "partnerships", "abuse"}

INBOUND_EVENT = "email.inbound"


@dataclass(frozen=True)
class InboundMessage:
    """A validated inbound message, safe to log and record."""

    inbound_id: str
    sender: str
    recipients: tuple[str, ...]
    subject: str
    category: EmailCategory
    mailbox: str
    text_preview: str
    html_body: str
    attachment_count: int
    spam_score: float | None = None
    message_id: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)

    def summary(self) -> str:
        preview = self.text_preview[:160] + ("…" if len(self.text_preview) > 160 else "")
        return f"{self.sender} → {self.mailbox}@ ({self.category}): {self.subject or '(no subject)'} — {preview}"


def _require_str(value: Any, field_name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise MailValidationError(f"{field_name} must be a string")
    if not allow_empty and not value.strip():
        raise MailValidationError(f"{field_name} is empty")
    if "\r" in value or "\n" in value:
        raise MailValidationError(f"{field_name} contains a line break")
    return value.strip()


def parse_inbound_event(
    payload: Mapping[str, Any],
    *,
    max_attachments: int = 10,
    max_text_chars: int = 8000,
) -> InboundMessage:
    """Validate an ``email.inbound`` webhook payload.

    Raises :class:`MailValidationError` for anything that does not match the
    documented Posta shape — the caller maps that to 400, never 500, so a
    malformed payload cannot be retried forever by Posta's webhook retries.
    """
    if not isinstance(payload, Mapping):
        raise MailValidationError("payload must be an object")

    event = payload.get("event")
    if event != INBOUND_EVENT:
        raise MailValidationError(f"unsupported event type: {event!r}")

    inbound_id = _require_str(payload.get("inbound_id") or payload.get("email_id"), "inbound_id")
    sender = _require_str(payload.get("from"), "from")

    raw_recipients = payload.get("to")
    if isinstance(raw_recipients, str):
        raw_recipients = [raw_recipients]
    if not isinstance(raw_recipients, list) or not raw_recipients:
        raise MailValidationError("to must be a non-empty list")

    recipients: list[str] = []
    for raw in raw_recipients:
        address = _require_str(raw, "to[]")
        local = address.split("@", 1)[0].lower() if "@" in address else ""
        domain = address.split("@", 1)[1].lower() if "@" in address else ""
        if domain != ACCEPTED_DOMAIN:
            raise MailValidationError(f"recipient domain is not accepted: {domain!r}")
        if local not in ACCEPTED_MAILBOXES:
            raise MailValidationError(f"recipient mailbox is not accepted: {local!r}")
        recipients.append(address)

    subject = payload.get("subject")
    subject = subject.strip() if isinstance(subject, str) else ""
    subject = subject.replace("\r", " ").replace("\n", " ")[:255]

    html_body = payload.get("html_body") or payload.get("html") or ""
    if not isinstance(html_body, str):
        raise MailValidationError("html_body must be a string")
    text_body = payload.get("text_body") or payload.get("text") or ""
    if not isinstance(text_body, str):
        raise MailValidationError("text_body must be a string")

    attachments = payload.get("attachments") or []
    if not isinstance(attachments, list):
        raise MailValidationError("attachments must be a list")
    if not all(isinstance(a, Mapping) for a in attachments):
        raise MailValidationError("attachments entries must be objects")
    check_attachment_budget(
        attachments, max_count=max_attachments, max_total_bytes=25 * 1024 * 1024
    )

    html_safe = sanitize_html(html_body)
    preview = (text_body or html_to_text(html_safe))[:max_text_chars].strip()

    spam_score: float | None = None
    raw_score = payload.get("spam_score")
    if isinstance(raw_score, (int, float)):
        spam_score = float(raw_score)

    headers = payload.get("headers") or {}
    if not isinstance(headers, Mapping):
        headers = {}
    # Coerce to strings and drop control characters — headers are logged.
    clean_headers = {
        str(k)[:64]: str(v).replace("\r", " ").replace("\n", " ")[:256]
        for k, v in list(headers.items())[:40]
    }

    local, category = mailbox_for_address(recipients[0])
    message_id = payload.get("message_id")
    return InboundMessage(
        inbound_id=inbound_id,
        sender=sender,
        recipients=tuple(recipients),
        subject=subject,
        category=category,
        mailbox=local,
        text_preview=preview,
        html_body=html_safe,
        attachment_count=len(attachments),
        spam_score=spam_score,
        message_id=message_id.strip() if isinstance(message_id, str) else None,
        headers=clean_headers,
    )


def notification_text(message: InboundMessage) -> str:
    """In-app notification body (the notifications column is TEXT, shown in the
    dashboard's bell menu — keep it one short line)."""
    label = message.mailbox.capitalize()
    subject = message.subject or "(no subject)"
    return f"{label} mail from {message.sender}: {subject}"[:500]


async def record_inbound(message: InboundMessage) -> int:
    """Create an in-app notification for every admin. Best effort.

    Returns the number of notifications written. Never raises: inbound mail is
    already safely stored in Posta, so a database hiccup here must not make
    Posta retry the delivery (which would duplicate notifications).
    """
    try:
        from ..database import get_db_pool

        pool = await get_db_pool()
        async with pool.acquire() as conn:
            admin_ids = await conn.fetch("SELECT id FROM users WHERE is_admin = TRUE")
            if not admin_ids:
                logger.info("Inbound mail recorded (no active admins to notify): %s", message.summary())
                return 0
            await conn.executemany(
                "INSERT INTO notifications (user_id, type, message) VALUES ($1, $2, $3)",
                [(row["id"], f"mail_{message.category}", notification_text(message)) for row in admin_ids],
            )
        return len(admin_ids)
    except Exception as e:
        # Counted, not raised: the mail itself is already in Posta, so the
        # notification is the part that failed.
        METRICS.incr("inbound_rejected")
        logger.warning("Could not record inbound notification (%s): %s", type(e).__name__, e)
        return 0
