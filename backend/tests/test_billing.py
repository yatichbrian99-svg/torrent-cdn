"""
Billing tests for the Paystack (Kenya) integration.

Paystack is used because Stripe does not support merchant accounts registered
in Kenya. The integration keeps the same API surface as the old Stripe one:

  * POST /billing/create-checkout -> Paystack transaction/initialize against a
    recurring plan; returns the hosted authorization_url.
  * POST /billing/webhook -> HMAC-SHA512 signed (x-paystack-signature); only a
    SUCCESSFUL subscription charge (charge.success with a `plan` object whose
    plan_code maps to a configured plan) upgrades the user's plan.

Security gates under test (regression for the free-upgrade bypass):
  * failed charge  -> no plan granted
  * one-time charge (no `plan`) -> no plan granted
  * unknown plan_code -> no plan granted
  * malformed/missing user_id metadata -> ignored, never 500s (Paystack retries)
  * bad signature -> 400
  * duplicate event -> idempotent, no double-write
"""
import hashlib
import hmac
import json
import logging
from unittest.mock import MagicMock
from uuid import UUID

import httpx

from app.config import get_settings

USER_ID = UUID("11111111-1111-4111-8111-111111111111")


def _sign(payload: bytes, secret: str) -> str:
    """Paystack webhook signature: HMAC-SHA512 hex of the raw body keyed by the
    Paystack SECRET key."""
    return hmac.new(secret.encode(), payload, hashlib.sha512).hexdigest()


