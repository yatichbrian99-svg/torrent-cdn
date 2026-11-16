"""
Payout tests for the Paystack Transfers API (Kenya, M-PESA). Admin-only.

  * POST /billing/payouts/recipients       -> Paystack transferrecipient (mobile_money
                                             / MPESA); recipient_code stored locally.
  * DELETE /billing/payouts/recipients/{c} -> Paystack deactivate + local soft-deactivate.
  * POST /billing/payouts                  -> Paystack transfer (source=balance); amount
                                             converted KES -> cents; transfer stored.
  * GET /billing/payouts/{transfer_code}   -> Paystack transfer/{code}; local status refreshed.
  * GET /billing/payouts/balance           -> Paystack balance for the configured currency.
  * POST /billing/webhook (transfer.*)     -> transfer.success/failed/reversed update the
                                             local payout status + notify the creating admin.

Security gates under test:
  * every payout endpoint requires admin (403 for non-admins)
  * an admin can only pay a recipient that exists (and is active) locally
  * minimum transfer amount enforced BEFORE calling Paystack (KES 10 = 1000 cents)
  * transfer webhooks NEVER grant a plan (regression against the free-upgrade bypass)
"""
import hashlib
import hmac
import json
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import UUID

import asyncpg
import httpx

UniqueViolationError = asyncpg.exceptions.UniqueViolationError

ADMIN_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
NOW = datetime.now(UTC)

RECIPIENT_ROW = {
    "recipient_code": "RCP_abc",
    "name": "Jane M",
    "account_number": "254712345678",
    "bank_code": "MPESA",
    "bank_name": "M-PESA",
    "type": "mobile_money",
    "currency": "KES",
    "active": True,
    "created_at": NOW,
}

PAYOUT_ROW = {
    "transfer_code": "TRF_123",
    "recipient_code": "RCP_abc",
    "recipient_name": "Jane M",
    "amount_cents": 50000,
    "currency": "KES",
    "reason": "test payout",
    "status": "pending",
    "reference": "ref-1",
    "created_at": NOW,
    "updated_at": NOW,
}


def _sign(payload: bytes, secret: str) -> str:
    """Paystack webhook signature: HMAC-SHA512 hex of the raw body keyed by the
    Paystack SECRET key."""
    return hmac.new(secret.encode(), payload, hashlib.sha512).hexdigest()


class TestPayoutsRequireAdmin:
    """Every payout endpoint is admin-only — a regular user gets 403."""

    def test_endpoints_require_admin(self, client, auth_headers, mock_conn):
        # Non-admin: require_admin's fetchrow returns None -> 403.
        mock_conn.fetchrow.return_value = None

        for method, url in [
            ("GET", "/billing/payouts/balance"),
            ("GET", "/billing/payouts"),
            ("GET", "/billing/payouts/recipients"),
            ("POST", "/billing/payouts/recipients"),
            ("DELETE", "/billing/payouts/recipients/RCP_abc"),
            ("POST", "/billing/payouts"),
            ("GET", "/billing/payouts/TRF_123"),
        ]:
            resp = client.request(method, url, json={} if method == "POST" else None, headers=auth_headers)
            assert resp.status_code == 403, f"{method} {url} should be admin-only"


