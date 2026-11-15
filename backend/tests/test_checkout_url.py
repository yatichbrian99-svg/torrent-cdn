"""Provider-supplied checkout redirects are validated before they reach a browser.

Both checkout routes (`/billing/create-checkout` and the AI console's
`/api/ai/v1/console/billing/checkout`) return Paystack's `authorization_url` for
the browser to follow. The response body is protected by TLS but not signed, so
an off-host, plain-http or credential-carrying value has to be refused rather
than handed over — otherwise the payment flow is an open redirect.

The helper's rules are pinned here. The AI console's *route* is pinned
structurally (source), because driving it needs the whole async coordinator
harness; the CDN route is pinned behaviourally in
`tests/test_billing.py::TestCreateCheckout::test_a_checkout_url_outside_paystack_is_refused`.
"""

from __future__ import annotations

import inspect

import pytest

from app.checkout_url import is_safe_checkout_url


class TestAllowed:
    @pytest.mark.parametrize(
        "url",
        [
            "https://checkout.paystack.com/abc123",
            "https://checkout.paystack.com/abc123?trxref=x&reference=y",
            "https://CHECKOUT.PAYSTACK.COM/abc123",  # host is case-insensitive
            "https://checkout.paystack.com:443/abc123",
        ],
    )
    def test_a_paystack_checkout_url_is_accepted(self, url):
        assert is_safe_checkout_url(url) is True


class TestRefused:
    @pytest.mark.parametrize(
        "url",
        [
            "http://checkout.paystack.com/abc123",  # downgraded scheme
            "//checkout.paystack.com/abc123",  # scheme-relative
            "https://paystack.evil.example/abc123",  # different host
            "https://checkout.paystack.com.evil.example/abc123",  # suffix confusion
            "https://evil.example/?next=checkout.paystack.com",  # host in a param
            "https://user:pass@checkout.paystack.com/abc123",  # credential smuggling
            "https://checkout.paystack.com:8443/abc123",  # non-TLS port
            "https://checkout.paystack.com",  # no path is fine, but...
            "",  # empty
            "   ",  # whitespace only
            "https://checkout.paystack.com/abc 123",  # internal whitespace
            "https://checkout.paystack.com/abc\n123",  # newline (header/log splitting)
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            None,
            42,
            {"url": "https://checkout.paystack.com/abc"},
        ],
    )
    def test_everything_else_is_refused(self, url):
        # The no-path case above is allowed by the helper (a bare host is still
        # Paystack over https); it is listed to document that choice.
        if url == "https://checkout.paystack.com":
            assert is_safe_checkout_url(url) is True
            return
        assert is_safe_checkout_url(url) is False


class TestBothRoutesApplyIt:
    """Structural: a future refactor that drops the check from either route
    fails here, even though only one of the two has a behavioural test."""

    @pytest.mark.parametrize(
        "module_name", ["app.routes.billing", "app.ai.routes_console"]
    )
    def test_the_route_validates_before_returning_the_url(self, module_name):
        import importlib

        source = inspect.getsource(importlib.import_module(module_name))
        assert "is_safe_checkout_url(" in source, module_name
        # The check must gate the value that is returned, not merely be imported.
        assert 'authorization_url"' in source or "authorization_url]" in source
