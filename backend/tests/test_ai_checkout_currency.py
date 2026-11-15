"""Credit purchases are priced by our pack table, not by the webhook.

The audit finding this file pins: checkout initialised in KES while the webhook
only accepted USD, so a paid purchase credited nothing — and relabelling the
charge as USD would have credited 130x too much, because credits were derived
from the webhook's own amount.

The invariant these tests enforce: **a charge is worth the pack its reference
was minted for**. Currency, amount and account must match the stored checkout,
the provider must confirm it server-side, and only then is the pack's
``credit_micro`` posted.

Before the fix, ``test_a_signed_kes_charge_credits_the_pack`` failed with
``unsupported_currency`` (and the tampered-amount cases credited the tampered
amount), so this file is a real regression guard rather than a restatement.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest

from app.ai.config import AISettings
from app.ai.errors import ValidationError
from app.ai.keyring import KeyRing
from app.ai.payments import PaystackPaymentProvider
from app.ai.service import Coordinator
from app.ai.store import MemoryStore

ACCOUNT = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
SECRET = "sk_test_unit_not_a_real_key"

#: The pack the console sells for KES. 13,000 minor KES (KSh 130.00) buys the
#: same 5 credits a $0.05 charge would.
PACK_CREDIT_MICRO = 5_000_000
PACK_KES_MINOR = 13_000


def _body(
    *,
    reference: str,
    amount_minor: int = PACK_KES_MINOR,
    currency: str = "KES",
    account: str = ACCOUNT,
) -> bytes:
    return json.dumps(
        {
            "event": "charge.success",
            "data": {
                "reference": reference,
                "amount": amount_minor,
                "currency": currency,
                "metadata": {"account_id": account, "pack_id": "pack-5"},
            },
        }
    ).encode()


def _sign(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha512).hexdigest()


class _StubPaystack(PaystackPaymentProvider):
    """Signature checking for real; ``/transaction/verify`` stubbed."""

    def __init__(self, *, collected: dict[str, dict] | None = None) -> None:
        super().__init__(SECRET)
        self._collected = collected or {}

    async def verify_transaction(self, reference: str) -> dict | None:
        return self._collected.get(reference)


async def _harness(collected: dict[str, dict] | None = None):
    settings = AISettings(
        environment="development",
        api_key_pepper="unit-test-pepper-not-a-real-secret",
        payment_provider="paystack",
        payments_live=True,
        # Both accounts are live-enabled so the account-mismatch case reaches the
        # checkout comparison instead of stopping at the allowlist.
        payments_live_allowlist=f"{ACCOUNT},{OTHER}",
        rate_limit_per_minute=10_000,
        rate_limit_burst=10_000,
    )
    store = MemoryStore(settings)
    await store.init()
    coordinator = Coordinator(
        store=store,
        keyring=KeyRing.generate("checkout-currency-test"),
        settings=settings,
        payment_provider=_StubPaystack(collected=collected),
    )
    return SimpleNamespace(store=store, coordinator=coordinator, settings=settings)


async def _checkout(env, reference: str, **overrides) -> None:
    await env.store.save_checkout(
        reference=reference,
        account_id=overrides.get("account_id", ACCOUNT),
        pack_id="pack-5",
        credit_micro=overrides.get("credit_micro", PACK_CREDIT_MICRO),
        currency=overrides.get("currency", "KES"),
        amount_minor=overrides.get("amount_minor", PACK_KES_MINOR),
    )


def _paid_out(reference: str, amount: int = PACK_KES_MINOR, currency: str = "KES"):
    return {
        reference: {
            "status": "success",
            "amount": amount,
            "currency": currency,
            "reference": reference,
        }
    }


class TestKesCreditsThePack:
    @pytest.mark.asyncio
    async def test_a_signed_kes_charge_credits_the_pack(self):
        """The original bug: a paid KES purchase credited nothing."""
        env = await _harness(_paid_out("tcdnai-kes-1"))
        await _checkout(env, "tcdnai-kes-1")
        body = _body(reference="tcdnai-kes-1")
        result = await env.coordinator.handle_payment_webhook(body, _sign(body))

        assert result["status"] == "credited"
        assert result["amount_micro"] == PACK_CREDIT_MICRO
        assert await env.store.balance_micro(ACCOUNT) == PACK_CREDIT_MICRO

    @pytest.mark.asyncio
    async def test_credits_come_from_the_pack_not_the_charge_amount(self):
        """Credits are not ``amount * something``: the pack is the price.

        A cheap-looking pack (one credit for a large KES amount) must credit one
        credit, which is only true if the amount is never converted.
        """
        env = await _harness(_paid_out("tcdnai-kes-2"))
        await _checkout(env, "tcdnai-kes-2", credit_micro=1_000_000)
        body = _body(reference="tcdnai-kes-2")
        await env.coordinator.handle_payment_webhook(body, _sign(body))
        assert await env.store.balance_micro(ACCOUNT) == 1_000_000


class TestMismatchIsRefused:
    @pytest.mark.asyncio
    async def test_a_tampered_amount_is_refused_and_audited(self):
        env = await _harness(_paid_out("tcdnai-tamper-amount"))
        await _checkout(env, "tcdnai-tamper-amount")
        body = _body(reference="tcdnai-tamper-amount", amount_minor=1)
        with pytest.raises(ValidationError) as exc:
            await env.coordinator.handle_payment_webhook(body, _sign(body))
        assert exc.value.code == "checkout_mismatch"
        assert await env.store.balance_micro(ACCOUNT) == 0
        assert any(e["event"] == "billing.checkout_mismatch" for e in env.store.audit_log)

    @pytest.mark.asyncio
    async def test_a_relabelled_currency_is_refused(self):
        """The 130x case: a KES charge claiming to be USD."""
        env = await _harness(_paid_out("tcdnai-tamper-currency", currency="USD"))
        await _checkout(env, "tcdnai-tamper-currency")
        body = _body(reference="tcdnai-tamper-currency", currency="USD")
        with pytest.raises(ValidationError) as exc:
            await env.coordinator.handle_payment_webhook(body, _sign(body))
        assert exc.value.code == "checkout_mismatch"
        assert await env.store.balance_micro(ACCOUNT) == 0

    @pytest.mark.asyncio
    async def test_a_charge_naming_another_account_is_refused(self):
        env = await _harness(_paid_out("tcdnai-tamper-account"))
        await _checkout(env, "tcdnai-tamper-account")
        body = _body(reference="tcdnai-tamper-account", account=OTHER)
        with pytest.raises(ValidationError) as exc:
            await env.coordinator.handle_payment_webhook(body, _sign(body))
        assert exc.value.code == "checkout_mismatch"
        assert await env.store.balance_micro(ACCOUNT) == 0
        assert await env.store.balance_micro(OTHER) == 0

    @pytest.mark.asyncio
    async def test_an_unknown_reference_is_refused(self):
        """A correctly signed event for a charge we never minted is not a sale."""
        env = await _harness(_paid_out("never-minted"))
        body = _body(reference="never-minted")
        with pytest.raises(ValidationError) as exc:
            await env.coordinator.handle_payment_webhook(body, _sign(body))
        assert exc.value.code == "unknown_checkout"
        assert await env.store.balance_micro(ACCOUNT) == 0

    @pytest.mark.asyncio
    async def test_a_provider_that_does_not_confirm_the_charge_is_refused(self):
        """Signed webhook + matching fields is still not enough on its own."""
        env = await _harness({})  # verify_transaction returns None
        await _checkout(env, "tcdnai-unconfirmed")
        body = _body(reference="tcdnai-unconfirmed")
        with pytest.raises(ValidationError) as exc:
            await env.coordinator.handle_payment_webhook(body, _sign(body))
        assert exc.value.code == "payment_not_verified"
        assert await env.store.balance_micro(ACCOUNT) == 0

    @pytest.mark.asyncio
    async def test_the_provider_must_report_the_same_amount(self):
        """The provider is the second source of truth, not a rubber stamp."""
        env = await _harness(_paid_out("tcdnai-short-paid", amount=100))
        await _checkout(env, "tcdnai-short-paid")
        body = _body(reference="tcdnai-short-paid")
        with pytest.raises(ValidationError) as exc:
            await env.coordinator.handle_payment_webhook(body, _sign(body))
        assert exc.value.code == "payment_not_verified"
        assert await env.store.balance_micro(ACCOUNT) == 0


class TestReplay:
    @pytest.mark.asyncio
    async def test_a_replayed_webhook_credits_once(self):
        env = await _harness(_paid_out("tcdnai-replay"))
        await _checkout(env, "tcdnai-replay")
        body = _body(reference="tcdnai-replay")
        first = await env.coordinator.handle_payment_webhook(body, _sign(body))
        second = await env.coordinator.handle_payment_webhook(body, _sign(body))
        assert first["status"] == "credited"
        assert second["duplicate"] is True
        assert await env.store.balance_micro(ACCOUNT) == PACK_CREDIT_MICRO

    @pytest.mark.asyncio
    async def test_a_second_event_for_the_same_reference_cannot_add_credits(self):
        """Ledger idempotency is per reference, so no second posting is possible."""
        env = await _harness(_paid_out("tcdnai-twice"))
        await _checkout(env, "tcdnai-twice")
        body = _body(reference="tcdnai-twice")
        await env.coordinator.handle_payment_webhook(body, _sign(body))
        # Same reference, different (still valid-looking) body.
        other = _body(reference="tcdnai-twice", amount_minor=PACK_KES_MINOR)
        await env.coordinator.handle_payment_webhook(other, _sign(other))
        assert await env.store.balance_micro(ACCOUNT) == PACK_CREDIT_MICRO
