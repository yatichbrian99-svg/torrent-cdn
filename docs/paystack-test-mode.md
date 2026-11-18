# Paystack test mode — the production run order

One pass through the money paths on the **production** Render service using
**test-mode** (`sk_test_…`) keys, so the code runs exactly where it will run for
real while no money moves. This file is the only run order; `docs/tcdn-ai/PUSH_CHECKLIST.md`
row 4.4 cites its results.

**Out of scope, and not to be done here:** live keys (`sk_live_…`), enabling
M-Pesa, or any Paystack dashboard change that affects live mode. If a step would
need one of those, stop — the run is already complete without it.

The code paths under test, for reference:

| Path | What it exercises |
|---|---|
| `POST /billing/create-checkout` | `transaction/initialize` against a recurring plan |
| `POST /billing/webhook` | HMAC-SHA512 signature, plan mapping, price/currency gate, durable idempotency |
| `POST /billing/admin/reconcile` | re-verifying a real charge with Paystack and granting it exactly once |

---

## 0. Preflight

Confirm these **before** the first charge. Every one of them has produced a
silent failure in this integration at least once.

| Setting | Required value | Why |
|---|---|---|
| `PAYSTACK_SECRET_KEY` | rotated `sk_test_…` | any other value signs and verifies against live money |
| `PAYSTACK_CURRENCY` | `KES` | the webhook compares the charge currency to this |
| `PAYSTACK_AMOUNT_PRO` | `400000` (= KES 4,000, **minor** units) | a shilling-shaped value never detects a mismatch |
| `PAYSTACK_AMOUNT_BUSINESS` | `1200000` (= KES 12,000) | same |
| `PAYSTACK_PLAN_PRO` / `_BUSINESS` | the **test-mode** `PLN_…` codes | test and live plan codes are different objects |
| Webhook URL (test mode) | `https://torrent-cdn.onrender.com/billing/webhook` | the direct origin, so the result does not depend on the Vercel proxy |

Then read the deploy log for one line:

- **Pass:** no `paystack plan amount … looks like major units` warning.
- **Fail:** that warning at any level. Fix the units in the env and redeploy
  before charging anything — with a shillings value the price gate can never fire.

Paystack's dashboard prices must match: **Pro KES 4,000, Business KES 12,000,
currency KES**. A plan priced in shillings produces `amount=4000` in the charge
and every real charge is then refused.

You also need an **admin browser session** for step 3. An admin *API key* is
refused by design and is not a substitute.

---

## 1. Test-card checkout (the happy path)

```bash
# as a normal, throwaway account (not admin)
curl -sS -X POST https://torrent-cdn.onrender.com/billing/create-checkout \
  -H "authorization: Bearer <that account's session token>" \
  -H 'content-type: application/json' -d '{"plan":"pro"}'
```

Expect `200 {"url":"https://checkout.paystack.com/…"}`. Open it and pay with
Paystack's **test card** — take the digits from the dashboard's *Test Payments*
page, they change; do not trust a copy from memory or from this file.

**Pass, in this order:**

1. **`INFO billing: plan granted from webhook — user=<uuid> plan=pro event_id=<id>`**
   in the backend log. This is the positive record; it lands with #87.
2. Paystack dashboard → the webhook delivery returns `200 {"detail":"Webhook received"}`.
3. `SELECT plan FROM users WHERE id = '<uuid>';` → `pro`.
4. Exactly **one** `webhook_events` row for that event id.
5. No `billing_amount_mismatch` in the admin security-events feed.

**Fail:**

| Seen | Cause |
|---|---|
| `502` + `ERROR Paystack initialize failed for user … (HTTP 4xx)` | wrong key, plan code, or amount |
| `502 Checkout failed` after a network error | `ERROR Paystack checkout session failed for user …` |
| `200` from Paystack but plan unchanged | signature rejected (`400`) or price gate (`400`) — check the webhook delivery body |

---

## 2. Replay (durability, not a cache hit)

Re-send the **exact** event id already handled (dashboard delivery *resend*, or
re-POST the identical body).

