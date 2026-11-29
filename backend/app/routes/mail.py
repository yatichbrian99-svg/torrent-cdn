"""Mail infrastructure routes: Posta inbound webhook and mail health.

The inbound endpoint is the only new public surface this integration adds, so it
is hardened accordingly:

* authenticated by HMAC-SHA256 over the RAW body (``X-Posta-Signature``),
* replay-guarded by inbound id (Redis, in-process fallback),
* rate limited independently of the global budget,
* closed by default — no secret means 503, never "accept and verify later",
* payload validated strictly; a malformed body is 400 so Posta stops retrying.

It is mounted at ``/api/internal/...`` like the MediaMTX hooks, and the same
rule applies: it is reachable only from the internal network / reverse proxy,
never published directly.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..database import get_redis
from ..mail.inbound import parse_inbound_event, record_inbound
from ..mail.metrics import METRICS
from ..mail.security import ReplayGuard, sanitize_error_detail, verify_posta_signature
from ..mail.service import MailConfiguration
from ..mail.types import MailValidationError
from .admin import require_admin_jwt

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/internal/mail", tags=["mail-internal"])

# Inbound webhook budget. Posta retries failed deliveries with backoff, so this
# only needs to absorb bursts (a mail flood fanned out as webhook deliveries);
# it is deliberately far above normal traffic and still bounds a runaway loop.
_INBOUND_RATE_LIMIT = 120
_INBOUND_RATE_WINDOW_SECONDS = 60

_replay_guard: ReplayGuard | None = None
_inbound_hits: deque[float] = deque()


def _guard() -> ReplayGuard:
    global _replay_guard
    if _replay_guard is None:
        _replay_guard = ReplayGuard(None)
    return _replay_guard


async def _ensure_guard_redis() -> ReplayGuard:
    """Attach Redis to the replay guard once it is available."""
    guard = _guard()
    if guard._redis is None:
        try:
            redis = await get_redis()
            if redis is not None:
                guard._redis = redis
        except Exception as e:  # pragma: no cover - Redis is optional
            logger.warning("Inbound replay guard running in-memory only: %s", e)
    return guard


def _rate_limit() -> None:
    """Per-process sliding window.

    A flood has to be rejected before any JSON/HMAC work is done; the global
    middleware deliberately exempts internal paths, so this route owns its own
    budget.
    """
    now = time.monotonic()
    while _inbound_hits and now - _inbound_hits[0] > _INBOUND_RATE_WINDOW_SECONDS:
        _inbound_hits.popleft()
    if len(_inbound_hits) >= _INBOUND_RATE_LIMIT:
        METRICS.incr("webhook_rate_limited")
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many inbound events")
    _inbound_hits.append(now)


def _reset_state_for_tests() -> None:
    """Test hook: clear the replay guard and the rate-limit window."""
    global _replay_guard
    _replay_guard = None
    _inbound_hits.clear()


@router.post("/inbound", status_code=status.HTTP_202_ACCEPTED)
async def inbound_webhook(request: Request) -> dict[str, object]:
    """Receive an ``email.inbound`` event from Posta.

    Returns 202 on acceptance (Posta treats any 2xx as delivered), 400 on a
    payload that will never succeed, 401 on a signature failure, 503 when the
    endpoint has no shared secret configured.
    """
    config = MailConfiguration()
    secret = config.inbound_webhook_secret

    # Fail closed: an unconfigured endpoint must not accept unauthenticated
    # mail. 503 (not 403) so an operator sees "not ready yet" in Posta's
    # delivery log rather than "forbidden".
    if not config.inbound_enabled:
        METRICS.incr("webhook_rejected")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Inbound mail is disabled")
    if not secret:
        logger.error("MAIL_INBOUND_SIGNING_SECRET is unset — refusing inbound mail")
        METRICS.incr("webhook_rejected")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Inbound webhook secret is not configured",
        )

    _rate_limit()
    METRICS.incr("webhook_received")

    raw_body = await request.body()
    if not raw_body:
        METRICS.incr("webhook_rejected")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty body")

    # Verify over the RAW bytes: re-serialising JSON would change whitespace and
    # break every signature.
    signature = request.headers.get("x-posta-signature")
    timestamp = request.headers.get("x-posta-timestamp")
    if not verify_posta_signature(raw_body, signature, secret, timestamp=timestamp):
        METRICS.incr("webhook_rejected")
        logger.warning(
            "Rejected inbound mail webhook: bad or missing signature (from %s)",
            request.client.host if request.client else "unknown",
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    try:
        payload = json.loads(raw_body)
    except ValueError:
        METRICS.incr("webhook_rejected")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed JSON") from None

    try:
        message = parse_inbound_event(payload)
    except MailValidationError as e:
        # 400, not 5xx: a retry would fail identically and burn Posta's
        # delivery attempts on a payload that is simply wrong for this endpoint.
        logger.warning("Rejected inbound mail payload: %s", e)
        METRICS.incr("webhook_rejected")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from None

    guard = await _ensure_guard_redis()
    if await guard.seen(message.inbound_id):
        # Idempotent by design: Posta retries until a 2xx lands, so a repeat is
        # normal, not an attack.
        logger.info("Duplicate inbound event ignored: %s", message.inbound_id)
        METRICS.incr("webhook_duplicate")
        return {"accepted": True, "status": "duplicate"}

    logger.info("Inbound mail accepted: %s", message.summary())
    if message.spam_score is not None and message.spam_score >= 5.0:
        logger.warning("Inbound mail has high spam score %.1f: %s", message.spam_score, message.inbound_id)

    notified = await record_inbound(message)
    METRICS.incr("inbound_processed")
    return {
        "accepted": True,
        "status": "received",
        "inbound_id": message.inbound_id,
        "mailbox": message.mailbox,
        "notified": notified,
    }


@router.get("/health")
async def mail_health() -> dict[str, object]:
    """Unauthenticated but detail-light health answer.

    Same posture as ``/health`` and ``/api/health/live``: a monitoring probe
    needs a status, not credentials, and nothing here reveals a hostname, a key
    prefix, or a queue depth. Detailed state stays in the admin dashboard.
    """
    from ..mail.service import get_email_service

    report = await get_email_service().health_check()
    healthy = report.configured and report.reachable is not False
    return {
        "status": "healthy" if healthy else "degraded",
        "provider": report.provider,
        "reachable": report.reachable,
        # Publicly reachable, so topology is stripped and the text is capped:
        # a connection error must not name our internal hosts or IPs.
        "detail": sanitize_error_detail(report.detail, limit=120),
    }


# ── admin-only detail ──────────────────────────────────────────────────────

@router.get("/status")
async def mail_status(request: Request, _admin: UUID = Depends(require_admin_jwt)) -> dict[str, object]:
    """Full mail status for the operator dashboard (admin JWT required)."""
    from ..mail.service import MailConfiguration, get_email_service

    config = MailConfiguration()
    service = get_email_service()
    report = await service.health_check()
    return {
        "provider": report.provider,
        "configured": report.configured,
        "reachable": report.reachable,
        "inbound_enabled": config.inbound_enabled,
        "inbound_secret_set": bool(config.inbound_webhook_secret),
        "from_address": config.from_address,
        "posta_configured": config.posta_configured(),
        # Admin-only, but still sanitised: the dashboard is not a debugging
        # console and should not leak the network topology of the mail stack.
        "detail": sanitize_error_detail(report.detail, limit=200),
        # Process-local counters (see app/mail/metrics.py): attempts, accepted,
        # failed, retried, webhook and inbound totals. Zero-cost, no exporter.
        "metrics": METRICS.snapshot(),
    }