class TestCreateRecipient:
    URL = "/billing/payouts/recipients"

    def _fake_post(self, body):
        resp = MagicMock()
        resp.status_code = 200
        resp.text = json.dumps(body)
        resp.json.return_value = body
        calls = {}

        async def _post(self, *args, **kwargs):
            calls["args"] = args
            calls["kwargs"] = kwargs
            return resp

        return _post, calls

    def test_recipient_type_bank_code_currency_pinned(self, client, admin_headers, mock_conn, monkeypatch):
        """Only the supported M-PESA / KES combination is accepted — a crafted
        NGN / nuban recipient is rejected at the API boundary (422)."""
        mock_conn.fetchrow.return_value = {"is_admin": True}

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called for an invalid recipient")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        for bad in (
            {"name": "X", "account_number": "254712345678", "type": "nuban"},
            {"name": "X", "account_number": "254712345678", "bank_code": "058"},
            {"name": "X", "account_number": "254712345678", "currency": "NGN"},
        ):
            resp = client.post(self.URL, json=bad, headers=admin_headers)
            assert resp.status_code == 422, f"{bad} must be rejected"

    def test_rejects_control_characters_before_paystack(self, client, admin_headers, mock_conn, monkeypatch):
        """A NUL in name/account_number cannot be stored in Postgres, so it must
        be a 400 at the boundary — and BEFORE Paystack, otherwise we'd create a
        remote recipient we can never persist locally."""
        mock_conn.fetchrow.return_value = {"is_admin": True}

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called for an invalid recipient")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        for bad in (
            {"name": "bad\x00name", "account_number": "254712345678"},
            {"name": "X", "account_number": "2547123\x0045678"},
        ):
            resp = client.post(self.URL, json=bad, headers=admin_headers)
            assert resp.status_code == 400, bad
            assert "control characters" in resp.json()["detail"]
        # Only require_admin touched the DB — one admin lookup per request, and
        # no recipient INSERT behind any of them.
        assert mock_conn.fetchrow.await_count == 2

    def test_creates_recipient_on_paystack_and_stores(self, client, admin_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.side_effect = [
            {"is_admin": True},  # require_admin
            dict(RECIPIENT_ROW),  # INSERT ... RETURNING *
        ]

        fake_post, calls = self._fake_post({
            "status": True,
            "data": {
                "recipient_code": "RCP_abc",
                "details": {"bank_name": "M-PESA"},
            },
        })
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(
            self.URL,
            json={"name": "Jane M", "account_number": "254712345678"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["recipient_code"] == "RCP_abc"
        assert body["bank_name"] == "M-PESA"
        assert body["active"] is True

        # The Paystack request must be a mobile_money / MPESA recipient in KES.
        payload = calls["kwargs"]["json"]
        assert payload["type"] == "mobile_money"
        assert payload["bank_code"] == "MPESA"
        assert payload["currency"] == "KES"
        assert payload["account_number"] == "254712345678"

        # Stored locally with the admin as creator (INSERT used fetchrow RETURNING *).
        inserts = [
            c for c in mock_conn.fetchrow.call_args_list
            if "INSERT INTO payout_recipients" in c.args[0]
        ]
        assert len(inserts) == 1
        params = inserts[0].args[1:]
        assert params[0] == "RCP_abc"  # recipient_code
        assert params[-1] == ADMIN_ID  # created_by

    def test_paystack_status_false_returns_502(self, client, admin_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.return_value = {"is_admin": True}
        fake_post, _ = self._fake_post({"status": False, "message": "invalid phone"})
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(
            self.URL,
            json={"name": "Jane M", "account_number": "254712345678"},
            headers=admin_headers,
        )
        assert resp.status_code == 502

    def test_paystack_error_returns_502(self, client, admin_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.return_value = {"is_admin": True}

        async def _raise(self, *args, **kwargs):
            raise httpx.ConnectError("paystack down")

        monkeypatch.setattr(httpx.AsyncClient, "post", _raise)
        resp = client.post(
            self.URL,
            json={"name": "Jane M", "account_number": "254712345678"},
            headers=admin_headers,
        )
        assert resp.status_code == 502


class _PayoutDb:
    """SQL-dispatching stand-in for the payout connection.

    The payout flow now reads and writes in a fixed order (idempotency lookup,
    recipient, daily total, write-ahead INSERT, then the Paystack-coded UPDATE),
    so a sequence of side effects would be brittle. Matching on the statement
    keeps each test focused on the property it asserts.
    """

    def __init__(
        self,
        *,
        existing=None,
        recipient=None,
        spent_today=0,
        insert_exc=None,
        row=None,
    ):
        self.existing = existing
        self.recipient = (
            recipient
            if recipient is not None
            else {"recipient_code": "RCP_abc", "name": "Jane M", "active": True}
        )
        self.spent_today = spent_today
        self.insert_exc = insert_exc
        self.row = row
        self.calls: list[tuple[str, str]] = []

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", sql))
        if "FROM payouts WHERE reference" in sql:
            return self.existing
        if "FROM payout_recipients" in sql:
            return self.recipient
        if "INSERT INTO payouts" in sql:
            if self.insert_exc is not None:
                raise self.insert_exc
            return self.row or dict(
                PAYOUT_ROW, transfer_code=args[0], reference=args[7], status="initiating"
            )
        if "UPDATE payouts SET transfer_code" in sql:
            return dict(PAYOUT_ROW)
        if "FROM users WHERE id" in sql:
            return {"is_admin": True}
        return None

    async def fetchval(self, sql, *args):
        self.calls.append(("fetchval", sql))
        if "SUM(amount_cents)" in sql:
            return self.spent_today
        if "UPDATE payouts SET status = 'initiating'" in sql:
            return 1
        return 0

    async def execute(self, sql, *args):
        self.calls.append(("execute", sql))
        return "UPDATE 1"


def _install(mock_conn, db: _PayoutDb) -> None:
    mock_conn.fetchrow.side_effect = db.fetchrow
    mock_conn.fetchval.side_effect = db.fetchval
    mock_conn.execute.side_effect = db.execute


class TestInitiateTransfer:
    URL = "/billing/payouts"

    def _fake_post(self, body):
        resp = MagicMock()
        resp.status_code = 200
        resp.text = json.dumps(body)
        resp.json.return_value = body
        calls = {}

        async def _post(self, *args, **kwargs):
            calls["args"] = args
            calls["kwargs"] = kwargs
            return resp

        return _post, calls

    def _ok(self):
        return self._fake_post(
            {
                "status": True,
                "data": {
                    "transfer_code": "TRF_123",
                    "status": "pending",
                    "reference": "ref-1",
                },
            }
        )

    def test_initiate_converts_kes_to_cents(self, client, admin_headers, mock_conn, monkeypatch):
        _install(mock_conn, _PayoutDb())
        fake_post, calls = self._ok()
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500, "reason": "test payout"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["transfer_code"] == "TRF_123"
        assert body["amount_cents"] == 50000
        assert body["amount_kes"] == 500.0
        assert body["status"] == "pending"

        payload = calls["kwargs"]["json"]
        assert payload["amount"] == 50000
        assert payload["source"] == "balance"
        assert payload["currency"] == "KES"

    def test_the_row_is_written_before_paystack_is_called(self, client, admin_headers, mock_conn, monkeypatch):
        """Write-ahead: a crash after Paystack succeeds must not lose the record."""
        db = _PayoutDb()
        _install(mock_conn, db)
        order: list[str] = []

        fake_post, _ = self._ok()

        async def _post(self, *args, **kwargs):
            order.append("paystack")
            return await fake_post(self, *args, **kwargs)

        orig_fetchrow = db.fetchrow

        async def _fetchrow(sql, *args):
            if "INSERT INTO payouts" in sql:
                order.append("insert")
            return await orig_fetchrow(sql, *args)

        monkeypatch.setattr(httpx.AsyncClient, "post", _post)
        mock_conn.fetchrow.side_effect = _fetchrow

        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert order == ["insert", "paystack"]

    def test_a_caller_without_a_key_gets_a_server_minted_reference(self, client, admin_headers, mock_conn, monkeypatch):
        """No payout is ever sent without an idempotency key.

        Previously an omitted key meant an untracked transfer: nothing tied the
        retry to the first request. The key is now minted server-side and
        returned as `reference`, so a retry can reuse it.
        """
        _install(mock_conn, _PayoutDb())
        fake_post, calls = self._ok()
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        reference = calls["kwargs"]["json"]["reference"]
        assert reference.startswith("payout-")
        assert len(reference) > 20

    def test_minimum_amount_enforced_before_paystack(self, client, admin_headers, mock_conn, monkeypatch):
        _install(mock_conn, _PayoutDb())

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called for a below-minimum transfer")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        for below in (2, 9):
            resp = client.post(
                self.URL,
                json={"recipient_code": "RCP_abc", "amount": below},
                headers=admin_headers,
            )
            assert resp.status_code == 400, f"KES {below} must be rejected"
            assert "Minimum payout" in resp.json()["detail"]

    def test_single_transfer_cap_is_enforced(self, client, admin_headers, mock_conn, monkeypatch):
        _install(mock_conn, _PayoutDb())

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called above the cap")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        from app.config import get_settings

        too_much = get_settings().payout_max_cents // 100 + 1
        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": too_much},
            headers=admin_headers,
        )
        assert resp.status_code == 400
        assert "limit" in resp.json()["detail"].lower()

    def test_daily_cap_refuses_a_second_transfer(self, client, admin_headers, mock_conn, monkeypatch):
        from app.config import get_settings

        settings = get_settings()
        _install(mock_conn, _PayoutDb(spent_today=settings.payout_daily_cap_cents - 100_000))

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called once the day is exhausted")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 2_000},
            headers=admin_headers,
        )
        assert resp.status_code == 429

    def test_above_the_threshold_needs_a_second_admin(self, client, admin_headers, mock_conn, monkeypatch):
        from app.config import get_settings

        threshold_kes = get_settings().payout_approval_threshold_cents // 100
        db = _PayoutDb(row=dict(PAYOUT_ROW, status="pending_approval"))
        _install(mock_conn, db)

        def _boom(self, *args, **kwargs):
            raise AssertionError("an unapproved payout must never reach Paystack")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": threshold_kes + 1},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "pending_approval"

    def test_idempotent_key_short_circuits_existing_transfer(self, client, admin_headers, mock_conn, monkeypatch):
        existing = dict(PAYOUT_ROW, reference="idem-abc-1")
        _install(mock_conn, _PayoutDb(existing=existing))

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called for an already-initiated key")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500, "idempotency_key": "idem-abc-1"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["transfer_code"] == "TRF_123"

    def test_concurrent_same_key_unique_violation_returns_existing(self, client, admin_headers, mock_conn, monkeypatch):
        existing = dict(PAYOUT_ROW, reference="idem-race-1")
        db = _PayoutDb(
            existing=None,
            insert_exc=UniqueViolationError("duplicate key value violates unique constraint"),
        )
        _install(mock_conn, db)
        orig = db.fetchrow
        seen = {"select": 0}

        async def _fetchrow(sql, *args):
            if "FROM payouts WHERE reference" in sql and "INSERT" not in sql:
                seen["select"] += 1
                # First call (short-circuit) sees nothing; the retry after the
                # violation sees the other request's row.
                if seen["select"] > 1:
                    return existing
                return None
            return await orig(sql, *args)

        mock_conn.fetchrow.side_effect = _fetchrow

        def _boom(self, *args, **kwargs):
            raise AssertionError("the losing racer must not send a second transfer")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500, "idempotency_key": "idem-race-1"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["transfer_code"] == "TRF_123"

    def test_unknown_recipient_rejected(self, client, admin_headers, mock_conn, monkeypatch):
        _install(mock_conn, _PayoutDb(recipient=None, existing=None))
        mock_conn.fetchrow.side_effect = None
        db = _PayoutDb(recipient={})  # falsy -> 404 path
        _install(mock_conn, db)

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called for an unknown recipient")

        monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_nope", "amount": 500},
            headers=admin_headers,
        )
        assert resp.status_code == 404
        assert "Recipient not found" in resp.json()["detail"]

    def test_inactive_recipient_rejected(self, client, admin_headers, mock_conn, monkeypatch):
        _install(
            mock_conn,
            _PayoutDb(recipient={"recipient_code": "RCP_abc", "name": "Jane M", "active": False}),
        )
        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500},
            headers=admin_headers,
        )
        assert resp.status_code == 404

    def test_paystack_error_records_an_unconfirmed_transfer(self, client, admin_headers, mock_conn, monkeypatch):
        """A timeout is not "failed": money may have moved, so the row keeps the
        reference single-use and says so instead of inviting a second send."""
        _install(mock_conn, _PayoutDb())

        async def _raise(self, *args, **kwargs):
            raise httpx.ConnectError("paystack down")

        monkeypatch.setattr(httpx.AsyncClient, "post", _raise)
        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500},
            headers=admin_headers,
        )
        assert resp.status_code == 502
        unconfirmed = [
            c for c in mock_conn.execute.call_args_list
            if "status = 'unconfirmed'" in c.args[0]
        ]
        assert len(unconfirmed) == 1

    def test_paystack_status_false_returns_502(self, client, admin_headers, mock_conn, monkeypatch):
        _install(mock_conn, _PayoutDb())
        fake_post, _ = self._fake_post({"status": False, "message": "insufficient balance"})
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500},
            headers=admin_headers,
        )
        assert resp.status_code == 502


