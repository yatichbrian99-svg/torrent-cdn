"""Security primitives for the mail subsystem.

Everything here is stdlib-only and side-effect free, so it is cheap to unit test
and safe to call from a request path:

* header-injection guards for outbound addresses and subjects
* an allowlist HTML sanitizer for inbound mail (never render untrusted markup)
* Posta webhook HMAC verification (``X-Posta-Signature: sha256=<hex>``)
* a replay guard backed by Redis with an in-process fallback
* attachment count/size limits

The sanitizer is not a browser: it is a defence-in-depth filter over markup we
only ever store or summarise. Text is escaped by default and only a small
allowlist of presentational tags survives.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
from collections.abc import Iterable, Mapping
from html import escape
from html.parser import HTMLParser

from .types import MailValidationError

logger = logging.getLogger(__name__)

# Header values are interpolated into an HTTP JSON body, not an RFC 5322
# message we assemble ourselves, but CR/LF is exactly what a header-injection
# attempt looks like in either case — and some providers do re-inject these
# fields into the SMTP envelope. Reject rather than strip so the caller learns
# the payload is hostile instead of silently sending something else.
_HEADER_FORBIDDEN = re.compile(r"[\r\n\x00]")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Deliberately conservative: no quoted local parts, no IP-literal domains.
# Anything outside this shape is rejected, which also caps header length.
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_MAX_SUBJECT_LEN = 255
_MAX_ADDRESS_LEN = 254
_MAX_HTML_BYTES = 512 * 1024


def check_no_header_injection(value: str, *, field: str) -> str:
    """Reject CR/LF and control characters in a value that becomes a header."""
    if _HEADER_FORBIDDEN.search(value) or _CONTROL_CHARS.search(value):
        raise MailValidationError(f"{field} contains illegal control characters")
    return value


def validate_address(address: str) -> str:
    """Validate one mailbox and return it unchanged.

    Accepts either ``local@domain`` or ``Display Name <local@domain>`` because
    ``MAIL_FROM`` is configured that way. The display name is checked for
    injection but not otherwise constrained.
    """
    raw = check_no_header_injection(address, field="address").strip()
    if not raw or len(raw) > _MAX_ADDRESS_LEN + 64:
        raise MailValidationError("address is empty or too long")

    if "<" in raw:
        match = re.fullmatch(r"\s*([^<>]*?)\s*<([^<>]+)>\s*", raw)
        if not match:
            raise MailValidationError("malformed address")
        display, addr = match.group(1), match.group(2)
        # A quote or angle bracket in the display name is how a display name
        # smuggles a second mailbox into the From header.
        if any(ch in display for ch in '"<>\r\n'):
            raise MailValidationError("malformed display name")
    else:
        addr = raw
        if re.search(r"[\s,;]", raw):
            raise MailValidationError("malformed address")

    addr = addr.strip()
    if len(addr) > _MAX_ADDRESS_LEN or not _ADDRESS_RE.match(addr):
        raise MailValidationError(f"invalid email address: {addr[:64]}")
    return raw


def validate_recipients(recipients: Iterable[str], *, limit: int = 50) -> tuple[str, ...]:
    """Validate a recipient list, enforcing a batch cap."""
    cleaned: list[str] = []
    for address in recipients:
        cleaned.append(validate_address(address))
        if len(cleaned) > limit:
            raise MailValidationError(f"too many recipients (limit {limit})")
    if not cleaned:
        raise MailValidationError("at least one recipient is required")
    return tuple(cleaned)


def validate_subject(subject: str) -> str:
    check_no_header_injection(subject, field="subject")
    subject = subject.strip()
    if not subject:
        raise MailValidationError("subject is empty")
    if len(subject) > _MAX_SUBJECT_LEN:
        raise MailValidationError("subject is too long")
    return subject


# ── HTML sanitization ──────────────────────────────────────────────────────

_ALLOWED_TAGS = {
    "a", "b", "blockquote", "br", "code", "div", "em", "h1", "h2", "h3", "h4",
    "hr", "i", "li", "ol", "p", "pre", "span", "strong", "table", "tbody",
    "td", "th", "thead", "tr", "u", "ul",
}
# Only presentational attributes. No href is allowed (see below): inbound mail
# can contain arbitrary URLs and we never want a stored message to be a live
# SSRF/redirect vector when an operator views it.
_DROPPED_WITH_CONTENT = {"script", "style", "head", "title", "iframe", "object", "embed", "noscript"}


class _AllowlistSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._open: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _DROPPED_WITH_CONTENT:
            self._skip_depth += 1
            return
        if self._skip_depth or tag not in _ALLOWED_TAGS:
            return
        self._open.append(tag)
        self._parts.append(f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self._skip_depth or tag not in _ALLOWED_TAGS:
            return
        self._parts.append(f"<{tag} />")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _DROPPED_WITH_CONTENT:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth or tag not in _ALLOWED_TAGS:
            return
        # Close only if it is actually open — an unbalanced </div> would
        # otherwise let inbound markup corrupt the surrounding page.
        if tag in self._open:
            while self._open:
                current = self._open.pop()
                self._parts.append(f"</{current}>")
                if current == tag:
                    break

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(escape(data, quote=False))

    def get_html(self) -> str:
        # Close anything the sender left open.
        while self._open:
            self._parts.append(f"</{self._open.pop()}>")
        return "".join(self._parts)


def sanitize_html(markup: str | None, *, max_bytes: int = _MAX_HTML_BYTES) -> str:
    """Reduce untrusted email HTML to an inert, presentational subset.

    Returns escaped plain text when the input is not parseable, so callers can
    always treat the result as safe.
    """
    if not markup:
        return ""
    truncated = markup.encode("utf-8", "replace")[:max_bytes]
    sanitizer = _AllowlistSanitizer()
    try:
        sanitizer.feed(truncated.decode("utf-8", "replace"))
        sanitizer.close()
        return sanitizer.get_html()
    except Exception:  # pragma: no cover - defensive, HTMLParser is lenient
        logger.warning("HTML sanitizer failed; falling back to escaped text")
        return escape(truncated.decode("utf-8", "replace"), quote=False)


def html_to_text(markup: str, *, limit: int = 4000) -> str:
    """Convert sanitized HTML to a single-line preview for logs/notifications."""
    text = re.sub(r"<[^>]+>", " ", markup)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


# ── Posta webhook signatures ───────────────────────────────────────────────

_SIGNATURE_MAX_SKEW_SECONDS = 300


def compute_posta_signature(raw_body: bytes, secret: str) -> str:
    """HMAC-SHA256 of the raw request body, hex encoded (Posta's format)."""
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def verify_posta_signature(
    raw_body: bytes,
    header_value: str | None,
    secret: str,
    *,
    timestamp: str | None = None,
    now: float | None = None,
    max_skew_seconds: int = _SIGNATURE_MAX_SKEW_SECONDS,
) -> bool:
    """Constant-time verification of ``X-Posta-Signature``.

    Posta sends ``sha256=<hex>``. We also accept a bare hex digest, because a
    provider prefix change must not silently 500 every inbound event once, and
    the comparison is still secret-bound either way.

    ``timestamp`` is optional: when the sender includes one we enforce freshness,
    which closes the replay window that a signature alone leaves open. Replay is
    independently blocked by the id-based guard in the route.
    """
    if not secret or not header_value:
        return False

    presented = header_value.strip()
    if presented.lower().startswith("sha256="):
        presented = presented[len("sha256=") :]
    if not presented:
        return False

    expected = compute_posta_signature(raw_body, secret)
    if not hmac.compare_digest(presented.lower(), expected):
        return False

    if timestamp:
        try:
            sent_at = float(timestamp)
        except (TypeError, ValueError):
            return False
        current = now if now is not None else time.time()
        if abs(current - sent_at) > max_skew_seconds:
            return False
    return True


class ReplayGuard:
    """Reject a repeated inbound event id within a TTL window.

    Redis is the real implementation (shared across backend replicas). When
    Redis is unavailable the guard falls back to a bounded in-process set: that
    still blocks the common case (one replica re-receiving the same delivery on
    a provider retry) and is documented as best-effort, because Posta's own
    inbound dedup keys on message-id per user — this guard covers webhook
    redelivery, not message identity.
    """

    def __init__(self, redis: object | None, *, ttl_seconds: int = 86400, max_local: int = 5000):
        self._redis = redis
        self._ttl = ttl_seconds
        self._max_local = max_local
        self._local: dict[str, float] = {}

    async def seen(self, key: str) -> bool:
        """Return True if this key was already seen (and record it if not)."""
        redis_key = f"posta:inbound:seen:{key}"
        if self._redis is not None:
            try:
                stored = await self._redis.set(redis_key, "1", ex=self._ttl, nx=True)  # type: ignore[attr-defined]
                return stored is None
            except Exception as e:
                logger.warning("Replay guard falling back to memory (Redis error: %s)", e)
                self._redis = None

        now = time.monotonic()
        # Prune expired entries so a long-lived process cannot grow unbounded.
        expired = [k for k, ts in self._local.items() if now - ts >= self._ttl]
        for k in expired:
            self._local.pop(k, None)
        if key in self._local:
            return True
        if len(self._local) >= self._max_local:
            self._local.pop(next(iter(self._local)))
        self._local[key] = now
        return False


# ── Attachments ────────────────────────────────────────────────────────────

DEFAULT_MAX_ATTACHMENTS = 10


def check_attachment_budget(
    attachments: Iterable[Mapping[str, object]],
    *,
    max_count: int = DEFAULT_MAX_ATTACHMENTS,
    max_total_bytes: int = 25 * 1024 * 1024,
    max_single_bytes: int = 10 * 1024 * 1024,
) -> int:
    """Validate inbound attachment metadata; returns the declared total size.

    Posta hands webhooks signed download URLs rather than bytes, so this checks
    what the payload declares rather than downloading anything — which also
    means no attachment content is fetched by the backend (no SSRF surface).
    """
    total = 0
    for count, attachment in enumerate(attachments, start=1):
        if count > max_count:
            raise MailValidationError(f"too many attachments (limit {max_count})")
        name = str(attachment.get("filename") or "")
        if _HEADER_FORBIDDEN.search(name):
            raise MailValidationError("attachment filename contains illegal characters")
        size = attachment.get("size")
        if size is not None:
            try:
                size_int = int(size)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                raise MailValidationError("attachment size is not an integer") from None
            if size_int < 0:
                raise MailValidationError("attachment size is negative")
            if size_int > max_single_bytes:
                raise MailValidationError(f"attachment exceeds {max_single_bytes} bytes")
            total += size_int
        if total > max_total_bytes:
            raise MailValidationError(f"attachments exceed {max_total_bytes} bytes in total")
    return total


# ── error-text sanitisation ──────────────────────────────────────────────────
#
# Two different audiences, two different levels of detail:
#
# * server logs are restricted to operators, so they may keep hostnames and the
#   underlying error class — that is what makes an incident diagnosable;
# * anything that reaches an API response or a dashboard must not hand out our
#   internal topology, so hostnames, IPs, URLs and addresses are replaced.
#
# Secrets are removed from BOTH. A password or API key in a log line has exactly
# the same value to an attacker as one in a response body.
#
# Deliberately not a blanket "redact long strings" rule: UUIDs and Posta message
# ids are 36 characters and are the one thing that makes a support question
# answerable ("what happened to message f3140078-…"). They stay.

_SECRET_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization headers that leak into an exception's repr.
    (re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._\-+/=]{8,}"), "<credentials>"),
    # Posta API keys and other provider key prefixes.
    (re.compile(r"\b(?:psk|posta|re|sg|key|sk)_[A-Za-z0-9_\-]{8,}"), "<redacted-key>"),
    # credential-looking key=value pairs (query strings, DSNs, env dumps)
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|apikey)\s*[=:]\s*"
                r"(?!<redacted)[^\s,;&'\")]+"), r"\1=<redacted>"),
    # userinfo in a URL: scheme://user:pass@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/@]+@"), r"\1<credentials>@"),
)

