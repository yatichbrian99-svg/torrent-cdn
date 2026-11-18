"""Review F-05: repairing a paid-but-not-granted charge, safely.

A `charge.success` whose amount or currency does not match the plan is refused
and its event id recorded, so Paystack's retries stop. That is right for a
forgery and for a price mismatch — a retry cannot fix either — but it leaves a
customer who really paid without the plan, and the only recovery was editing the
database by hand.

`POST /billing/admin/reconcile` is that recovery. Three properties matter, and
each has its own failure mode:

* **authority** — only an admin *session* may call it (the same rule as every
  other money action: an API key is refused before any admin lookup), and the
  payment is re-verified against Paystack rather than taken from a webhook;
* **exactly once** — the reference is claimed with a unique insert, so a double
  click, a retry, or two admins racing produce one grant;
* **audit** — the actor, the amount paid and the amount the plan expects are
  recorded, because this is money moving without the normal path.
"""
from __future__ import annotations

import logging

import pytest

from app.routes import billing as billing_route
from app.security_events import recent
from app.security_events import record as record_event  # noqa: F401  (isort parity)

REFERENCE = "ref_f05_reconcile"
USER_ID = "44444444-4444-4444-8444-444444444444"


def _verified(**over):
    data = {
        "status": "success",
        "reference": REFERENCE,
        "amount": 400000,
        "currency": "KES",
        "plan": {"plan_code": "PLN_pro_monthly"},
        "metadata": {"user_id": USER_ID},
    }
    data.update(over)
    return data


@pytest.fixture(autouse=True)
def _admin_ok(monkeypatch, admin_user_id):
    """The admin lookup is a DB read; stub it so fetchrow() is the route's alone."""
    from app.routes import admin as admin_route

    async def _assert_admin(user_id):
        return admin_user_id

    monkeypatch.setattr(admin_route, "_assert_admin", _assert_admin)


@pytest.fixture()
def paystack(monkeypatch):
    """Replace the provider call; the route must not reach the network in tests."""
    state = {"data": _verified(), "calls": 0}

    async def _verify(reference):
        state["calls"] += 1
        state["reference"] = reference
        return state["data"]

    monkeypatch.setattr(billing_route, "_verify_transaction", _verify)
    return state


class TestAuthority:
    def test_a_non_admin_session_is_refused(self, client, mock_conn, mock_redis, paystack):
        from uuid import UUID

        mock_conn.fetchrow.return_value = {"user_id": UUID(USER_ID), "is_admin": False}
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": REFERENCE},
            headers={"Authorization": "Bearer not-an-admin"},
        )
        assert resp.status_code in (401, 403), resp.text
        assert paystack["calls"] == 0, "no provider call before the admin check"

    def test_an_admin_api_key_is_refused(self, client, mock_conn, admin_user_id, paystack):
        """A `tcdn_` key is the credential most likely to sit in a script."""
        mock_conn.fetchrow.return_value = {"user_id": admin_user_id, "is_admin": True}
        resp = client.post(
            "/billing/admin/reconcile",
            json={"reference": REFERENCE},
            headers={"Authorization": "Bearer tcdn_" + "A" * 43},
        )
        assert resp.status_code == 403, resp.text
        assert "session token" in resp.json()["detail"]
        assert paystack["calls"] == 0


class TestProviderIsTheAuthority:
    def test_an_unknown_reference_is_refused(self, client, mock_conn, mock_redis, admin_headers, paystack):
        paystack["data"] = None
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": REFERENCE}, headers=admin_headers
        )
        assert resp.status_code == 404, resp.text

    def test_a_charge_that_did_not_succeed_is_refused(
        self, client, mock_conn, mock_redis, admin_headers, paystack
    ):
        paystack["data"] = _verified(status="failed")
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": REFERENCE}, headers=admin_headers
        )
        assert resp.status_code == 409, resp.text

    def test_a_charge_for_a_plan_we_do_not_sell_is_refused(
        self, client, mock_conn, mock_redis, admin_headers, paystack
    ):
        paystack["data"] = _verified(plan={"plan_code": "PLN_someone_elses"})
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": REFERENCE}, headers=admin_headers
        )
        assert resp.status_code == 409, resp.text

    def test_a_charge_without_a_user_id_is_refused(
        self, client, mock_conn, mock_redis, admin_headers, paystack
    ):
        paystack["data"] = _verified(metadata={})
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": REFERENCE}, headers=admin_headers
        )
        assert resp.status_code == 409, resp.text


