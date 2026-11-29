"""Transactional email templates for TorrentCDN.

Nine categories, matching the mailboxes the product actually uses. Every
template is built here — in code, from escaped values — rather than in Posta:

* Posta holds the *delivery* pipeline (queue, retries, tracking, inbound).
  Putting the copy there would split the product's voice across two systems and
  make a copy change a Posta-dashboard edit that no diff records.
* These are the same dark "terminal" emails the auth flow already sends, so a
  password reset and a support acknowledgement look like the same product.

Rendering is ``{{name}}`` substitution with HTML escaping applied to every
value. Callers never interpolate raw HTML themselves; ``render`` is the only
way to produce a body, and it fails closed on unknown variables.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html import escape
from urllib.parse import urlparse

from .types import EmailCategory, MailValidationError

# Reused so every message carries one footer/identity.
FOOTER = "TorrentCDN &mdash; powering the distributed internet"


def _safe_url(value: str, *, field: str) -> str:
    """Only absolute http(s) URLs may become an href.

    Templates take URLs from callers (verification links, dashboards). A
    ``javascript:`` or ``data:`` value here would be a stored XSS in a mail
    client that renders it, so the scheme is enforced at render time.
    """
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise MailValidationError(f"{field} must be an absolute http(s) URL")
    return escape(value, quote=True)


def _text(value: object) -> str:
    return escape(str(value), quote=True)


@dataclass(frozen=True)
class Template:
    name: str
    category: EmailCategory
    subject: str
    body: Callable[[Mapping[str, str]], tuple[str, str]]
    """Returns (html_body, text_body) for already-validated variables."""

    def render(self, variables: Mapping[str, object]) -> tuple[str, str, str]:
        html_body, text_body = self.body(variables)
        return self.subject, _layout(html_body), text_body


def _layout(inner: str) -> str:
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background-color:#000;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#000">
<tr><td align="center" style="padding:40px 20px">
<table role="presentation" width="480" cellpadding="0" cellspacing="0" style="background-color:#111;border:1px solid #222">
<tr><td style="padding:40px 40px 20px">{inner}</td></tr>
<tr><td style="padding:0 40px 20px;border-top:1px solid #222">
<p style="margin:20px 0 0;font-size:11px;color:#444">{FOOTER}</p>
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""


def _heading(title: str, subtitle: str) -> str:
    return (
        f'<h1 style="margin:0 0 8px;font-size:18px;font-weight:700;color:#fff;'
        f'letter-spacing:-0.02em">{title}</h1>'
        f'<p style="margin:0 0 24px;font-size:14px;line-height:1.6;color:#888">{subtitle}</p>'
    )


def _button(url: str, label: str) -> str:
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0">'
        '<tr><td align="center" style="background-color:#fff">'
        f'<a href="{url}" target="_blank" style="display:inline-block;padding:12px 32px;'
        f'font-size:14px;font-weight:600;color:#000;text-decoration:none">{label}</a>'
        "</td></tr></table>"
    )


def _note(text: str) -> str:
    return f'<p style="margin:24px 0 0;font-size:12px;line-height:1.5;color:#555">{text}</p>'


def _details(rows: list[tuple[str, str]]) -> str:
    """A label/value table — used by the alert templates."""
    cells = "".join(
        f'<tr><td style="padding:6px 0;font-size:12px;color:#555;width:120px">{label}</td>'
        f'<td style="padding:6px 0;font-size:13px;color:#ddd">{value}</td></tr>'
        for label, value in rows
    )
    return f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 0 8px">{cells}</table>'


# ── 1. Account verification ────────────────────────────────────────────────

def _account_verification(v: Mapping[str, object]) -> tuple[str, str]:
    email = _text(v["email"])
    url = _safe_url(str(v["verify_url"]), field="verify_url")
    html = (
        _heading("Verify your email", f"Confirm the address for <strong style=\"color:#fff\">{email}</strong> on TorrentCDN.")
        + _button(url, "Verify email &rarr;")
        + _note("This link expires in 24 hours. If you didn't create this account, you can safely ignore this email.")
    )
    text = (
        "Verify your email\n\n"
        f"Confirm the address for {v['email']} on TorrentCDN:\n{v['verify_url']}\n\n"
        "This link expires in 24 hours. If you didn't create this account, ignore this email."
    )
    return html, text


# ── 2. Password reset ──────────────────────────────────────────────────────

def _password_reset(v: Mapping[str, object]) -> tuple[str, str]:
    email = _text(v["email"])
    url = _safe_url(str(v["reset_url"]), field="reset_url")
    minutes = _text(v.get("expires_minutes", "60"))
    html = (
        _heading("Reset your password", f"Choose a new password for <strong style=\"color:#fff\">{email}</strong> on TorrentCDN.")
        + _button(url, "Reset password &rarr;")
        + _note(f"This link expires in {minutes} minutes. If you didn't request this, you can safely ignore this email — your password is unchanged.")
    )
    text = (
        "Reset your password\n\n"
        f"Choose a new password for {v['email']} on TorrentCDN:\n{v['reset_url']}\n\n"
        f"This link expires in {v.get('expires_minutes', '60')} minutes. If you didn't request this, ignore this email."
    )
    return html, text


# ── 3. Login / security notification ───────────────────────────────────────

def _security_alert(v: Mapping[str, object]) -> tuple[str, str]:
    email = _text(v["email"])
    when = _text(v.get("when", "just now"))
    rows = [("Account", email), ("When", when)]
    if v.get("ip"):
        rows.append(("IP address", _text(v["ip"])))
    if v.get("user_agent"):
        rows.append(("Device", _text(str(v["user_agent"])[:120])))
    if v.get("location"):
        rows.append(("Location", _text(v["location"])))

    action_url = v.get("dashboard_url")
    button = _button(_safe_url(str(action_url), field="dashboard_url"), "Review your account &rarr;") if action_url else ""
    html = (
        _heading("New sign-in to your account", _text(v.get("summary", "Your account was accessed.")))
        + _details(rows)
        + '<table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:16px">'
        '<tr><td style="padding:14px 16px;background-color:#2a1008;border:1px solid #7a2e12;'
        'font-size:13px;line-height:1.5;color:#fca5a5">'
        '<strong style="color:#fff">Wasn\'t you?</strong> Reset your password immediately and contact security@torrentcdn.store.'
        "</td></tr></table>"
        + (f'<div style="margin-top:24px">{button}</div>' if button else "")
        + _note("This is an automated security notification.")
    )
    text = (
        "New sign-in to your account\n\n"
        f"{v.get('summary', 'Your account was accessed.')}\n"
        f"Account: {v['email']}\nWhen: {v.get('when', 'just now')}\n"
        + (f"IP: {v['ip']}\n" if v.get("ip") else "")
        + (f"Device: {v['user_agent']}\n" if v.get("user_agent") else "")
        + ("\nWasn't you? Reset your password immediately and contact security@torrentcdn.store.")
    )
    return html, text


# ── 4. Support acknowledgement ─────────────────────────────────────────────

def _support_ack(v: Mapping[str, object]) -> tuple[str, str]:
    reference = _text(v["reference"])
    summary = _text(v.get("subject", "your message"))
    greeting = _text(v.get("name") or "there")
    html = (
        _heading("We've got your message", f"Hi {greeting} — thanks for writing to TorrentCDN support.")
        + _details([("Reference", reference), ("Subject", summary)])
        + '<p style="margin:16px 0 0;font-size:14px;line-height:1.6;color:#888">'
        "A person reads every message. Reply to this email and it stays on the same thread — "
        f"keep <strong style=\"color:#fff\">{reference}</strong> in the subject if you start a new one.</p>"
        + _note("Support hours are 09:00–18:00 EAT, Monday to Friday. Urgent security reports go to security@torrentcdn.store.")
    )
    text = (
        f"Hi {v.get('name') or 'there'} — thanks for writing to TorrentCDN support.\n\n"
        f"Reference: {v['reference']}\nSubject: {v.get('subject', 'your message')}\n\n"
        "A person reads every message. Reply to this email to stay on the same thread.\n"
        "Support hours: 09:00-18:00 EAT, Mon-Fri. Urgent security: security@torrentcdn.store"
    )
    return html, text


# ── 5. Billing notification ────────────────────────────────────────────────

def _billing(v: Mapping[str, object]) -> tuple[str, str]:
    title = _text(v.get("title", "Billing update"))
    rows = [("Account", _text(v["email"]))]
    for label, key in (("Plan", "plan"), ("Amount", "amount"), ("Reference", "reference")):
        if v.get(key):
            rows.append((label, _text(v[key])))
    invoice = v.get("invoice_url")
    button = _button(_safe_url(str(invoice), field="invoice_url"), "View invoice &rarr;") if invoice else ""
    html = (
        _heading(title, _text(v.get("summary", "There is an update on your TorrentCDN billing.")))
        + _details(rows)
        + (f'<div style="margin-top:24px">{button}</div>' if button else "")
        + _note("Billing questions: billing@torrentcdn.store. Payments are processed by Paystack — we never see your card details.")
    )
    text = (
        f"{v.get('title', 'Billing update')}\n\n"
        f"{v.get('summary', 'There is an update on your TorrentCDN billing.')}\n"
        f"Account: {v['email']}\n"
        + "".join(f"{label}: {v[key]}\n" for label, key in (("Plan", "plan"), ("Amount", "amount"), ("Reference", "reference")) if v.get(key))
        + "\nBilling questions: billing@torrentcdn.store"
    )
    return html, text


# ── 6. Infrastructure alert (internal) ─────────────────────────────────────

def _infrastructure_alert(v: Mapping[str, object]) -> tuple[str, str]:
    severity = str(v.get("severity", "warning")).lower()
    colour = {"critical": "#fca5a5", "warning": "#fbbf24"}.get(severity, "#888")
    rows = [("Severity", _text(severity.upper())), ("Service", _text(v.get("service", "unknown")))]
    if v.get("detail"):
        rows.append(("Detail", _text(str(v["detail"])[:500])))
    if v.get("value"):
        rows.append(("Observed", _text(v["value"])))
    dashboard = v.get("dashboard_url")
    button = _button(_safe_url(str(dashboard), field="dashboard_url"), "Open dashboard &rarr;") if dashboard else ""
    html = (
        f'<p style="margin:0 0 8px;font-family:monospace;font-size:11px;font-weight:700;'
        f'letter-spacing:0.15em;text-transform:uppercase;color:{colour}">{_text(severity)}</p>'
        + _heading(_text(v.get("title", "Infrastructure alert")), _text(v.get("summary", "An internal check changed state.")))
        + _details(rows)
        + (f'<div style="margin-top:24px">{button}</div>' if button else "")
        + _note("Sent by the TorrentCDN operations monitor. Silence it at the source, not by filtering this address.")
    )
    text = (
        f"[{severity.upper()}] {v.get('title', 'Infrastructure alert')}\n\n"
        f"{v.get('summary', 'An internal check changed state.')}\n"
        f"Severity: {severity}\nService: {v.get('service', 'unknown')}\n"
        + (f"Detail: {v['detail']}\n" if v.get("detail") else "")
    )
    return html, text


# ── 7. Partnership / contact notification ──────────────────────────────────

def _partnership(v: Mapping[str, object]) -> tuple[str, str]:
    rows = [
        ("From", _text(v.get("name", "Unknown"))),
        ("Email", _text(v.get("email", "unknown"))),
    ]
    if v.get("organisation"):
        rows.append(("Organisation", _text(v["organisation"])))
    if v.get("topic"):
        rows.append(("Topic", _text(v["topic"])))
    body = _text(str(v.get("message", ""))[:2000])
    html = (
        _heading("New partnership enquiry", "A contact-form submission arrived on the partnerships address.")
        + _details(rows)
        + f'<p style="margin:16px 0 0;font-size:14px;line-height:1.6;color:#888">{body}</p>'
        + _note("Reply directly to this message to continue the thread. Handled in the Posta inbox.")
    )
    text = (
        "New partnership enquiry\n\n"
        + "".join(f"{label}: {value}\n" for label, value in (
            ("From", v.get("name", "Unknown")),
            ("Email", v.get("email", "unknown")),
            ("Organisation", v.get("organisation", "")),
            ("Topic", v.get("topic", "")),
        ) if value)
        + f"\n{v.get('message', '')[:2000]}"
    )
    return html, text


# ── 8. Abuse / security report acknowledgement ─────────────────────────────

def _abuse_ack(v: Mapping[str, object]) -> tuple[str, str]:
    reference = _text(v["reference"])
    rows = [("Reference", reference), ("Reported item", _text(v.get("target", "not specified")))]
    html = (
        _heading("Report received", "Thanks for flagging this — the report has been logged and will be reviewed.")
        + _details(rows)
        + '<p style="margin:16px 0 0;font-size:14px;line-height:1.6;color:#888">'
        "Abuse reports are triaged within two business days. If this is an active security vulnerability, "
        "include reproduction steps in your reply so it can be prioritised.</p>"
        + _note("This is an automated acknowledgement. Reply to keep the thread open.")
    )
    text = (
        "Report received\n\nThanks for flagging this — it has been logged and will be reviewed.\n\n"
        f"Reference: {v['reference']}\nReported item: {v.get('target', 'not specified')}\n\n"
        "Abuse reports are triaged within two business days."
    )
    return html, text


# ── 9. System notification ─────────────────────────────────────────────────

def _system_notification(v: Mapping[str, object]) -> tuple[str, str]:
    title = _text(v.get("title", "TorrentCDN notice"))
    body = _text(str(v.get("body", ""))[:2000])
    action = v.get("action_url")
    button = _button(_safe_url(str(action), field="action_url"), _text(v.get("action_label", "Open TorrentCDN &rarr;"))) if action else ""
    html = (
        _heading(title, body)
        + (f'<div style="margin-top:8px">{button}</div>' if button else "")
        + _note("You are receiving this because you have a TorrentCDN account.")
    )
    text = f"{v.get('title', 'TorrentCDN notice')}\n\n{v.get('body', '')}\n" + (f"\n{v['action_url']}" if action else "")
    return html, text


TEMPLATES: dict[str, Template] = {
    "account_verification": Template("account_verification", "account_verification", "Verify your email address", _account_verification),
    "password_reset": Template("password_reset", "password_reset", "Reset your TorrentCDN password", _password_reset),
    "security_login_alert": Template("security_login_alert", "security", "New sign-in to your TorrentCDN account", _security_alert),
    "support_acknowledgement": Template("support_acknowledgement", "support", "We've got your message", _support_ack),
    "billing_notification": Template("billing_notification", "billing", "Your TorrentCDN billing update", _billing),
    "infrastructure_alert": Template("infrastructure_alert", "infrastructure", "TorrentCDN infrastructure alert", _infrastructure_alert),
    "partnership_contact": Template("partnership_contact", "partnerships", "New partnership enquiry", _partnership),
    "abuse_report_acknowledgement": Template("abuse_report_acknowledgement", "abuse", "Your report to TorrentCDN", _abuse_ack),
    "system_notification": Template("system_notification", "system", "TorrentCDN notice", _system_notification),
}

# Category → the mailbox a reply should reach. Used by the inbound router and
# documented in docs/posta/dns-records.md.
CATEGORY_MAILBOXES: dict[str, str] = {
    "support": "support@torrentcdn.store",
    "billing": "billing@torrentcdn.store",
    "security": "security@torrentcdn.store",
    "partnerships": "partnerships@torrentcdn.store",
    "abuse": "abuse@torrentcdn.store",
    "system": "hello@torrentcdn.store",
}


def render(name: str, variables: Mapping[str, object]) -> tuple[str, str, str]:
    """Render a template to (subject, html, text).

    Unknown template names raise rather than silently sending a blank body —
    a typo here means a user gets no email, which must be a loud failure.
    """
    template = TEMPLATES.get(name)
    if template is None:
        raise MailValidationError(
            f"unknown email template {name!r} (known: {', '.join(sorted(TEMPLATES))})"
        )
    return template.render(variables)