# Topology that only matters internally.
_DETAIL_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s'\"<>]+"), "<url>"),
    # IPv4, including host:port and resolver output (127.0.0.11:53)
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\b"), "<ip>"),
    # IPv6 — requires 4+ groups so a clock time like 12:52:29 never matches.
    (re.compile(r"\b(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}\b"), "<ip>"),
    (re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+"), "<address>"),
    # "lookup mailpit on <ip>" — the name after `lookup` is always a host.
    (re.compile(r"(?i)\blookup\s+[A-Za-z0-9_][A-Za-z0-9._\-]*"), "lookup <host>"),
    # "dial tcp mailpit:1026" — only when a port follows, so plain prose like
    # "dial failed" survives (it is the part that makes the error readable).
    (re.compile(r"(?i)\b(dial(?:\s+tcp)?)\s+[A-Za-z0-9_][A-Za-z0-9._\-]*(?=:\d)"),
     r"\1 <host>"),
    # explicit host attribution: host=…, hostname: …, connecting to …
    (re.compile(r"(?i)\b(host|hostname)\s*[:=]\s*[A-Za-z0-9_][A-Za-z0-9._\-]*"), r"\1=<host>"),
    # Fully-qualified names (service names without a dot are handled above).
    (re.compile(r"\b(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+[a-z]{2,}\b"), "<host>"),
)

_WHITESPACE = re.compile(r"\s+")


def redact_secrets(text: str | None) -> str:
    """Remove credentials from a string, keeping everything else.

    Used for log lines: an operator keeps the error class, the status code and
    the host, but never a password or an API key.
    """
    if not text:
        return ""
    result = str(text)
    for pattern, replacement in _SECRET_RULES:
        result = pattern.sub(replacement, result)
    return result


def sanitize_error_detail(text: str | None, *, limit: int = 200) -> str:
    """Make an error string safe to show outside the server.

    Removes secrets *and* internal topology, collapses whitespace and truncates.
    Keeps the parts that make a failure actionable: HTTP status codes, SMTP
    reply codes, exception class names and the operation that failed, so
    "Posta returned 503" or "SMTP dial failed: connection refused" still reads
    the same while "dial tcp 10.0.3.7:1026: connect: refused" does not leak the
    network.
    """
    if not text:
        return ""
    result = redact_secrets(text)
    for pattern, replacement in _DETAIL_RULES:
        result = pattern.sub(replacement, result)
    result = _WHITESPACE.sub(" ", result).strip()
    if limit > 0 and len(result) > limit:
        result = result[: max(0, limit - 1)].rstrip() + "…"
    return result