class TestExactlyOnce:
    def test_the_first_call_grants_and_audits(
        self, client, mock_conn, mock_redis, admin_headers, admin_user_id, paystack, caplog
    ):
        caplog.set_level(logging.INFO, logger="app.routes.billing")
        mock_conn.fetchrow.side_effect = [
            {"id": 1},                       # the claim insert RETURNING id
            {"id": USER_ID},                 # the users UPDATE ... RETURNING id
        ]
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": REFERENCE}, headers=admin_headers
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["granted"] is True and body["already_reconciled"] is False
        assert body["tier"] == "pro"
        assert body["expected_amount"] == 400000
        assert body["amount_minor"] == 400000

        # The claim is a single statement: unique reference + no-op on conflict,
        # so concurrency and retries cannot both grant.
        claim_sql = str(mock_conn.fetchrow.call_args_list[0].args[0])
        assert "INSERT INTO billing_reconciliations" in claim_sql
        assert "ON CONFLICT (reference) DO NOTHING" in claim_sql
        assert "RETURNING id" in claim_sql

        events = [e for e in recent(50) if e["type"] == "billing_reconciled"]
        assert events, "a hand grant must appear in the security-event feed"
        assert "pro" in events[0]["detail"] and REFERENCE in events[0]["detail"]

        # Positive record of the grant in the log, by user/plan/reference — the
        # reference is what a later audit or a second call is checked against.
        grants = [
            r.getMessage() for r in caplog.records if "plan granted by reconcile" in r.getMessage()
        ]
        assert len(grants) == 1, [r.getMessage() for r in caplog.records]
        assert USER_ID in grants[0] and "pro" in grants[0] and REFERENCE in grants[0]

    def test_a_second_call_does_not_grant_again(
        self, client, mock_conn, mock_redis, admin_headers, paystack
    ):
        """The claim comes back empty — the reference is already reconciled."""
        mock_conn.fetchrow.side_effect = [
            None,                            # ON CONFLICT DO NOTHING returned nothing
            {"tier": "pro", "reconciled_at": "2026-11-16T10:00:00Z"},
        ]
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": REFERENCE}, headers=admin_headers
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["granted"] is False and body["already_reconciled"] is True
        assert body["reconciled_at"] == "2026-11-16T10:00:00Z"

        sqls = [str(c.args[0]) for c in mock_conn.fetchrow.call_args_list]
        assert not any("UPDATE users SET plan" in s for s in sqls), sqls

    def test_an_unknown_user_rolls_the_claim_back(
        self, client, mock_conn, mock_redis, admin_headers, paystack
    ):
        """The transaction is the unit: no claim without the grant.

        Otherwise a typo'd metadata user_id would burn the reference and the
        real customer could never be reconciled.
        """
        mock_conn.fetchrow.side_effect = [{"id": 1}, None]
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": REFERENCE}, headers=admin_headers
        )
        assert resp.status_code == 404, resp.text
        # The claim is inside `async with conn.transaction()`, so Postgres undoes
        # it when the request raises; the mock only records that the block ran.
        assert mock_conn.transaction.called


class TestInputValidation:
    def test_an_empty_reference_is_a_400(self, client, mock_conn, mock_redis, admin_headers, paystack):
        resp = client.post(
            "/billing/admin/reconcile", json={"reference": "   "}, headers=admin_headers
        )
        assert resp.status_code == 400, resp.text
        assert paystack["calls"] == 0