**Pass:**

- the delivery returns `200 {"detail":"Already processed"}`;
- **no** second `plan granted from webhook` line;
- no second `webhook_events` row, and `users.plan` unchanged.

Do it twice — once as-is, and once after flushing Redis. The second run is the
R-10 point: with Redis empty the Postgres marker still answers, so the grant is
not re-applied. (A re-grant would be harmless for the same tier, which is why the
log line above is the thing you actually read.)

Also worth one request: flip a character in `x-paystack-signature` → expect
`400 {"detail":"Invalid webhook signature"}` and no write.

---

## 3. Wrong amount, then the repair

The event must carry the Pro `plan_code` but an amount that is not `400000`.
The dashboard cannot retune an existing charge, so mint the event and sign it
locally — **signed with the test key, read without echo, and unset afterwards.**
Never put the key on a command line or in `export KEY=…`: it lands in shell
history and in `ps`.

```bash
# Read the key without echoing it, refuse anything that is not a test key.
read -rs -p "Paystack TEST secret key (sk_test_…): " PAYSTACK_SECRET_KEY; echo
case "$PAYSTACK_SECRET_KEY" in
  sk_test_*) ;;
  *) echo "not a test key — aborting"; unset PAYSTACK_SECRET_KEY; exit 1 ;;
esac

export PAYSTACK_SECRET_KEY
PRO_PLAN_CODE=PLN_test_pro      # the test-mode Pro plan code
USER_ID=<the account's uuid>    # the throwaway account from step 1
HOST=https://torrent-cdn.onrender.com

python3 - <<'EOF'
import hashlib, hmac, json, os, urllib.error, urllib.request

body = json.dumps({
    "event": "charge.success",
    "data": {
        "id": "test-mismatch-1",             # fixed id: replays step 2's check too
        "status": "success",
        "plan": {"plan_code": os.environ["PRO_PLAN_CODE"]},
        "amount": 100,                       # KES 1.00 — deliberately wrong
        "currency": "KES",
        "metadata": {"user_id": os.environ["USER_ID"]},
    },
}).encode()

sig = hmac.new(
    os.environ["PAYSTACK_SECRET_KEY"].encode(), body, hashlib.sha512
).hexdigest()

req = urllib.request.Request(
    os.environ["HOST"] + "/billing/webhook",
    data=body,
    headers={"content-type": "application/json", "x-paystack-signature": sig},
)
try:
    r = urllib.request.urlopen(req)
    print(r.status, r.read().decode())
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode())
EOF

unset PAYSTACK_SECRET_KEY
```

**Pass:**

- HTTP **400** `{"detail":"Charge does not match plan price"}`;
- `ERROR Paystack charge.success for plan pro (…) does not match the price: paid=100 'KES' expected=400000 'KES' — refusing to grant`;
- security-events feed shows `billing_amount_mismatch` with `plan=pro paid=100 'KES' expected=400000`;
- `users.plan` **unchanged**, and a `webhook_events` row **written** — that is why
  Paystack's retries stop rather than loop. A mismatch is terminal by design.

Repeat with the amount right and the currency `NGN`: same 400. A gate that only
compares amounts is exactly the bug this catches.

