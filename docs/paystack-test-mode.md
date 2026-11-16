# Paystack test mode — the exact checklist for row 4.4

Row **4.4** in `docs/tcdn-ai/PUSH_CHECKLIST.md` is the only P1 row that code cannot
close: the billing state machine, signature checks and idempotency are tested, but
no charge has ever been through Paystack's sandbox. This is the run that closes it.

**Nothing here is a live setting.** Everything is done in Paystack **test mode** and
on the **staging** stack. If a step would touch live keys, live plans or the
production Render service, it is marked and you should stop.

---

## 1. Keys to set on staging

Set these on the **staging** Render service only (`render.staging.yaml` already
declares them as `sync: false`, so the dashboard value wins). Test-mode values all
start `sk_test_` / `pk_test_`; if a value does not, it is a live key — do not save it.

| Variable | Where it is used | Test-mode value |
|---|---|---|
| `PAYSTACK_SECRET_KEY` | CDN checkout + `POST /billing/webhook` signature (`app/routes/billing.py`) | `sk_test_…` from the Paystack dashboard's **Settings → API Keys** (test mode) |
| `TCDN_AI_PAYSTACK_SECRET_KEY` | TCDN-AI credit purchases + `POST /api/ai/v1/billing/webhook` (`app/ai/payments.py`) | the same `sk_test_…` is fine; a second test key works too |
| `PAYSTACK_CURRENCY` | currency sent to `initialize` | `KES` (matches the live default) |
| `PAYSTACK_PLAN_PRO` | plan code the CDN webhook maps to `pro` | the **test-mode** plan code (`PLN_…` created in test mode — test and live plan codes are different objects) |
| `PAYSTACK_PLAN_BUSINESS` | plan code mapped to `business` | the test-mode `PLN_…` for Business |
| `PAYSTACK_AMOUNT_PRO` | amount sent on initialize, in **kobo/cents** | `400000` (= KES 4,000) |
| `PAYSTACK_AMOUNT_BUSINESS` | same | `1200000` (= KES 12,000) |
| `ENABLE_TCDN_AI` | whether the AI webhook exists at all | `true` on staging only |

Also confirm on the staging service **before** charging anything:

- `APP_ENV=production` and `STAGING_DEPLOYMENT=true` (the second is what lets
  staging refuse a *live* Paystack key — `app/config.py`).
- `APP_URL` is the staging URL. The webhook path is absolute and does not depend on
  it, but checkout `callback_url` does.
- `JWT_SECRET` is set (not needed for the charge, needed to read `users.plan` after).

## 2. Register the webhook URLs (test mode)

In the Paystack dashboard, test mode, **Settings → API Keys & Webhooks**:

| Product | URL |
|---|---|
| CDN | `https://<staging-host>/billing/webhook` |
| TCDN-AI | `https://<staging-host>/api/ai/v1/billing/webhook` |

Both routes verify `x-paystack-signature`, which Paystack computes as
**HMAC-SHA512 of the raw body, keyed with the secret key** — there is no separate
webhook secret. If the two products use two different `sk_test_…` values, both
URLs can still be registered: Paystack signs with the key that created the charge,
so a charge made by the AI checkout is only verifiable by the AI product's key.

## 3. The test checkout (card)

1. Sign in to staging as a normal user (not admin).
2. `POST /billing/checkout` for the Pro plan from the dashboard's upgrade button.
   Expect a `200` with a Paystack `authorization_url` on `checkout.paystack.com`.
   A `502` here means the key or the plan code is wrong — read the backend log line
   `Paystack checkout session failed`.
3. Pay with Paystack's documented test card. The values Paystack currently
   publishes (verify them on **Test Payments** in the dashboard, they change):
   card `4084 0840 8408 4081`, any future expiry, CVV `408`, PIN `0000`,
   OTP `123456`.
4. Expected result, in this order:
   - Paystack redirects to `callback_url` with `?reference=…&trxref=…`;
   - the webhook `charge.success` arrives within seconds;
   - `SELECT plan, plan_ends_at FROM users WHERE id = '<the account>';` shows
     `pro` (or `business`) and a period end;
   - the UI shows the upgraded plan without a re-login.

Record: the `reference`, the `event id` from the webhook body, the time to the plan
change, and the response body (`{"detail": "Webhook received"}`).

## 4. Replay test (the same event twice)

Replay the **exact** body Paystack delivered, with the same signature:

```bash
BODY='<the raw body you captured>'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha512 -hmac "$PAYSTACK_SECRET_KEY" | awk '{print $2}')
curl -sS -i -X POST "https://<staging-host>/billing/webhook" \
  -H "content-type: application/json" -H "x-paystack-signature: $SIG" \
  --data-binary "$BODY"
```

Expected: `200 {"detail": "Already processed"}` and **no second plan write**.
Confirm by setting `users.plan` to `free` first, replaying, and checking it stayed
`free` — a replay must not re-grant. Then set it back.

Two variants worth doing while you are there:

- **Crash-before-marker:** with Redis flushed (`FLUSHDB` on the staging Key Value),
  replay the event — it will be processed again, and because every handler is an
  idempotent `UPDATE … WHERE` this must be harmless (plan stays as it was).
