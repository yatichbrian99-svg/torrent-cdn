"""Credit purchases through a payment provider.

Two adapters, same interface:

* ``FakePaymentProvider`` — development only, refused in production by config and
  by its own constructor. Its events are labelled ``"fake"``.
* ``PaystackPaymentProvider`` — the repo already uses Paystack for KES billing,
  so no new vendor is introduced. Webhooks are authenticated with
  HMAC-SHA-512 over the **raw body** and handled idempotently by provider
  reference.

No card data ever reaches this module: the provider hosts the checkout, and we
only consume a signed event with a reference, an amount and metadata.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Protocol

from .config import AISettings
from .errors import AuthenticationError, ValidationError

MICRO_PER_USD_CENT = 1_000_000  # $0.01 = 1 credit = 1e6 micro-credits


@dataclass(frozen=True)
class PaymentEvent:
    provider: str
    reference: str
    account_id: str
    #: Advisory only. Credits are never derived from this: the checkout row
    #: written before the charge decides what a reference is worth. It exists so
    #: the fake provider and the live-payment caps keep their existing shape.
    amount_micro: int
    currency: str
    raw_event: str
    #: The provider's own smallest unit (kobo/cents) and the currency it billed.
    #: Compared against the stored checkout expectation, never used as a price.
    amount_minor: int = 0


class PaymentProvider(Protocol):
    name: str

    def verify_webhook(self, body: bytes, signature: str) -> PaymentEvent: ...

    async def verify_transaction(self, reference: str) -> dict | None: ...


class FakePaymentProvider:
    name = "fake"

    def __init__(
        self, *, allow: bool, secret: str = "dev-only-fake-webhook-secret"
    ) -> None:
        if not allow:
            raise RuntimeError("FakePaymentProvider is disabled in this environment")
        self._secret = secret.encode()
        #: reference -> (amount_minor, currency) from the last signed webhook,
        #: so the dev-mode checkout verification has something to confirm.
        self._seen: dict[str, tuple[int, str]] = {}

    async def verify_transaction(self, reference: str) -> dict | None:
        """Dev only: echo back the signed webhook for this reference.

        The real provider asks Paystack; here the signed webhook IS the source
        of truth, and the service still checks the echoed amount and currency
        against the checkout, so dev exercises the same comparison.
        """
        seen = self._seen.get(reference)
        if seen is None:
            return None
        amount_minor, currency = seen
        return {
            "status": "success",
            "reference": reference,
            "amount": amount_minor,
            "currency": currency,
        }

    def verify_webhook(self, body: bytes, signature: str) -> PaymentEvent:
        expected = hmac.new(self._secret, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature or ""):
            raise AuthenticationError(
                "invalid webhook signature", code="bad_webhook_signature"
            )
        try:
            payload = json.loads(body)
            account_id = payload["data"]["metadata"]["account_id"]
            reference = payload["data"]["reference"]
            amount_micro = int(payload["data"]["amount_micro"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ValidationError(
                "malformed payment event", code="invalid_payment_event"
            ) from exc
        if amount_micro <= 0:
            raise ValidationError(
                "payment amount must be positive", code="invalid_payment_event"
            )
        self._seen[reference] = (
            amount_micro,
            str(payload["data"].get("currency", "USD")),
        )
        return PaymentEvent(
            provider=self.name,
            reference=reference,
            account_id=account_id,
            amount_micro=amount_micro,
            currency=str(payload["data"].get("currency", "USD")),
            raw_event=str(payload.get("event", "fake.charge")),
        )


class PaystackPaymentProvider:
    name = "paystack"

    def __init__(self, secret_key: str, *, webhook_secret: str | None = None) -> None:
        if not secret_key:
            raise ValidationError(
                "Paystack secret key is required", code="missing_provider_key"
            )
        # Paystack signs webhooks with the account's secret key.
        self._webhook_secret = (webhook_secret or secret_key).encode()
        self._secret_key = secret_key

    async def verify_transaction(self, reference: str) -> dict | None:
        """Ask the provider what it actually collected for this reference.

        A signed webhook proves the event came from Paystack; it does not prove
        the amount in it is the amount we asked for. This is the second source
        of truth, queried server-side, and it is required before crediting.
        """
        import httpx

        async with httpx.AsyncClient(
            base_url="https://api.paystack.co",
            headers={"Authorization": f"Bearer {self._secret_key}"},
            timeout=15,
        ) as client:
            response = await client.get(f"/transaction/verify/{reference}")
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        if not payload.get("status"):
            return None
        data = payload.get("data") or {}
        return {
            "status": str(data.get("status", "")),
            "amount": data.get("amount"),
            "currency": str(data.get("currency", "")).upper(),
            "reference": str(data.get("reference", "")),
        }

    def verify_webhook(self, body: bytes, signature: str) -> PaymentEvent:
        expected = hmac.new(self._webhook_secret, body, hashlib.sha512).hexdigest()
        if not hmac.compare_digest(expected, signature or ""):
            raise AuthenticationError(
                "invalid webhook signature", code="bad_webhook_signature"
            )
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise ValidationError(
                "malformed payment event", code="invalid_payment_event"
            ) from exc

        if payload.get("event") != "charge.success":
            raise ValidationError(
                "unsupported payment event", code="unsupported_payment_event"
            )
        data = payload.get("data") or {}
        metadata = data.get("metadata") or {}
        account_id = metadata.get("account_id")
        reference = data.get("reference")
        currency = str(data.get("currency", "")).upper()
        amount_minor = data.get("amount")
        if not account_id or not reference or not isinstance(amount_minor, int):
            raise ValidationError(
                "payment event is missing required fields", code="invalid_payment_event"
            )
        if not currency:
            raise ValidationError(
                "payment event is missing a currency", code="invalid_payment_event"
            )
        if amount_minor <= 0:
            raise ValidationError(
                "payment amount must be positive", code="invalid_payment_event"
            )
        # The currency is whatever the charge was made in. Conversion to credits
        # happens against the stored checkout expectation, so a KES pack is no
        # longer rejected here and a USD-labelled KES amount cannot become a
        # 130x credit. `amount_micro` is only meaningful for USD charges and is
        # kept for the caps, which are USD-denominated.
        amount_micro = amount_minor * MICRO_PER_USD_CENT if currency == "USD" else 0
        return PaymentEvent(
            provider=self.name,
            reference=str(reference),
            account_id=str(account_id),
            amount_micro=amount_micro,
            currency=currency,
            raw_event="charge.success",
            amount_minor=int(amount_minor),
        )


def get_payment_provider(
    settings: AISettings, *, secret_key: str = ""
) -> PaymentProvider:
    if settings.payment_provider == "fake":
        return FakePaymentProvider(allow=not settings.is_production)
    return PaystackPaymentProvider(secret_key)