**Then repair it the sanctioned way** (this is the F-05 recovery path, and the
reason #87 exists). Use a reference Paystack really charged in test mode:

```bash
curl -sS -X POST https://torrent-cdn.onrender.com/billing/admin/reconcile \
  -H "authorization: Bearer <admin session token>" \
  -H 'content-type: application/json' -d '{"reference":"<test reference>"}'
```

- **Pass:** `granted: true`, `already_reconciled: false`, `amount_minor` is what
  Paystack actually collected, plus
  `INFO billing: plan granted by reconcile — user=<uuid> plan=pro reference=<ref>`
  and a `billing_reconciled` feed entry naming the actor and both amounts.
- **Second call:** `granted: false, already_reconciled: true`, no second grant —
  the `billing_reconciliations` row is the exactly-once claim.
- **Fail (correctly refusing):** `404 Unknown Paystack reference`;
  `409 Paystack reports status '…'` for an unsettled charge;
  `409 Charge does not name a subscription plan this deployment sells`;
  `409 Charge carries no user_id metadata`. Each is the provider being the
  authority, not an outage.
- Do **not** repair a mismatch with a database edit: the reconcile row is the only
  record that the grant was deliberate.

---

## 4. Renewal and plan-ending events

Same signed-POST method as step 3, with `id` values of their own:

| Event | Payload | Pass |
|---|---|---|
| Renewal charge | `charge.success`, **new** `id`, Business plan code, `amount: 1200000` | `200 {"detail":"Webhook received"}`, plan becomes/stays `business`, one new `webhook_events` row, one `plan granted from webhook` line |
| Overpaid renewal (proration) | `amount: 1300000` | accepted — the gate refuses underpayment only (`paid < expected`) |
| Failed renewal | `invoice.payment_failed` with the same `metadata` | `200 {"detail":"Plan ending recorded"}`, `users.plan = 'free'` immediately |
| Cancelled renewal | `subscription.not_renew` | access kept until `plan_ends_at`, then `free` — a *deferred* end, not an immediate one |
| Payout status | `transfer.success` / `transfer.failed` matching a `payouts.transfer_code` | `payouts.status` updated, admin notified, **no** plan change |

**Fail:** a `500` from `/billing/webhook` on any of these. Paystack retries a 500,
so treat it as a fail even when the state happened to change — and
`log: warning "Paystack <event> with no identifiable account — ignoring"` means
the metadata was missing, not that the handler worked.

---

## 5. What the run must leave behind

| Action | Evidence |
|---|---|
| Pro test-card charge | `plan granted from webhook` line, `users.plan = 'pro'`, one `webhook_events` row |
| Replay (Redis warm and flushed) | `Already processed`, no second grant line, no second row |
| Wrong amount | 400 + `billing_amount_mismatch` + `webhook_events` row, plan untouched |
| Reconcile | `granted: true` then `already_reconciled: true`, `billing_reconciled` row + log line |
| Renewal / ending events | the state transitions in §4 |

Capture the **rows and log lines** (not screenshots) next to the reference ids in
`docs/tcdn-ai/evidence/04-billing/`. Row 4.4 in `PUSH_CHECKLIST.md` becomes
`VERIFIED` only when that evidence set exists; if M-Pesa cannot be enabled for
the account, the row stays `PARTIAL` and says so.

## 6. Clean up

- `DELETE FROM webhook_events WHERE event_id LIKE 'test-%';` and
  `DELETE FROM billing_reconciliations WHERE reference LIKE 'test%';` to remove
  the minted events (the real test-card charge's rows stay; they are history).
- Roll the throwaway account back to `free` if you changed it.
- Leave the test-mode plans and the `sk_test_` key in place — that is what they
  are for. Nothing in this run can charge anyone.

---

## Appendix — M-Pesa enablement facts (unchanged, still not code)

Paystack enables M-Pesa per account and per country and asks for information the
repository cannot supply. Collect it before opening the request:

1. Business identity — legal/trading name, registration number, country (Kenya),
   registered address, phone, email.
2. Settlement — the M-Pesa paybill/till to settle into (or bank-account
   settlement confirmation), currency KES, authorised signatory.
3. Expected volume — monthly transaction count and average ticket, based on
   `backend/scripts/ai_capacity_test.py` and the KES 4,000 / 12,000 prices.
4. Refund policy wording — M-Pesa refunds are not symmetric with card refunds.
5. Site evidence — live pricing, terms of service and a reachable contact page.
6. Technical confirmation — hosted checkout (`transaction/initialize`) plus
   `/transaction/verify` and the signed webhook; **no** direct Daraja integration.
7. Test-mode proof — the §1–§4 results, and one M-Pesa test charge if the channel
   is already enabled in test mode.

No code change is needed: card and M-Pesa charges differ only in the event's
`channel` field, which the current code does not branch on.
