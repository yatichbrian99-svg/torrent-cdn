"""Validation for provider-supplied redirect URLs.

Paystack's `transaction/initialize` answer carries `authorization_url`, and both
checkout routes hand that string straight to a browser as a redirect target. The
body is protected by TLS, not by a signature over its fields, so a compromised
or intercepted response (or a misconfigured account) could redirect our users to
`http://`, to a lookalike host, or to a URL that smuggles credentials — an open
redirect where the entry point is a payment flow, which is where users are least
suspicious.

The allowlist is deliberately small: Paystack's hosted checkout is one host. A
new provider is a code change, not a config value, because a config value can be
widened without a review.
"""

from __future__ import annotations

from urllib.parse import urlsplit

#: Hosts a checkout redirect may point at. Exact match, case-insensitive.
ALLOWED_CHECKOUT_HOSTS = frozenset({"checkout.paystack.com"})

#: Scheme a checkout redirect must use.
ALLOWED_CHECKOUT_SCHEMES = frozenset({"https"})


def is_safe_checkout_url(raw: object) -> bool:
    """True when ``raw`` is an absolute https URL on an allowlisted host.

    Requires a bare URL: no ``user:pass@`` credentials (which browsers render as
    the allowlisted host while connecting elsewhere), no whitespace or control
    characters (which some clients strip and others do not), and no
    scheme-relative form. Anything unparseable is False.
    """
    if not isinstance(raw, str):
        return False
    candidate = raw.strip()
    if not candidate or any(ch.isspace() or ord(ch) < 0x20 for ch in candidate):
        return False
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return False
    if parts.scheme.lower() not in ALLOWED_CHECKOUT_SCHEMES:
        return False
    if not parts.hostname:
        return False
    if parts.username or parts.password:
        return False
    if parts.port not in (None, 443):
        return False
    return parts.hostname.lower() in ALLOWED_CHECKOUT_HOSTS