- **Tampered signature:** flip one hex character in `$SIG` → expect
  `400 Invalid webhook signature` and no write.

## 5. Wrong-amount test

Two different behaviours, and both are the point of the test:

- **CDN plan webhook:** `plan.plan_code` decides the *tier* (Paystack sets it
  server-side, so it cannot be forged), and the event's `amount`/`currency` must
  then match that plan's price. Send a signed `charge.success` with
  `amount: 100` and a valid `plan.plan_code` → expect **no plan change**, a
  `400 Charge does not match plan price`, and a `billing_amount_mismatch` event
  naming the paid amount and the expected one.
  - **A mismatch is terminal.** The event id is recorded before the 400, so
    Paystack's retries get `200 Already processed` and stop. Fixing the price
    afterwards and clicking **Retry** in the Paystack dashboard therefore grants
    nothing. The customer has paid and holds no plan until someone acts.
  - **Recovery is the reconcile action:**
    `POST /billing/admin/reconcile {"reference": "<paystack reference>"}` as an
    admin session. It re-verifies the reference with Paystack, grants the plan
    the charge names, and is idempotent on the reference — a second call returns
    `already_reconciled` and changes nothing. It records the actor, the amount
    paid and the amount the plan expects. Do not fix this with a database edit:
    the table is the only record that the grant was deliberate.
- **TCDN-AI credits:** the coordinator re-queries
  `GET https://api.paystack.co/transaction/verify/<reference>` and compares what
  Paystack actually collected with the amount being credited. Send a signed event
  whose `amount` is higher than the real charge → expect a refusal (no ledger
  credit) and the audit row naming the mismatch. This is the check that makes a
  signed webhook insufficient on its own.

## 6. Expected ledger / state entries

| Action | What must appear |
|---|---|
| Successful Pro charge | `users.plan = 'pro'`, `plan_ends_at` set, `updated_at` moved |
| Replayed event | nothing new; `{"detail": "Already processed"}` |
| AI credit purchase | one `ai_ledger_entries` row: `kind = 'credit_purchase'`, positive `amount_micro`, `reference` = the Paystack reference, and the sum of all entries unchanged by a replay |
| `subscription.not_renew` (deferred end) | plan kept until `plan_ends_at`, then `free` |
| `subscription.disable` / `charge.failed` (immediate) | plan `free` on the spot |
| `transfer.success` / `transfer.failed` | `payouts.status` updated, admin notified — no plan change |

Every one of those is visible in `ai_ledger_entries`, `users`, `payouts` and the audit log;
capture the rows (not screenshots) into `docs/tcdn-ai/evidence/04-billing/` so the
checklist row can cite them.

## 7. Clean up afterwards

- Delete the test-mode plans you created **only** if nothing references them;
  otherwise leave them — test-mode objects cannot charge anyone.
- Revoke nothing: the `sk_test_` key stays on staging, which is what staging is for.
- Roll the staging test account's plan back to `free` if you changed it.

---

## M-Pesa enablement — the facts to collect

Paystack enables M-Pesa per account and per country, and asks for business
information that the code cannot supply. Collect these **before** opening the
request, because the form asks for them in one sitting:

1. **Business identity** — legal/trading name, registration number, country
   (Kenya), registered address, business phone and email.
2. **Settlement** — the M-Pesa paybill/till to settle into (or confirmation that
   Paystack settles to a bank account), settlement currency (KES), and who is the
   authorised signatory.
3. **Expected volume** — monthly transaction count and average ticket size in KES.
   Use the numbers from `backend/scripts/ai_capacity_test.py` and the plan prices
   (KES 4,000 / 12,000) as the basis, not a guess.
4. **Refund policy** — the wording you will publish, because Paystack asks how
   refunds are handled for M-Pesa (they are not symmetric with card refunds).
5. **Site evidence** — the live pricing page URL, terms of service URL, and a
   reachable contact page. Paystack reviews these.
6. **Technical confirmation** — that the integration uses Paystack's **hosted
   checkout** (`POST /transaction/initialize`) and the standard
   `/transaction/verify` + signed webhook pair, i.e. no direct M-Pesa (Daraja) API
   integration. State this explicitly; it shortens the review.
7. **Test-mode proof** — the results of §3–§6 above, including one M-Pesa test
   charge if the test-mode channel is already enabled for the account. If M-Pesa is
   not yet enabled in test mode, say so; that is the reason for the request.

What the request does **not** need: any code change. The webhook path, signature
check, amount re-verification and idempotency are channel-agnostic — a card charge
and an M-Pesa charge differ only in the `channel` field of the event, which the
current code does not branch on.

## What "row 4.4 closed" looks like

`docs/tcdn-ai/PUSH_CHECKLIST.md` 4.4 becomes `VERIFIED` only when the evidence file
holds: the test-mode reference ids, the replay response, the wrong-amount refusal,
the `users.plan` / `ai_ledger` rows, and one M-Pesa charge (or a written statement
from Paystack that M-Pesa cannot be enabled for this account yet — in which case
the row stays `PARTIAL` and says exactly that, rather than being marked done).