class TestCreateCheckout:
    """POST /billing/create-checkout proxies to Paystack and returns the hosted
    authorization_url."""

    URL = "/billing/create-checkout"

    def _fake_post(self, body):
        """Async stand-in for httpx.AsyncClient.post returning a Paystack-style
        success response. The response object is a plain MagicMock because
        httpx responses are synchronous (.json(), .text, .status_code)."""
        resp = MagicMock()
        resp.status_code = 200
        resp.text = json.dumps(body)
        resp.json.return_value = body

        calls = {}

        async def _post(self, *args, **kwargs):
            calls["args"] = args
            calls["kwargs"] = kwargs
            return resp

        return _post, resp, calls

    def test_invalid_plan_rejected(self, client, auth_headers, mock_conn):
        resp = client.post(self.URL, json={"plan": "platinum"}, headers=auth_headers)
        assert resp.status_code == 400

    def test_free_plan_rejected(self, client, auth_headers, mock_conn):
        """The free tier has no Paystack plan — it must not start a checkout."""
        resp = client.post(self.URL, json={"plan": "free"}, headers=auth_headers)
        assert resp.status_code == 400

    def test_checkout_returns_paystack_url(self, client, auth_headers, mock_conn, monkeypatch):
        from app.config import get_settings
        settings = get_settings()
        mock_conn.fetchrow.return_value = {"email": "user@example.com"}

        fake_post, _, calls = self._fake_post({
            "status": True,
            "data": {"authorization_url": "https://checkout.paystack.com/xyz"},
        })
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(self.URL, json={"plan": "pro"}, headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json()["url"] == "https://checkout.paystack.com/xyz"

        # The initialize body must target the configured plan code and carry
        # the user_id + plan metadata the webhook later trusts.
        body = calls["kwargs"]["json"]
        assert body["email"] == "user@example.com"
        assert body["plan"] == settings.paystack_plan_pro
        assert body["amount"] == settings.paystack_amount_pro
        assert body["currency"] == settings.paystack_currency
        assert body["metadata"] == {"user_id": str(USER_ID), "plan": "pro"}
        assert body["callback_url"].endswith("/billing?success=true")

    def test_a_checkout_url_outside_paystack_is_refused(
        self, client, auth_headers, mock_conn, monkeypatch
    ):
        """The browser is redirected to whatever the provider returns, so the
        URL is validated: https + an allowlisted Paystack host. An off-host or
        plain-http value is a provider compromise / MITM symptom (the response
        is signed by TLS, not by the body), and handing it to a browser would
        turn our checkout into an open redirect."""
        mock_conn.fetchrow.return_value = {"email": "user@example.com"}

        for hostile in (
            "http://checkout.paystack.com/xyz",  # downgraded scheme
            "https://paystack.evil.example/xyz",  # lookalike host
            "https://checkout.paystack.com.evil.example/xyz",  # suffix confusion
            "https://user:pass@evil.example/xyz",  # credentials smuggling
        ):
            fake_post, _, _ = self._fake_post(
                {"status": True, "data": {"authorization_url": hostile}}
            )
            monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
            resp = client.post(self.URL, json={"plan": "pro"}, headers=auth_headers)
            assert resp.status_code == 502, hostile
            assert "url" not in resp.json(), hostile

    def test_paystack_error_returns_502(self, client, auth_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.return_value = {"email": "user@example.com"}

        async def _raise(self, *args, **kwargs):
            raise httpx.ConnectError("paystack down")

        monkeypatch.setattr(httpx.AsyncClient, "post", _raise)
        resp = client.post(self.URL, json={"plan": "pro"}, headers=auth_headers)
        assert resp.status_code == 502

    def test_paystack_status_false_returns_502(self, client, auth_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.return_value = {"email": "user@example.com"}
        fake_post, _, _ = self._fake_post({"status": False, "message": "nope"})
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(self.URL, json={"plan": "pro"}, headers=auth_headers)
        assert resp.status_code == 502


class TestPaystackWebhookPaymentGate:
    """The billing webhook must only grant a plan when a subscription charge
    actually succeeded — a failed charge or a one-time payment is a free-upgrade
    bypass."""

    URL = "/billing/webhook"

    def _post(self, client, event_dict, secret=None):
        from app.config import get_settings
        secret = secret or get_settings().paystack_secret_key
        body = json.dumps(event_dict).encode()
        return client.post(
            self.URL,
            content=body,
            headers={
                "x-paystack-signature": _sign(body, secret),
                "content-type": "application/json",
            },
        )

    @staticmethod
    def _plan_updates(mock_conn) -> list:
        """Only the plan-granting statements.

        The handler also writes the durable event marker (R-10), so "execute was
        called once" is no longer the same claim as "the plan was granted once".
        """
        return [
            call for call in mock_conn.execute.call_args_list
            if "UPDATE users SET plan" in str(call.args[0])
        ]

    def test_bad_signature_rejected(self, client, mock_conn):
        resp = client.post(
            self.URL,
            content=b"{}",
            headers={"x-paystack-signature": "bogus"},
        )
        assert resp.status_code == 400
        assert "Invalid webhook signature" in resp.json()["detail"]
        assert self._plan_updates(mock_conn) == []

    def test_failed_charge_does_not_grant_plan(self, client, mock_conn):
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_failed",
                "status": "failed",
                "amount": get_settings().paystack_amount_pro,
                "currency": get_settings().paystack_currency,
                "plan": {"plan_code": "PLN_pro"},
                "metadata": {"user_id": str(USER_ID), "plan": "pro"},
            },
        })
        assert resp.status_code == 200
        assert "not successful" in resp.json()["detail"]
        assert self._plan_updates(mock_conn) == []  # plan NOT upgraded

    def test_one_time_charge_ignored(self, client, mock_conn):
        """A one-time charge has no `plan` object — not a subscription."""
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_onetime",
                "status": "success",
                "metadata": {"user_id": str(USER_ID)},
            },
        })
        assert resp.status_code == 200
        assert "Not a subscription charge" in resp.json()["detail"]
        assert self._plan_updates(mock_conn) == []

    def test_unknown_plan_code_ignored(self, client, mock_conn):
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_unknown",
                "status": "success",
                "plan": {"plan_code": "PLN_not_configured"},
                "metadata": {"user_id": str(USER_ID)},
            },
        })
        assert resp.status_code == 200
        assert "Not a subscription charge" in resp.json()["detail"]
        assert self._plan_updates(mock_conn) == []

    def test_missing_user_id_metadata_ignored(self, client, mock_conn):
        from app.config import get_settings
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_nouser",
                "status": "success",
                "amount": get_settings().paystack_amount_pro,
                "currency": get_settings().paystack_currency,
                "plan": {"plan_code": get_settings().paystack_plan_pro},
            },
        })
        assert resp.status_code == 200
        assert "user_id" in resp.json()["detail"].lower()
        assert self._plan_updates(mock_conn) == []

    def test_malformed_user_id_metadata_ignored(self, client, mock_conn):
        """A bad user_id in metadata must not 500 the webhook (Paystack retries)."""
        from app.config import get_settings
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_bad",
                "status": "success",
                "amount": get_settings().paystack_amount_pro,
                "currency": get_settings().paystack_currency,
                "plan": {"plan_code": get_settings().paystack_plan_pro},
                "metadata": {"user_id": "not-a-uuid", "plan": "pro"},
            },
        })
        assert resp.status_code == 200
        assert "invalid user_id" in resp.json()["detail"].lower()
        assert self._plan_updates(mock_conn) == []

    def test_successful_subscription_charge_grants_plan(self, client, mock_conn, caplog):
        """A settled subscription charge upgrades the plan — the plan_code from
        Paystack's own charge object (not client metadata) is authoritative."""
        caplog.set_level(logging.INFO, logger="app.routes.billing")
        from app.config import get_settings
        settings = get_settings()
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_ok",
                "status": "success",
                "amount": settings.paystack_amount_pro,
                "currency": settings.paystack_currency,
                "plan": {"plan_code": settings.paystack_plan_pro},
                "metadata": {"user_id": str(USER_ID), "plan": "pro"},
            },
        })
        assert resp.status_code == 200
        updates = self._plan_updates(mock_conn)
        assert len(updates) == 1
        args = updates[0].args
        assert args[1] == "pro"
        assert args[2] == USER_ID

        # The grant is logged at INFO so a live run has a positive record to
        # compare a replay against — user, plan and event id, nothing else.
        grants = [
            r.getMessage() for r in caplog.records if "plan granted from webhook" in r.getMessage()
        ]
        assert len(grants) == 1, [r.getMessage() for r in caplog.records]
        assert str(USER_ID) in grants[0] and "pro" in grants[0] and "ch_ok" in grants[0]
        assert "@" not in grants[0], "no email in the grant log line"

    def test_a_charge_that_does_not_match_the_plan_price_is_refused(
        self, client, mock_conn
    ):
        """R-10: a valid signature proves the SENDER, not the amount.

        A signed event naming the pro plan but paying KES 1 is exactly what a
        test charge, a prorated invoice or a mis-set plan key produces; granting
        on the plan_code alone would hand out the tier for the wrong money.
        """
        from app.config import get_settings
        settings = get_settings()
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_underpaid",
                "status": "success",
                "amount": 100,  # KES 1, not the pro price
                "currency": settings.paystack_currency,
                "plan": {"plan_code": settings.paystack_plan_pro},
                "metadata": {"user_id": str(USER_ID), "plan": "pro"},
            },
        })
        assert resp.status_code == 400
        assert "does not match" in resp.json()["detail"]
        assert self._plan_updates(mock_conn) == []

    def test_a_charge_in_another_currency_is_refused(self, client, mock_conn):
        from app.config import get_settings
        settings = get_settings()
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_wrong_currency",
                "status": "success",
                "amount": settings.paystack_amount_pro,
                "currency": settings.paystack_currency + "x",
                "plan": {"plan_code": settings.paystack_plan_pro},
                "metadata": {"user_id": str(USER_ID), "plan": "pro"},
            },
        })
        assert resp.status_code == 400
        assert self._plan_updates(mock_conn) == []

    def test_a_missing_amount_is_refused(self, client, mock_conn):
        """Absent is not the same as matching — never treat 'unknown' as paid."""
        from app.config import get_settings
        settings = get_settings()
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_no_amount",
                "status": "success",
                "currency": settings.paystack_currency,
                "plan": {"plan_code": settings.paystack_plan_pro},
                "metadata": {"user_id": str(USER_ID), "plan": "pro"},
            },
        })
        assert resp.status_code == 400
        assert self._plan_updates(mock_conn) == []

    def test_the_event_marker_is_persisted_for_a_flushed_redis(
        self, client, mock_conn, mock_redis
    ):
        """R-10: idempotency outlives Redis — the marker also lands in Postgres."""
        from app.config import get_settings
        settings = get_settings()
        mock_conn.fetchval.return_value = None  # not seen in Postgres either
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_marker",
                "status": "success",
                "amount": settings.paystack_amount_pro,
                "currency": settings.paystack_currency,
                "plan": {"plan_code": settings.paystack_plan_pro},
                "metadata": {"user_id": str(USER_ID), "plan": "pro"},
            },
        })
        assert resp.status_code == 200
        statements = [str(c.args[0]) for c in mock_conn.execute.call_args_list]
        assert any("INSERT INTO webhook_events" in sql for sql in statements), statements

    def test_non_charge_event_ignored(self, client, mock_conn):
        """Other Paystack events (invoice.create, subscription.create, ...)
        must not grant plans — only a successful charge does."""
        resp = self._post(client, {
            "event": "invoice.create",
            "data": {
                "id": "inv_1",
                "status": "success",
                "amount": get_settings().paystack_amount_pro,
                "currency": get_settings().paystack_currency,
                "plan": {"plan_code": "PLN_pro"},
                "metadata": {"user_id": str(USER_ID), "plan": "pro"},
            },
        })
        assert resp.status_code == 200
        assert resp.json()["detail"] == "Webhook received"
        assert self._plan_updates(mock_conn) == []

    def test_malformed_json_rejected(self, client, mock_conn):
        """A well-signed but non-JSON body is a 400, not a 500."""
        from app.config import get_settings
        body = b"not json at all"
        resp = client.post(
            self.URL,
            content=body,
            headers={
                "x-paystack-signature": _sign(body, get_settings().paystack_secret_key),
                "content-type": "application/json",
            },
        )
        assert resp.status_code == 400
        assert "Invalid JSON payload" in resp.json()["detail"]
        assert self._plan_updates(mock_conn) == []

    def test_plan_code_is_authoritative_over_metadata(self, client, mock_conn):
        """The granted tier comes from Paystack's own charge.plan.plan_code,
        never from the (backend-set, but informational) metadata.plan."""
        from app.config import get_settings
        settings = get_settings()
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_auth",
                "status": "success",
                "amount": settings.paystack_amount_pro,
                "currency": settings.paystack_currency,
                "plan": {"plan_code": settings.paystack_plan_pro},
                # metadata says business — must be ignored
                "metadata": {"user_id": str(USER_ID), "plan": "business"},
            },
        })
        assert resp.status_code == 200
        updates = self._plan_updates(mock_conn)
        assert len(updates) == 1
        assert updates[0].args[1] == "pro"

    def test_duplicate_event_is_idempotent(self, client, mock_conn, mock_redis):
        """Redis marks an event id as processed for 24h — a retried delivery of
        the same charge must not re-run (or double-write)."""
        from app.config import get_settings
        mock_redis.get.return_value = "1"  # already processed
        resp = self._post(client, {
            "event": "charge.success",
            "data": {
                "id": "ch_dup",
                "status": "success",
                "amount": get_settings().paystack_amount_pro,
                "currency": get_settings().paystack_currency,
                "plan": {"plan_code": get_settings().paystack_plan_pro},
                "metadata": {"user_id": str(USER_ID), "plan": "pro"},
            },
        })
        assert resp.status_code == 200
        assert resp.json()["detail"] == "Already processed"
        assert self._plan_updates(mock_conn) == []


