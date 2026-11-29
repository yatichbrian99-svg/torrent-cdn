"""TorrentCDN mail subsystem (Posta-backed).

Public surface:

* :func:`get_email_service` — the abstraction the rest of the backend calls.
* :func:`validate_mail_configuration` — startup gate.
* :func:`verify_posta_signature` — inbound webhook authentication.

Posta itself is an infrastructure dependency, never imported by product code.
"""

from .client import PostaClient
from .security import (
    ReplayGuard,
    check_attachment_budget,
    html_to_text,
    sanitize_html,
    verify_posta_signature,
)
from .service import (
    EmailService,
    MailConfiguration,
    get_email_service,
    mailbox_for_address,
    reset_email_service,
    validate_mail_configuration,
)
from .templates import TEMPLATES, render
from .types import (
    EmailMessage,
    HealthReport,
    MailConfigError,
    MailDeliveryError,
    MailError,
    MailValidationError,
    SendResult,
)

__all__ = [
    "TEMPLATES",
    "EmailMessage",
    "EmailService",
    "HealthReport",
    "MailConfigError",
    "MailConfiguration",
    "MailDeliveryError",
    "MailError",
    "MailValidationError",
    "PostaClient",
    "ReplayGuard",
    "SendResult",
    "check_attachment_budget",
    "get_email_service",
    "html_to_text",
    "mailbox_for_address",
    "render",
    "reset_email_service",
    "sanitize_html",
    "validate_mail_configuration",
    "verify_posta_signature",
]