class TestPayoutApproval:
    """Above the threshold, money moves only on a second admin's approval."""

    URL = "/billing/payouts/{ref}/approve"

    def test_the_creator_cannot_approve_their_own_transfer(self, client, admin_headers, mock_conn):
        row = dict(PAYOUT_ROW, status="pending_approval", created_by=ADMIN_ID, reference="r1")
        _install(mock_conn, _PayoutDb(existing=row))
        resp = client.post(self.URL.format(ref="r1"), headers=admin_headers)
        assert resp.status_code == 403
        assert "second admin" in resp.json()["detail"]

    def test_an_already_sent_transfer_cannot_be_approved_again(self, client, admin_headers, mock_conn):
        row = dict(PAYOUT_ROW, status="pending", created_by=None, reference="r1")
        _install(mock_conn, _PayoutDb(existing=row))
        resp = client.post(self.URL.format(ref="r1"), headers=admin_headers)
        assert resp.status_code == 409

    def test_unknown_reference_404(self, client, admin_headers, mock_conn):
        _install(mock_conn, _PayoutDb(existing=None))
        resp = client.post(self.URL.format(ref="nope"), headers=admin_headers)
        assert resp.status_code == 404

    def test_a_different_admin_approves_and_the_transfer_is_sent(self, client, admin_headers, mock_conn, monkeypatch):
        other_admin = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        row = dict(PAYOUT_ROW, status="pending_approval", created_by=other_admin, reference="r1")
        _install(mock_conn, _PayoutDb(existing=row))

        resp_obj = MagicMock()
        resp_obj.status_code = 200
        resp_obj.text = "{}"
        resp_obj.json.return_value = {
            "status": True,
            "data": {"transfer_code": "TRF_9", "status": "pending", "reference": "r1"},
        }
        sent = {}

        async def _post(self, *args, **kwargs):
            sent["json"] = kwargs["json"]
            return resp_obj

        monkeypatch.setattr(httpx.AsyncClient, "post", _post)
        resp = client.post(self.URL.format(ref="r1"), headers=admin_headers)
        assert resp.status_code == 200
        assert sent["json"]["reference"] == "r1"
        assert sent["json"]["amount"] == 50000


