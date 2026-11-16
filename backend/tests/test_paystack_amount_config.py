"""Review F-05: a plan price that cannot be what Paystack charges must not boot.

`PAYSTACK_AMOUNT_PRO` / `_BUSINESS` are minor units (KES cents), so KES 4,000 is
`400000`. Two unit mistakes are silent in opposite directions:

* entering `4000` (shillings) makes the webhook's `paid < expected` test pass for
  almost any real charge — no mismatch is ever detected, which is the whole
  protection the amount check provides;
* entering `399999` (a rounding slip) refuses **every** real charge, and the
  first symptom is a customer who paid and got nothing.

The first is a warning (a genuinely cheap plan is a business decision), the
second is a boot failure.
"""
from __future__ import annotations

import logging

import pytest
from pydantic import ValidationError

from app.config import Settings


def _settings(**over):
    base = {
        "paystack_amount_pro": 400000,
        "paystack_amount_business": 1200000,
    }
    base.update(over)
    return Settings(**base)


class TestPlanAmounts:
    def test_the_shipped_amounts_are_accepted(self):
        cfg = _settings()  # defaults from the repo's .env / field defaults
        assert cfg.paystack_amount_pro == 400000
        assert cfg.paystack_amount_business == 1200000

    def test_zero_is_refused(self):
        with pytest.raises(ValidationError):
            _settings(paystack_amount_pro=0)

    def test_negative_is_refused(self):
        with pytest.raises(ValidationError):
            _settings(paystack_amount_pro=-400000)

    def test_a_fractional_unit_is_refused(self):
        """399999 is not a price anyone sets on purpose — it is a unit slip, and
        it refuses every real charge."""
        with pytest.raises(ValidationError) as exc:
            _settings(paystack_amount_pro=399999)
        assert "minor units" in str(exc.value)

    def test_an_implausibly_large_price_is_refused(self):
        with pytest.raises(ValidationError):
            _settings(paystack_amount_business=200_000_000)

    def test_a_shilling_shaped_price_only_warns(self, caplog):
        """4000 could be a cheap plan, so it boots — loudly."""
        with caplog.at_level(logging.WARNING):
            cfg = _settings(paystack_amount_pro=4000)
        assert cfg.paystack_amount_pro == 4000
        assert any("major units" in r.getMessage() for r in caplog.records)

    def test_a_non_integer_is_refused(self):
        with pytest.raises(ValidationError):
            _settings(paystack_amount_pro="four thousand")
