"""TorrentCDN's mail abstraction.

The rest of the application calls this, never Posta directly:

    result = await get_email_service().send_template(
        "password_reset", to=[email], variables={"email": email, "reset_url": url}
    )

Provider choice is configuration, not code: ``MAIL_PROVIDER`` selects Posta or
the legacy Resend path, and an unresolvable configuration yields a service that
reports itself as unconfigured rather than raising on every send. Sending never
raises into a request handler — email failure must not fail a signup — but every
outcome is a :class:`SendResult` and is logged once, at the right severity.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from .client import PostaClient
from .metrics import METRICS
from .security import (
    redact_secrets,
    sanitize_error_detail,
    validate_address,
    validate_recipients,
    validate_subject,
)
from .templates import CATEGORY_MAILBOXES, TEMPLATES, render
from .types import (
    EmailCategory,
    EmailMessage,
    HealthReport,
    MailConfigError,
    MailDeliveryError,
    MailValidationError,
    ProviderName,
    SendResult,
)

logger = logging.getLogger(__name__)

DEFAULT_FROM = "TorrentCDN <notifications@torrentcdn.store>"
_VALID_PROVIDERS = {"", "auto", "posta", "resend", "none"}


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip() or default


class MailConfiguration:
    """Resolved mail settings, read from the environment at call time.

    Read per call (not cached at import) for the same reason
    ``transactional_from_address`` is: an operator can point the app at a new
    Posta instance without a code change, and tests can patch the environment.
    """

    def __init__(self, settings: Any | None = None) -> None:
        self._settings = settings

    def _get(self, attr: str, env: str, default: Any = "") -> Any:
        value = os.getenv(env)
        if value is not None and value.strip() != "":
            return value.strip()
        if self._settings is not None:
            return getattr(self._settings, attr, default)
        return default

    @property
    def provider(self) -> str:
        return str(self._get("mail_provider", "MAIL_PROVIDER", "")).lower()

    @property
    def posta_base_url(self) -> str:
        return str(self._get("posta_base_url", "POSTA_BASE_URL", "")).rstrip("/")

    @property
    def posta_api_key(self) -> str:
        return str(self._get("posta_api_key", "POSTA_API_KEY", ""))

    @property
    def posta_workspace_id(self) -> str:
        return str(self._get("posta_workspace_id", "POSTA_WORKSPACE_ID", ""))

    @property
    def timeout_seconds(self) -> float:
        """Read timeout for one Posta HTTP call (also used for write)."""
        try:
            value = float(self._get("posta_timeout_seconds", "POSTA_TIMEOUT_SECONDS", 10))
        except (TypeError, ValueError):
            return 10.0
        return value if value > 0 else 10.0

    @property
    def connect_timeout_seconds(self) -> float:
        """TCP/TLS connect budget for one Posta call.

        Posta itself dials its SMTP relay without a timeout (upstream gap, see
        docs/posta/smtp.md). We cannot bound that from here, but we can refuse
        to hang on Posta itself: this is the bound that keeps a black-holed
        host from parking a request until the OS gives up.
        """
        try:
            value = float(self._get("posta_connect_timeout_seconds", "POSTA_CONNECT_TIMEOUT_SECONDS", 5))
        except (TypeError, ValueError):
            return 5.0
        return value if value > 0 else 5.0

    @property
    def request_deadline_seconds(self) -> float:
        """Hard ceiling for one attempt, including every phase of it.

        Derived from connect + read when unset, so it can never be infinite, and
        the retry loop therefore has a finite worst case:
        max_attempts * (deadline + backoff).
        """
        try:
            value = float(self._get("posta_request_deadline_seconds", "POSTA_REQUEST_DEADLINE_SECONDS", 0))
        except (TypeError, ValueError):
            value = 0.0
        return value if value > 0 else self.connect_timeout_seconds + self.timeout_seconds

    @property
    def max_attempts(self) -> int:
        try:
            return int(self._get("posta_max_attempts", "POSTA_MAX_ATTEMPTS", 3))
        except (TypeError, ValueError):
            return 3

    @property
    def from_address(self) -> str:
        return str(self._get("mail_from", "MAIL_FROM", DEFAULT_FROM))

    @property
    def reply_to(self) -> str:
        return str(self._get("mail_reply_to", "MAIL_REPLY_TO", ""))

    @property
    def inbound_enabled(self) -> bool:
        raw = str(self._get("mail_inbound_enabled", "MAIL_INBOUND_ENABLED", "true")).lower()
        return raw in {"1", "true", "yes", "on"}

    @property
    def inbound_webhook_secret(self) -> str:
        """Secret Posta signs ITS webhooks to us with.

        Deliberately NOT ``POSTA_INBOUND_WEBHOOK_SECRET``: that name belongs to
        Posta itself (the secret an upstream provider uses to POST mail INTO
        Posta's ingestion endpoint). Using one variable for both would mean the
        same value authenticates two different directions, so the primary name
        here is ``MAIL_INBOUND_SIGNING_SECRET``. The Posta-style name is still
        accepted as a fallback for deployments already configured that way,
        with a warning that the two are different secrets.
        """
        explicit = os.getenv("MAIL_INBOUND_SIGNING_SECRET", "").strip()
        if explicit:
            return explicit
        legacy = os.getenv("POSTA_INBOUND_WEBHOOK_SECRET", "").strip()
        if legacy:
            logger.warning(
                "MAIL_INBOUND_SIGNING_SECRET is unset — falling back to "
                "POSTA_INBOUND_WEBHOOK_SECRET. These are different secrets: this "
                "one signs Posta's webhooks TO us; that one authenticates mail "
                "INGESTION into Posta. Set both explicitly."
            )
        return legacy

    def posta_configured(self) -> bool:
        return bool(self.posta_base_url and self.posta_api_key)

    def resend_configured(self) -> bool:
        return _resend_available()

    def resolve_provider(self) -> ProviderName:
        choice = self.provider
        if choice not in _VALID_PROVIDERS:
            logger.warning("Unknown MAIL_PROVIDER %r — falling back to auto-detection", choice)
            choice = ""
        if choice == "none":
            return "none"
        if choice == "posta":
            return "posta" if self.posta_configured() else "none"
        if choice == "resend":
            return "resend" if self.resend_configured() else "none"
        # auto
        if self.posta_configured():
            return "posta"
        if self.resend_configured():
            return "resend"
        return "none"


def _resend_available() -> bool:
    """Whether the legacy Resend transport can send right now.

    Imported lazily from ``app.email_service`` so this module stays importable
    without the Resend SDK, and so the existing tests that monkeypatch
    ``email_service._get_resend`` keep working: the lookup happens at call time.
    """
    try:
        from .. import email_service as legacy

        return legacy._get_resend() is not None
    except Exception:  # pragma: no cover - import-time safety
        return False


class EmailService:
    """Provider-neutral email sending.

    Four entry points, as the integration contract requires:
    ``send``, ``send_template``, ``send_transactional`` and ``health_check``.
    """

    def __init__(self, *, config: MailConfiguration | None = None, client: PostaClient | None = None) -> None:
        self.config = config or MailConfiguration()
        self._client = client

    # ── provider plumbing ────────────────────────────────────────────────

    def _posta_client(self) -> PostaClient:
        if self._client is not None:
            return self._client
        return PostaClient(
            self.config.posta_base_url,
            self.config.posta_api_key,
            workspace_id=self.config.posta_workspace_id,
            timeout_seconds=self.config.timeout_seconds,
            connect_timeout_seconds=self.config.connect_timeout_seconds,
            request_deadline_seconds=self.config.request_deadline_seconds,
            max_attempts=self.config.max_attempts,
        )

    async def _send_via_posta(self, message: EmailMessage) -> SendResult:
        client = self._posta_client()
        message_id, status = await client.send(
            from_address=message.from_address or self.config.from_address,
            to=message.to,
            subject=message.subject,
            html=message.html,
            text=message.text,
            reply_to=message.reply_to or (self.config.reply_to or None),
            headers=dict(message.headers) if message.headers else None,
        )
        return SendResult(ok=True, provider="posta", message_id=message_id, status=status or "queued")

    async def _send_via_resend(self, message: EmailMessage) -> SendResult:
        """Legacy Resend transport, preserved bit-for-bit.

        The Resend SDK is synchronous, so the call is offloaded to a thread —
        same as every existing call site did before this abstraction existed.
        """
        from .. import email_service as legacy

        client = legacy._get_resend()
        if client is None:
            return SendResult.skipped("resend not configured")

        params = {
            "from": message.from_address or self.config.from_address,
            "to": list(message.to),
            "subject": message.subject,
            "html": message.html,
        }
        if message.text:
            params["text"] = message.text
        if message.reply_to:
            params["reply_to"] = message.reply_to
        await asyncio.to_thread(client.Emails.send, params)
        return SendResult(ok=True, provider="resend", status="accepted")

    # ── public API ───────────────────────────────────────────────────────

    async def send(self, message: EmailMessage) -> SendResult:
        """Send a pre-rendered message through the configured provider."""
        try:
            self._validate(message)
        except MailValidationError as e:
            logger.warning("Rejected outbound email before send: %s", e)
            METRICS.incr("send_failed")
            return SendResult(ok=False, provider="none", error=str(e))

        provider = self.config.resolve_provider()
        if provider == "none":
            self._log_unconfigured(message)
            METRICS.incr("send_skipped")
            return SendResult.skipped("no email provider configured")

        METRICS.incr("send_attempted")

        try:
            result = await (
                self._send_via_posta(message) if provider == "posta" else self._send_via_resend(message)
            )
        except MailDeliveryError as e:
            # Log: full detail minus credentials (restricted audience).
            logger.error(
                "Email delivery failed via %s (category=%s, retryable=%s): %s",
                provider, message.category, e.retryable, redact_secrets(str(e)),
            )
            METRICS.incr("send_failed")
            if e.retryable and provider == "posta":
                # Retryable Posta errors are transport-level: timeout, 429, 5xx.
                METRICS.incr("posta_unavailable")
            # Return: sanitised, because SendResult.error ends up in API
            # responses and operator dashboards, not only in logs.
            return SendResult(
                ok=False,
                provider=provider,
                error=sanitize_error_detail(str(e), limit=300),
                retryable=e.retryable,
            )
        except Exception as e:
            logger.error(
                "Unexpected email failure via %s (category=%s): %s",
                provider, message.category, redact_secrets(f"{type(e).__name__}: {e}"),
            )
            METRICS.incr("send_failed")
            return SendResult(
                ok=False,
                provider=provider,
                error=sanitize_error_detail(f"{type(e).__name__}: {e}", limit=300),
            )

        METRICS.incr("send_accepted")
        logger.info(
            "Email accepted by %s (category=%s, id=%s, status=%s)",
            result.provider, message.category, result.message_id, result.status,
        )
        return result

    async def send_template(
        self,
        name: str,
        *,
        to: list[str] | tuple[str, ...] | str,
        variables: dict[str, object] | None = None,
        from_address: str | None = None,
        reply_to: str | None = None,
    ) -> SendResult:
        """Render a TorrentCDN template and send it."""
        recipients = (to,) if isinstance(to, str) else tuple(to)
        try:
            subject, html, text = render(name, variables or {})
        except MailValidationError as e:
            logger.error("Email template %r failed to render: %s", name, e)
            return SendResult(ok=False, provider="none", error=str(e))
        except KeyError as e:
            # A missing template variable is a programming error, and it must
            # not become an IndexError inside a signup request.
            logger.error("Email template %r is missing variable %s", name, e)
            return SendResult(ok=False, provider="none", error=f"missing template variable: {e}")

        category: EmailCategory = TEMPLATES[name].category
        message = EmailMessage(
            to=recipients,
            subject=subject,
            html=html,
            text=text,
            from_address=from_address,
            reply_to=reply_to,
            category=category,
        )
        return await self.send(message)

    async def send_transactional(self, kind: str, *, to: Any, **variables: object) -> SendResult:
        """Alias for ``send_template`` with the variables passed as kwargs.

        The name exists because "transactional" is the contract the rest of the
        app reasons about; it is the same code path by design, so there is no
        second renderer to keep in sync.
        """
        return await self.send_template(kind, to=to, variables=dict(variables))

    async def health_check(self) -> HealthReport:
        """Report whether mail can currently be sent, and why not."""
        provider = self.config.resolve_provider()
        if provider == "none":
            return HealthReport(
                provider="none",
                configured=False,
                reachable=None,
                detail="no provider configured (set POSTA_BASE_URL/POSTA_API_KEY or RESEND_API_KEY)",
            )
        if provider == "resend":
            # The Resend path is a hosted API with a key; a live probe would
            # send real mail, so "configured" is the honest answer.
            return HealthReport(provider="resend", configured=True, reachable=True, detail="api key present")
        reachable, detail = await self._posta_client().health()
        # Defense in depth: HealthReport.detail is rendered by the admin status
        # endpoint, so it may never carry a hostname or a credential.
        return HealthReport(
            provider="posta",
            configured=True,
            reachable=reachable,
            detail=sanitize_error_detail(detail, limit=160),
        )

    # ── helpers ──────────────────────────────────────────────────────────

    def _validate(self, message: EmailMessage) -> None:
        validate_recipients(message.to)
        validate_subject(message.subject)
        if message.from_address:
            validate_address(message.from_address)
        elif self.config.from_address:
            validate_address(self.config.from_address)
        if message.reply_to:
            validate_address(message.reply_to)
        if not message.html:
            raise MailValidationError("message body is empty")

    def _log_unconfigured(self, message: EmailMessage) -> None:
        """Dev: debug. Production: warning — a silent provider outage strands
        users who can never receive a reset link."""
        app_env = os.getenv("APP_ENV", "development").lower()
        if app_env == "production":
            logger.warning(
                "No email provider configured — %s email to %s NOT sent",
                message.category, ", ".join(message.to),
            )
        else:
            logger.debug(
                "No email provider configured — skipped %s email to %s",
                message.category, ", ".join(message.to),
            )


_service: EmailService | None = None


def get_email_service() -> EmailService:
    """Process-wide singleton (the Posta client is stateless and cheap)."""
    global _service
    if _service is None:
        _service = EmailService()
    return _service


def reset_email_service() -> None:
    """Test hook: drop the singleton so the next call re-reads the environment."""
    global _service
    _service = None


def validate_mail_configuration(settings: Any | None = None) -> None:
    """Fail loudly on a mail configuration that cannot work.

    Called at startup. Production + an explicitly selected provider with no
    credentials is a deployment error (a typo in ``POSTA_API_KEY`` must not
    present as "email silently stopped"), so it raises. Development, and the
    default auto mode, stay permissive: a local checkout runs with no email at
    all, exactly as it did before this subsystem existed.
    """
    config = MailConfiguration(settings)
    provider = config.provider
    app_env = str(os.getenv("APP_ENV", getattr(settings, "app_env", "development"))).lower()

    if provider and provider not in _VALID_PROVIDERS:
        raise MailConfigError(
            f"MAIL_PROVIDER={provider!r} is invalid (expected auto, posta, resend or none)"
        )

    if provider == "posta" and not config.posta_configured():
        message = "MAIL_PROVIDER=posta requires POSTA_BASE_URL and POSTA_API_KEY"
        if app_env == "production":
            raise MailConfigError(message)
        logger.warning("%s — email will not send in this environment", message)

    if provider == "posta" and config.posta_base_url.startswith("http://"):
        # Posta carries API keys and message bodies; plain http is only ever
        # acceptable on a private network (docker-compose localhost).
        host = config.posta_base_url.split("://", 1)[1].split(":")[0]
        if host not in {"localhost", "127.0.0.1", "posta", "posta:9000"}:
            message = f"POSTA_BASE_URL uses plain http:// for {host!r}; use https:// in production"
            if app_env == "production":
                raise MailConfigError(message)
            logger.warning("%s", message)

    if config.inbound_enabled and not config.posta_configured() and provider == "posta":
        logger.warning("MAIL_INBOUND_ENABLED is set but Posta is not configured — inbound webhooks will be rejected")


def mailbox_for_address(address: str) -> tuple[str, EmailCategory]:
    """Map a recipient address to (local part, category).

    The six business mailboxes the spec calls out, plus a fallback so an
    unexpected alias is still logged rather than dropped.
    """
    local = address.split("@", 1)[0].strip().lower() if "@" in address else address.strip().lower()
    mapping: dict[str, EmailCategory] = {
        "support": "support",
        "hello": "system",
        "billing": "billing",
        "security": "security",
        "partnerships": "partnerships",
        "abuse": "abuse",
    }
    return local, mapping.get(local, "system")


def reply_mailbox_for(category: str) -> str:
    return CATEGORY_MAILBOXES.get(category, CATEGORY_MAILBOXES["system"])