class TestFetchPayout:
    URL = "/billing/payouts/TRF_123"

    def _fake_get(self, body):
        resp = MagicMock()
        resp.status_code = 200
        resp.text = json.dumps(body)
        resp.json.return_value = body

        async def _get(self, *args, **kwargs):
            return resp

        return _get

    def test_fetch_refreshes_local_status(self, client, admin_headers, mock_conn, monkeypatch):
        updated = dict(PAYOUT_ROW, status="success")
        mock_conn.fetchrow.side_effect = [
            {"is_admin": True},  # require_admin
            dict(PAYOUT_ROW),    # SELECT payouts
            updated,             # SELECT again after UPDATE
        ]
        fake_get = self._fake_get({"status": True, "data": {"status": "success"}})
        monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

        resp = client.get(self.URL, headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["status"] == "success"

        # The local row was updated to match Paystack's authoritative status.
        updates = [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE payouts SET status" in c.args[0]
        ]
        assert len(updates) == 1
        assert updates[0].args[1] == "success"

    def test_fetch_unknown_local_transfer_404_before_paystack(self, client, admin_headers, mock_conn, monkeypatch):
        """The local row is checked FIRST — an unknown transfer_code 404s
        without making any outbound Paystack call."""
        mock_conn.fetchrow.side_effect = [{"is_admin": True}, None]

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called for an unknown transfer")

        monkeypatch.setattr(httpx.AsyncClient, "get", _boom)
        resp = client.get(self.URL, headers=admin_headers)
        assert resp.status_code == 404

    def test_fetch_paystack_error_502(self, client, admin_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.return_value = {"is_admin": True}

        async def _raise(self, *args, **kwargs):
            raise httpx.ConnectError("paystack down")

        monkeypatch.setattr(httpx.AsyncClient, "get", _raise)
        resp = client.get(self.URL, headers=admin_headers)
        assert resp.status_code == 502


class TestBalance:
    def test_returns_configured_currency_balance(self, client, admin_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.return_value = {"is_admin": True}
        resp_obj = MagicMock()
        resp_obj.status_code = 200
        resp_obj.text = json.dumps({"status": True, "data": [
            {"currency": "NGN", "balance": 1},
            {"currency": "KES", "balance": 150000},
        ]})
        resp_obj.json.return_value = {"status": True, "data": [
            {"currency": "NGN", "balance": 1},
            {"currency": "KES", "balance": 150000},
        ]}

        async def _get(self, *args, **kwargs):
            return resp_obj

        monkeypatch.setattr(httpx.AsyncClient, "get", _get)
        resp = client.get("/billing/payouts/balance", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["currency"] == "KES"
        assert body["balance_cents"] == 150000
        assert body["balance_kes"] == 1500.0

    def test_missing_currency_returns_502(self, client, admin_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.return_value = {"is_admin": True}
        resp_obj = MagicMock()
        resp_obj.status_code = 200
        resp_obj.json.return_value = {"status": True, "data": [{"currency": "NGN", "balance": 1}]}

        async def _get(self, *args, **kwargs):
            return resp_obj

        monkeypatch.setattr(httpx.AsyncClient, "get", _get)
        resp = client.get("/billing/payouts/balance", headers=admin_headers)
        assert resp.status_code == 502


class TestDeactivateRecipient:
    URL = "/billing/payouts/recipients/RCP_abc"

    def _fake_delete(self, body):
        resp = MagicMock()
        resp.status_code = 200
        resp.text = json.dumps(body)
        resp.json.return_value = body
        calls = {}

        async def _delete(self, *args, **kwargs):
            calls["args"] = args
            return resp

        return _delete, calls

    def test_deactivates_locally_and_on_paystack(self, client, admin_headers, mock_conn, monkeypatch):
        mock_conn.fetchrow.return_value = {"is_admin": True}
        mock_conn.fetchval.return_value = 1  # recipient exists locally
        mock_conn.execute.return_value = "UPDATE 1"
        fake_delete, calls = self._fake_delete({"status": True, "message": "Transfer recipient deleted"})
        monkeypatch.setattr(httpx.AsyncClient, "delete", fake_delete)

        resp = client.delete(self.URL, headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["detail"] == "Recipient deactivated"

        # Paystack was told to deactivate the same code we hold locally.
        assert "RCP_abc" in str(calls["args"])
        updates = [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE payout_recipients SET active = FALSE" in c.args[0]
        ]
        assert len(updates) == 1

    def test_unknown_recipient_404_before_paystack(self, client, admin_headers, mock_conn, monkeypatch):
        """The local row is checked FIRST — an unknown recipient must 404
        without ever calling Paystack (which would deactivate a recipient we
        don't know about)."""
        mock_conn.fetchrow.return_value = {"is_admin": True}
        mock_conn.fetchval.return_value = 0  # not in the local table

        def _boom(self, *args, **kwargs):
            raise AssertionError("Paystack must not be called for an unknown recipient")

        monkeypatch.setattr(httpx.AsyncClient, "delete", _boom)
        resp = client.delete(self.URL, headers=admin_headers)
        assert resp.status_code == 404

    def test_paystack_failure_reverts_local_deactivation(self, client, admin_headers, mock_conn, monkeypatch):
        """If Paystack rejects the deactivate, the local soft-deactivate is
        reverted (active=TRUE) so the recipient isn't stuck inactive with no
        re-activate path — the admin can simply retry."""
        mock_conn.fetchrow.return_value = {"is_admin": True}
        mock_conn.fetchval.return_value = 1

        async def _raise(self, *args, **kwargs):
            raise httpx.ConnectError("paystack down")

        monkeypatch.setattr(httpx.AsyncClient, "delete", _raise)
        resp = client.delete(self.URL, headers=admin_headers)
        assert resp.status_code == 502

        # Order: soft-deactivate (active = FALSE) first, then a revert
        # (active = TRUE) on failure. The flag is inline SQL, so assert on text.
        updates = [
            c.args[0] for c in mock_conn.execute.call_args_list
            if "UPDATE payout_recipients SET active" in c.args[0]
        ]
        assert len(updates) == 2
        assert "active = FALSE" in updates[0]  # gate off
        assert "active = TRUE" in updates[1]   # reverted


class TestListEndpoints:
    def test_list_payouts(self, client, admin_headers, mock_conn):
        mock_conn.fetchrow.return_value = {"is_admin": True}
        mock_conn.fetch.return_value = [dict(PAYOUT_ROW)]
        resp = client.get("/billing/payouts", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 1
        assert body[0]["amount_cents"] == 50000
        assert body[0]["amount_kes"] == 500.0

    def test_list_recipients(self, client, admin_headers, mock_conn):
        mock_conn.fetchrow.return_value = {"is_admin": True}
        mock_conn.fetch.return_value = [dict(RECIPIENT_ROW)]
        resp = client.get("/billing/payouts/recipients", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 1
        assert body[0]["recipient_code"] == "RCP_abc"


class TestTransferWebhooks:
    """Paystack transfer.* events update the local payout and notify the admin —
    and never grant a plan."""

    URL = "/billing/webhook"

    def _post(self, client, event_dict):
        from app.config import get_settings
        secret = get_settings().paystack_secret_key
        body = json.dumps(event_dict).encode()
        return client.post(
            self.URL,
            content=body,
            headers={
                "x-paystack-signature": _sign(body, secret),
                "content-type": "application/json",
            },
        )

    def _transfer_event(self, event, transfer_code="TRF_123"):
        return {"event": event, "data": {"id": 9001, "transfer_code": transfer_code}}

    def test_transfer_success_updates_status_and_notifies(self, client, mock_conn):
        mock_conn.fetchrow.return_value = {"amount_cents": 50000, "status": "pending", "created_by": ADMIN_ID}
        resp = self._post(client, self._transfer_event("transfer.success"))
        assert resp.status_code == 200

        updates = [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE payouts SET status" in c.args[0]
        ]
        assert len(updates) == 1
        assert updates[0].args[1] == "success"
        assert updates[0].args[2] == "TRF_123"

        inserts = [
            c for c in mock_conn.execute.call_args_list
            if "INSERT INTO notifications" in c.args[0]
        ]
        assert len(inserts) == 1
        assert inserts[0].args[1] == ADMIN_ID  # user_id
        assert "KES 500" in inserts[0].args[2]  # message

    def test_transfer_failed_updates_status(self, client, mock_conn):
        mock_conn.fetchrow.return_value = {"amount_cents": 50000, "status": "pending", "created_by": ADMIN_ID}
        resp = self._post(client, self._transfer_event("transfer.failed"))
        assert resp.status_code == 200
        updates = [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE payouts SET status" in c.args[0]
        ]
        assert updates[0].args[1] == "failed"

    def test_transfer_reversed_updates_status(self, client, mock_conn):
        mock_conn.fetchrow.return_value = {"amount_cents": 50000, "status": "pending", "created_by": ADMIN_ID}
        resp = self._post(client, self._transfer_event("transfer.reversed"))
        assert resp.status_code == 200
        updates = [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE payouts SET status" in c.args[0]
        ]
        assert updates[0].args[1] == "reversed"

    def test_transfer_otp_updates_status(self, client, mock_conn):
        """Paystack sends transfer.otp when a phone OTP is required to approve
        the payout — the local status must reflect it."""
        mock_conn.fetchrow.return_value = {"amount_cents": 50000, "status": "pending", "created_by": ADMIN_ID}
        resp = self._post(client, self._transfer_event("transfer.otp"))
        assert resp.status_code == 200
        updates = [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE payouts SET status" in c.args[0]
        ]
        assert updates[0].args[1] == "otp"

    def test_same_status_retry_is_a_noop(self, client, mock_conn):
        """A redelivered event whose status already matches is skipped entirely —
        no double UPDATE, no duplicate notification (crash-before-marker-set
        retries re-run harmlessly)."""
        mock_conn.fetchrow.return_value = {"amount_cents": 50000, "status": "success", "created_by": ADMIN_ID}
        resp = self._post(client, self._transfer_event("transfer.success"))
        assert resp.status_code == 200
        assert [
            c for c in mock_conn.execute.call_args_list
            if "webhook_events" not in str(c.args[0])
        ] == []

    def test_webhook_failure_does_not_mark_processed(self, client, mock_conn, mock_redis):
        """Regression: a transient DB failure during processing must NOT set the
        idempotency marker — Paystack's retry then actually reprocesses instead
        of being swallowed by "Already processed"."""
        mock_conn.fetchrow.return_value = {"amount_cents": 50000, "status": "pending", "created_by": ADMIN_ID}
        # First delivery: the UPDATE fails (transient DB blip).
        mock_conn.execute.side_effect = RuntimeError("db connection reset")

        resp = self._post(client, self._transfer_event("transfer.success"))
        assert resp.status_code == 500
        mock_redis.setex.assert_not_called()  # marker must NOT be set

        # Retry succeeds: marker is set after successful processing.
        mock_conn.execute.side_effect = None
        resp = self._post(client, self._transfer_event("transfer.success"))
        assert resp.status_code == 200
        mock_redis.setex.assert_called_once()
        updates = [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE payouts SET status" in c.args[0]
        ]
        assert updates, "the retry must have completed the status update"

    def test_transfer_event_never_grants_plan(self, client, mock_conn):
        """Regression: a transfer.success must NOT run the charge-success plan
        grant — and with no creating admin there is no notification either."""
        mock_conn.fetchrow.return_value = {"amount_cents": 50000, "created_by": None}
        resp = self._post(client, self._transfer_event("transfer.success"))
        assert resp.status_code == 200
        assert resp.json()["detail"] == "Webhook received"

        user_updates = [
            c for c in mock_conn.execute.call_args_list
            if "UPDATE users SET plan" in c.args[0]
        ]
        assert not user_updates, "transfer events must never upgrade a plan"
        notification_inserts = [
            c for c in mock_conn.execute.call_args_list
            if "INSERT INTO notifications" in c.args[0]
        ]
        assert not notification_inserts, "no admin to notify (created_by is NULL)"

    def test_unknown_transfer_ignored(self, client, mock_conn):
        mock_conn.fetchrow.return_value = None  # no local payout row
        resp = self._post(client, self._transfer_event("transfer.success", "TRF_nope"))
        assert resp.status_code == 200
        assert resp.json()["detail"] == "Unknown transfer, ignoring"
        assert [
            c for c in mock_conn.execute.call_args_list
            if "webhook_events" not in str(c.args[0])
        ] == []

    def test_missing_transfer_code_ignored(self, client, mock_conn):
        resp = self._post(client, {"event": "transfer.success", "data": {"id": 9002}})
        assert resp.status_code == 200
        assert resp.json()["detail"] == "Missing transfer_code, ignoring"
        assert [
            c for c in mock_conn.execute.call_args_list
            if "webhook_events" not in str(c.args[0])
        ] == []

    def test_bad_signature_rejected(self, client, mock_conn):
        resp = client.post(
            self.URL,
            content=b"{}",
            headers={"x-paystack-signature": "bogus"},
        )
        assert resp.status_code == 400
        assert [
            c for c in mock_conn.execute.call_args_list
            if "webhook_events" not in str(c.args[0])
        ] == []


class TestDailyCapIsSerialised:
    """R-09: the cap check and the insert must not be separable.

    The old code read `spent_today` in one connection, released it, compared, and
    only then inserted — so two concurrent payouts could both pass the check and
    together cross the daily cap. The statements below are the guarantee: the lock
    is taken first, inside the same transaction as the check and the write.
    """

    URL = "/billing/payouts"

    def test_the_cap_is_read_and_written_under_one_lock(
        self, client, admin_headers, mock_conn, monkeypatch
    ):
        db = _PayoutDb()
        db.spent_today = 0
        _install(mock_conn, db)
        fake_post, _ = TestInitiateTransfer()._ok()
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500, "reason": "capped"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text

        lock = [str(c.args[0]) for c in mock_conn.execute.call_args_list]
        assert any("pg_advisory_xact_lock" in sql for sql in lock), lock
        # The cap read happens on the same connection, so it is inside the same
        # transaction as the lock and the INSERT below.
        reads = [str(c.args[0]) for c in mock_conn.fetchval.call_args_list]
        assert any("SUM(amount_cents)" in sql for sql in reads), reads
        inserted = [str(c.args[0]) for c in mock_conn.fetchrow.call_args_list]
        assert any("INSERT INTO payouts" in sql for sql in inserted), inserted

    def test_over_cap_is_refused_before_any_insert(
        self, client, admin_headers, mock_conn, monkeypatch
    ):
        db = _PayoutDb()
        db.spent_today = 10**12  # far past any configured cap
        _install(mock_conn, db)
        fake_post, _ = TestInitiateTransfer()._ok()
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        resp = client.post(
            self.URL,
            json={"recipient_code": "RCP_abc", "amount": 500, "reason": "over"},
            headers=admin_headers,
        )
        assert resp.status_code == 429
        inserted = [str(c.args[0]) for c in mock_conn.fetchrow.call_args_list]
        assert not any("INSERT INTO payouts" in sql for sql in inserted), inserted