class TestPlanEndingEvents:
    """A plan must end when the customer stops paying.

    Only ``charge.success`` ever wrote ``users.plan``, so a cancelled, failed or
    disputed subscription kept its entitlements forever. These tests pin the
    events that now end it, and the difference between "end now" and "end when
    the paid period runs out".
    """

    URL = "/billing/webhook"

    def _post(self, client, event_dict):
        from app.config import get_settings

        body = json.dumps(event_dict).encode()
        return client.post(
            self.URL,
            content=body,
            headers={
                "x-paystack-signature": _sign(
                    body, get_settings().paystack_secret_key
                ),
                "content-type": "application/json",
            },
        )

    @staticmethod
    def _updates(mock_conn):
        """The per-user downgrade only — not the global expiry sweep."""
        return [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE users SET plan = CASE WHEN" in c.args[0]
        ]

    def test_subscription_disable_ends_the_plan_now(self, client, mock_conn):
        resp = self._post(
            client,
            {
                "event": "subscription.disable",
                "data": {
                    "id": "sub_evt_1",
                    "metadata": {"user_id": str(USER_ID)},
                    "subscription": {"subscription_code": "SUB_x"},
                },
            },
        )
        assert resp.status_code == 200
        updates = self._updates(mock_conn)
        assert len(updates) == 1
        assert "plan = CASE WHEN" in updates[0].args[0]
        assert updates[0].args[1] == USER_ID

    def test_failed_invoice_ends_the_plan_now(self, client, mock_conn):
        resp = self._post(
            client,
            {
                "event": "invoice.payment_failed",
                "data": {
                    "id": "inv_evt_1",
                    "metadata": {"user_id": str(USER_ID)},
                },
            },
        )
        assert resp.status_code == 200
        assert len(self._updates(mock_conn)) == 1

    def test_failed_charge_ends_the_plan_now(self, client, mock_conn):
        resp = self._post(
            client,
            {
                "event": "charge.failed",
                "data": {"id": "ch_evt_1", "metadata": {"user_id": str(USER_ID)}},
            },
        )
        assert resp.status_code == 200
        assert len(self._updates(mock_conn)) == 1

    def test_dispute_ends_the_plan_now(self, client, mock_conn):
        resp = self._post(
            client,
            {
                "event": "charge.dispute.create",
                "data": {"id": "dsp_evt_1", "metadata": {"user_id": str(USER_ID)}},
            },
        )
        assert resp.status_code == 200
        assert len(self._updates(mock_conn)) == 1

    def test_not_renew_keeps_access_until_the_paid_period_ends(self, client, mock_conn):
        """The customer already paid for this period — defer, do not revoke."""
        resp = self._post(
            client,
            {
                "event": "subscription.not_renew",
                "data": {
                    "id": "sub_evt_2",
                    "metadata": {"user_id": str(USER_ID)},
                    "subscription": {"next_payment_date": "2099-01-01T00:00:00.000Z"},
                },
            },
        )
        assert resp.status_code == 200
        updates = self._updates(mock_conn)
        assert len(updates) == 1
        when = updates[0].args[2]
        assert when.year == 2099  # deferred to the paid period end, not now

    def test_not_renew_without_a_date_does_not_defer_forever(self, client, mock_conn):
        resp = self._post(
            client,
            {
                "event": "subscription.not_renew",
                "data": {"id": "sub_evt_3", "metadata": {"user_id": str(USER_ID)}},
            },
        )
        assert resp.status_code == 200
        updates = self._updates(mock_conn)
        assert updates and updates[0].args[2].year != 2099

    def test_the_downgrade_is_guarded_so_a_retry_is_a_noop(self, client, mock_conn):
        """Idempotent by construction: the UPDATE only touches a non-free plan."""
        event = {
            "event": "subscription.disable",
            "data": {"id": "sub_evt_4", "metadata": {"user_id": str(USER_ID)}},
        }
        for _ in range(2):
            resp = self._post(client, event)
            assert resp.status_code == 200
        updates = self._updates(mock_conn)
        assert len(updates) == 2
        assert all("plan <> 'free'" in u.args[0] for u in updates)

    def test_an_event_with_no_identifiable_account_is_ignored(self, client, mock_conn):
        resp = self._post(
            client,
            {"event": "subscription.disable", "data": {"id": "sub_evt_5"}},
        )
        assert resp.status_code == 200
        assert resp.json()["detail"] == "Unknown account, ignoring"
        assert self._updates(mock_conn) == []

    def test_the_customer_email_path_resolves_the_account(self, client, mock_conn):
        """Subscription events often carry only the customer's email."""
        mock_conn.fetchval.return_value = USER_ID
        resp = self._post(
            client,
            {
                "event": "subscription.disable",
                "data": {
                    "id": "sub_evt_6",
                    "customer": {"email": "User@Example.com"},
                },
            },
        )
        assert resp.status_code == 200
        assert len(self._updates(mock_conn)) == 1

    def test_the_expiry_sweep_only_touches_ended_periods(self, client, mock_conn):
        """The startup sweep is what actually applies a deferred downgrade."""
        import asyncio

        from app.routes.billing import downgrade_expired_plans

        asyncio.run(downgrade_expired_plans())
        sweeps = [
            c for c in mock_conn.execute.call_args_list
            if "plan_ends_at IS NOT NULL AND plan_ends_at <= NOW()" in c.args[0]
        ]
        assert len(sweeps) == 1
