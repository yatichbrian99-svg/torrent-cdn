"""Billing routes — Paystack (Kenya).

Paystack is used because Stripe does not support merchant accounts registered
in Kenya. The flows mirror the old Stripe integration one-for-one:

  * POST /billing/create-checkout — server-side call to Paystack
    ``transaction/initialize`` against a recurring plan; returns the hosted
    ``authorization_url`` the browser redirects to (Paystack's hosted checkout
    page, which presents cards and M-Pesa to the customer).
  * POST /billing/webhook — HMAC-SHA512 signed Paystack webhook
    (``x-paystack-signature`` header). Only a *successful subscription charge*
    (``charge.success`` whose payload carries a ``plan`` object) upgrades the
    user's plan — a failed charge or a one-time payment never grants a plan.

Paystack amounts are in the currency's smallest unit (KES cents), so a KES
4,000/month plan is ``amount=400000``.
"""
import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from ..auth import get_current_user_id
from ..checkout_url import is_safe_checkout_url
from ..config import get_settings
from ..database import get_db_pool, get_redis
from ..models import (
    BillingStatus,
    CheckoutRequest,
    CheckoutResponse,
    ReconcileRequest,
    ReconcileResponse,
)
from ..security_events import record as record_money_event
from .admin import require_admin_jwt

VALID_PLANS = {"free", "pro", "business"}

settings = get_settings()
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["billing"])

PAYSTACK_API_BASE = "https://api.paystack.co"

#: Events that mean a paid plan is no longer being paid for. The plan ends NOW:
#: the charge failed, the subscription was disabled by the customer or Paystack,
#: or the money was disputed. Not downgrading on these is how a cancelled
#: subscription quietly keeps its entitlements forever.
_IMMEDIATE_END_EVENTS = {
    "subscription.disable",
    "invoice.payment_failed",
    "charge.failed",
    "charge.dispute.create",
    "charge.dispute.created",
}

#: The customer turned off renewal but has already paid for the current period,
#: so access continues until the period ends (deferred, not revoked).
_DEFERRED_END_EVENTS = {"subscription.not_renew"}


def _period_end(data: dict) -> datetime | None:
    """The end of the period already paid for, if the provider tells us one."""
    raw = (data.get("subscription") or {}).get("next_payment_date") or data.get(
        "next_payment_date"
    )
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


async def downgrade_expired_plans() -> int:
    """Downgrade every plan whose paid period has ended. Idempotent.

    Run at startup and after each plan-ending event, so a deployment that was
    down when a period expired still ends the plan on the next boot.
    """
    try:
        pool = await get_db_pool()
        async with pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE users SET plan = 'free', plan_ends_at = NULL "
                "WHERE plan_ends_at IS NOT NULL AND plan_ends_at <= NOW() "
                "AND plan <> 'free'"
            )
    except Exception:
        logger.exception("Plan-expiry sweep failed")
        return 0
    try:
        return int(str(result).split()[-1])
    except (ValueError, IndexError):
        return 0


async def _end_plan(conn, user_id: UUID, when: datetime) -> None:
    """End (or schedule the end of) one user's paid plan.

    One statement, guarded so a retry is a no-op: a plan that already expired
    is free, and a later expiry never moves backwards.
    """
    await conn.execute(
        "UPDATE users SET "
        "plan = CASE WHEN $2 <= NOW() THEN 'free' ELSE plan END, "
        "plan_ends_at = CASE WHEN $2 <= NOW() THEN NULL ELSE $2 END "
        "WHERE id = $1 AND plan <> 'free'",
        user_id,
        when,
    )


async def _plan_event_user(conn, data: dict) -> UUID | None:
    """Resolve the account a plan-ending event is about.

    Subscription events do not always carry our metadata, but they do carry the
    customer's email. Both paths are validated before use.
    """
    raw = (data.get("metadata") or {}).get("user_id")
    if raw:
        try:
            return UUID(str(raw))
        except (ValueError, TypeError, AttributeError):
            return None
    email = (data.get("customer") or {}).get("email")
    if email:
        found = await conn.fetchval(
            "SELECT id FROM users WHERE lower(email) = lower($1)", str(email)
        )
        return found
    return None

PLANS = {
    "free": {"name": "Free", "limit_gb": 100, "plan_code": None, "amount": 0},
    "pro": {
        "name": "Pro",
        "limit_gb": 1024,
        "plan_code": settings.paystack_plan_pro,
        "amount": settings.paystack_amount_pro,
    },
    "business": {
        "name": "Business",
        "limit_gb": float("inf"),
        "plan_code": settings.paystack_plan_business,
        "amount": settings.paystack_amount_business,
    },
}

# plan_code -> tier. The webhook trusts the plan_code on Paystack's own charge
# object (a server-side field, never client-supplied) as authoritative for the
# subscription the customer actually paid for.
PLAN_CODE_TO_TIER = {
    p["plan_code"]: tier for tier, p in PLANS.items() if p["plan_code"]
}

_PAYSTACK_HEADERS = {
    "Authorization": f"Bearer {settings.paystack_secret_key}",
    "Content-Type": "application/json",
}


@router.get("/status", response_model=BillingStatus)
async def get_billing_status(user_id: UUID = Depends(get_current_user_id)):
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT plan FROM users WHERE id = $1", user_id
        )
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        month = datetime.now(UTC).strftime("%Y-%m")
        usage = await conn.fetchrow(
            "SELECT total_gb_used FROM usage_records WHERE user_id = $1 AND month = $2",
            user_id, month,
        )
        usage_gb = round(usage["total_gb_used"], 2) if usage else 0

        plan = user["plan"]
        limit_gb = PLANS.get(plan, PLANS["free"])["limit_gb"]

    return BillingStatus(
        plan=plan,
        usage_gb=usage_gb,
        limit_gb=limit_gb,
        can_upgrade=plan != "business",
    )


def _plan_code_to_tier() -> dict[str, str]:
    return {p["plan_code"]: tier for tier, p in PLANS.items() if p["plan_code"]}


async def _verify_transaction(reference: str) -> dict | None:
    """Ask Paystack what actually happened for ``reference``.

    Returns the ``data`` object on a 2xx, or None when Paystack does not know
    the reference. Any transport failure raises: a reconcile that cannot reach
    the provider must not guess.

    This is the same call the AI console makes before crediting a pack; the CDN
    webhook trusts the signed payload alone, which is fine for the normal path
    (the signature proves the amount) but not for repairing one.
    """
    async with httpx.AsyncClient(
        base_url=PAYSTACK_API_BASE, headers=_PAYSTACK_HEADERS, timeout=15
    ) as client:
        resp = await client.get(f"/transaction/verify/{reference}")
    if resp.status_code == 404:
        return None
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail="Paystack verify failed")
    body = resp.json()
    if not body.get("status"):
        return None
    return body.get("data") or {}


@router.post("/admin/reconcile", response_model=ReconcileResponse)
async def reconcile_charge(
    data: ReconcileRequest,
    admin_id: UUID = Depends(require_admin_jwt),
):
    """Grant the plan for a charge Paystack really took, exactly once.

    **Why this exists.** A `charge.success` whose amount or currency does not
    match the plan is refused and its event id recorded, so Paystack's retries
    stop there (review F-05). That is correct for a forgery and for a price
    mismatch — retrying cannot fix either — but it leaves a customer who has
    paid without the plan, and the only recovery was hand-editing the database.

    The rules this action follows:

    * **the provider is the authority, not the webhook**: the reference is
      re-verified against Paystack, so a staff member cannot grant a plan for a
      payment that does not exist;
    * **exactly once**: the reference is claimed in `billing_reconciliations`
      with an `ON CONFLICT DO NOTHING … RETURNING`, so a double click, a retry,
      or two admins racing produce one grant (the loser sees
      `already_reconciled`);
    * **audited**: the actor, the amount Paystack reported and the amount the
      plan expects are all written to the row and to the security-event feed.

    It deliberately does NOT check the amount against the plan: reconciling is
    for the case where those disagree and the money is real.
    """
    reference = data.reference.strip()
    if not reference or len(reference) > 128:
        raise HTTPException(status_code=400, detail="Invalid reference")

    verified = await _verify_transaction(reference)
    if not verified:
        raise HTTPException(status_code=404, detail="Unknown Paystack reference")
    if verified.get("status") != "success":
        raise HTTPException(
            status_code=409,
            detail=f"Paystack reports status {verified.get('status')!r}; nothing to reconcile",
        )

    plan_code = (verified.get("plan") or {}).get("plan_code")
    tier = _plan_code_to_tier().get(plan_code)
    if tier is None:
        raise HTTPException(
            status_code=409,
            detail="Charge does not name a subscription plan this deployment sells",
        )

    metadata = verified.get("metadata") or {}
    try:
        user_id = UUID(str(metadata.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        # The customer is identified by metadata because the email on the charge
        # can have changed since. Without it there is no safe target.
        raise HTTPException(
            status_code=409, detail="Charge carries no user_id metadata"
        )

    amount = verified.get("amount")
    currency = verified.get("currency")
    pool = await get_db_pool()
    async with pool.acquire() as conn, conn.transaction():
        claim = await conn.fetchrow(
            """
                INSERT INTO billing_reconciliations
                    (reference, tier, amount_minor, currency, reconciled_by)
                VALUES ($1,$2,$3,$4,$5)
                ON CONFLICT (reference) DO NOTHING
                RETURNING id
                """,
            reference,
            tier,
            amount if isinstance(amount, int) else 0,
            str(currency or ""),
            admin_id,
        )
        if claim is None:
            existing = await conn.fetchrow(
                "SELECT tier, reconciled_at FROM billing_reconciliations "
                "WHERE reference = $1",
                reference,
            )
            return ReconcileResponse(
                reference=reference,
                tier=tier,
                granted=False,
                already_reconciled=True,
                amount_minor=amount if isinstance(amount, int) else 0,
                currency=str(currency or ""),
                expected_amount=PLANS[tier]["amount"],
                reconciled_at=str(existing["reconciled_at"]) if existing else None,
            )
        updated = await conn.fetchrow(
            "UPDATE users SET plan = $1 WHERE id = $2 RETURNING id", tier, user_id
        )
        if updated is None:
            # Roll the claim back: the reference must stay claimable once the
            # right user id is known.
            raise HTTPException(status_code=404, detail="Unknown user_id metadata")

    record_money_event(
        "billing_reconciled",
        detail=(
            f"{admin_id} granted {tier} to {user_id} for {reference} "
            f"(paid {amount!r} {currency!r}, plan expects "
            f"{PLANS[tier]['amount']} {settings.paystack_currency})"
        ),
    )
    logger.info(
        "billing: plan granted by reconcile — user=%s plan=%s reference=%s",
        user_id,
        tier,
        reference,
    )
    logger.warning(
        "billing reconcile: admin %s granted %s to %s for %s (paid %r %r)",
        admin_id,
        tier,
        user_id,
        reference,
        amount,
        currency,
    )
    return ReconcileResponse(
        reference=reference,
        tier=tier,
        granted=True,
        already_reconciled=False,
        amount_minor=amount if isinstance(amount, int) else 0,
        currency=str(currency or ""),
        expected_amount=PLANS[tier]["amount"],
        reconciled_at=None,
    )


@router.post("/create-checkout", response_model=CheckoutResponse)
async def create_checkout(
    data: CheckoutRequest,
    user_id: UUID = Depends(get_current_user_id),
):
    """Create a Paystack checkout session against a recurring plan.

    Paystack identifies the customer by email and starts the subscription when
    the plan code is included on ``transaction/initialize``. The response's
    ``authorization_url`` is the hosted checkout page the browser redirects to.
    """
    plan = data.plan
    plan_config = PLANS.get(plan)
    if plan_config is None or plan == "free" or not plan_config["plan_code"]:
        raise HTTPException(status_code=400, detail="Invalid plan")

    pool = await get_db_pool()
    async with pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT email FROM users WHERE id = $1", user_id
        )
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

    try:
        async with httpx.AsyncClient(
            base_url=PAYSTACK_API_BASE, headers=_PAYSTACK_HEADERS, timeout=15
        ) as client:
            resp = await client.post(
                "/transaction/initialize",
                json={
                    "email": user["email"],
                    "amount": plan_config["amount"],
                    "plan": plan_config["plan_code"],
                    "currency": settings.paystack_currency,
                    "callback_url": f"{settings.app_url}/billing?success=true",
                    "metadata": {"user_id": str(user_id), "plan": plan},
                },
            )
        if resp.status_code != 200:
            logger.error(
                "Paystack initialize failed for user %s (HTTP %s): %s",
                user_id, resp.status_code, resp.text[:500],
            )
            raise HTTPException(
                status_code=502, detail="Checkout failed. Please try again."
            )
        try:
            body = resp.json()
        except ValueError:
            logger.error(
                "Paystack initialize returned non-JSON for user %s: %s",
                user_id, resp.text[:500],
            )
            raise HTTPException(
                status_code=502, detail="Checkout failed. Please try again."
            )
        if not body.get("status"):
            logger.error(
                "Paystack initialize returned status=false for user %s: %s",
                user_id, resp.text[:500],
            )
            raise HTTPException(
                status_code=502, detail="Checkout failed. Please try again."
            )
        # The browser is redirected to this URL, so it is validated before it
        # leaves the server: https + Paystack's checkout host only. The response
        # body is not signed, so a hostile or downgraded value here would make
        # our checkout flow an open redirect (app/checkout_url.py).
        authorization_url = body.get("data", {}).get("authorization_url")
        if not is_safe_checkout_url(authorization_url):
            logger.error(
                "Paystack initialize returned an unacceptable authorization_url "
                "for user %s — refusing to redirect the browser",
                user_id,
            )
            raise HTTPException(
                status_code=502, detail="Checkout failed. Please try again."
            )
        return CheckoutResponse(url=authorization_url)
    except httpx.HTTPError as e:
        logger.error("Paystack checkout session failed for user %s: %s", user_id, e)
        raise HTTPException(
            status_code=502, detail="Checkout failed. Please try again."
        )


async def _event_seen(event_id: str | None, redis) -> bool:
    """Has this Paystack event already been applied? Redis first, then Postgres."""
    if not event_id:
        return False
    if redis is not None:
        try:
            if await redis.get(f"webhook:{event_id}"):
                return True
        except Exception:
            logger.warning("webhook: Redis idempotency check failed, falling back to Postgres")
    try:
        pool = await get_db_pool()
        async with pool.acquire() as conn:
            # `SELECT 1` returns exactly 1; compare to it rather than to
            # truthiness, so an unrelated value can never read as "seen".
            return (
                await conn.fetchval(
                    "SELECT 1 FROM webhook_events WHERE event_id = $1", str(event_id)
                )
            ) == 1
    except Exception:
        # A DB error must not turn a live event into a 500: the handler below is
        # idempotent by construction, so re-applying is the safe direction.
        logger.warning("webhook: Postgres idempotency check failed for %s", event_id)
        return False


async def _remember_event(event_id: str | None, event_type: str | None) -> None:
    """Persist the event id (best-effort; Redis already recorded it)."""
    if not event_id:
        return
    try:
        pool = await get_db_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO webhook_events (event_id, event_type) VALUES ($1, $2) "
                "ON CONFLICT (event_id) DO NOTHING",
                str(event_id),
                event_type,
            )
    except Exception:
        logger.warning("webhook: could not persist event marker for %s", event_id)


@router.post("/webhook")
async def paystack_webhook(request: Request):
    """Handle Paystack webhook events.

    Signature: HMAC-SHA512 hex of the raw request body keyed by the Paystack
    SECRET key (Paystack has no separate webhook secret), delivered in the
    ``x-paystack-signature`` header.
    """
    payload = await request.body()
    sig_header = request.headers.get("x-paystack-signature", "")

    expected = hmac.new(
        settings.paystack_secret_key.encode(), payload, hashlib.sha512
    ).hexdigest()
    if not sig_header or not hmac.compare_digest(sig_header, expected):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    try:
        event = json.loads(payload)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    data = event.get("data") or {}
    event_id = data.get("id") or event.get("id")

    # Idempotency — the marker is set only AFTER the event is processed, never
    # before. (Setting it first and then failing on a transient DB error would
    # swallow Paystack's retry: the retry would hit "Already processed" and the
    # plan grant / payout status update would be permanently lost.) Every
    # handler below is an idempotent UPDATE guarded by a state check, so a
    # retry after a crash-before-marker-set re-applies harmlessly.
    redis = await get_redis()

    async def mark_processed() -> None:
        """Record this event id as handled.

        Two stores on purpose (R-10): Redis is the fast path, Postgres is the one
        that survives a Redis flush or eviction. Before this, idempotency was
        Redis-only, so a restart that lost the key would re-apply the event —
        harmless for a plan grant (same tier), but the durable copy is what makes
        "already processed" a fact rather than a cache hit.
        """
        if redis is not None and event_id:
            await redis.setex(f"webhook:{event_id}", 86400, "1")
        await _remember_event(event_id, event.get("event"))

    if event_id and await _event_seen(event_id, redis):
        return {"detail": "Already processed"}

    event_type = event.get("event")

    try:
        if event_type == "charge.success":
            # Business-logic gate: only a settled, successful charge upgrades a
            # plan — a failed charge must never be a free-upgrade bypass.
            if data.get("status") != "success":
                logger.warning(
                    "Paystack charge.success with status=%r — ignoring",
                    data.get("status"),
                )
                await mark_processed()
                return {"detail": "Charge not successful, ignoring"}

            # One-time charges carry no `plan` — only subscription charges do.
            # The plan_code is Paystack's own server-side field (never supplied
            # by the client), so it is authoritative for what was paid for.
            plan_code = (data.get("plan") or {}).get("plan_code")
            tier = PLAN_CODE_TO_TIER.get(plan_code)
            if tier is None:
                await mark_processed()
                return {"detail": "Not a subscription charge, ignoring"}

            # R-10: the signature proves Paystack sent this, not that the money
            # matches the plan being granted. Recompute the price server-side and
            # refuse a mismatch — the AI billing path already did this and the two
            # money paths should not disagree about what "paid for" means.
            paid = data.get("amount")
            currency = data.get("currency")
            expected_amount = PLANS[tier]["amount"]
            if (
                not isinstance(paid, int)
                or paid < expected_amount
                or currency != settings.paystack_currency
            ):
                logger.error(
                    "Paystack charge.success for plan %s (%s) does not match the "
                    "price: paid=%r %r expected=%r %r — refusing to grant",
                    tier,
                    plan_code,
                    paid,
                    currency,
                    expected_amount,
                    settings.paystack_currency,
                )
                record_money_event(
                    "billing_amount_mismatch",
                    detail=f"plan={tier} paid={paid!r} {currency!r} expected={expected_amount}",
                )
                await mark_processed()
                raise HTTPException(status_code=400, detail="Charge does not match plan price")

            metadata = data.get("metadata") or {}
            user_id = metadata.get("user_id")

            # Validate metadata before writing, and never trust malformed
            # values (a bad UUID would otherwise 500 the webhook and trigger
            # Paystack retries).
            try:
                parsed_user_id = UUID(user_id) if user_id else None
            except (ValueError, TypeError, AttributeError):
                parsed_user_id = None
            if parsed_user_id is None:
                await mark_processed()
                return {"detail": "Missing/invalid user_id metadata, ignoring"}

            pool = await get_db_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET plan = $1 WHERE id = $2",
                    tier, parsed_user_id,
                )
            await mark_processed()
            # The one positive record of a plan grant. Without it the only
            # evidence a charge was honoured is a database row, which is
            # exactly what a replay test cannot tell apart from a re-grant.
            logger.info(
                "billing: plan granted from webhook — user=%s plan=%s event_id=%s",
                parsed_user_id,
                tier,
                event_id,
            )
            return {"detail": "Webhook received"}

        # Plan-ending events. Nothing used to write 'free', so a cancelled,
        # failed or disputed subscription kept its entitlements forever.
        if event_type in _IMMEDIATE_END_EVENTS or event_type in _DEFERRED_END_EVENTS:
            pool = await get_db_pool()
            async with pool.acquire() as conn:
                user_id = await _plan_event_user(conn, data)
                if user_id is None:
                    logger.warning(
                        "Paystack %s with no identifiable account — ignoring",
                        event_type,
                    )
                    await mark_processed()
                    return {"detail": "Unknown account, ignoring"}
                if event_type in _DEFERRED_END_EVENTS:
                    # Already paid for the current period: keep access until it
                    # ends. With no date from the provider, deferring forever
                    # would be the old bug, so end it now.
                    when = _period_end(data) or datetime.now(UTC)
                else:
                    when = datetime.now(UTC)
                await _end_plan(conn, user_id, when)
            await downgrade_expired_plans()
            await mark_processed()
            return {"detail": "Plan ending recorded"}

        # Paystack Transfers events (admin payouts to M-PESA) — keep the local
        # payout status in sync and notify the admin who initiated the
        # transfer. These never grant a plan (only charge.success does).
        transfer_status_map = {
            "transfer.success": "success",
            "transfer.failed": "failed",
            "transfer.reversed": "reversed",
            "transfer.otp": "otp",
        }
        if event_type in transfer_status_map:
            transfer_code = data.get("transfer_code")
            if not transfer_code:
                await mark_processed()
                return {"detail": "Missing transfer_code, ignoring"}

            pool = await get_db_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT amount_cents, status, created_by FROM payouts "
                    "WHERE transfer_code = $1",
                    transfer_code,
                )
                if not row:
                    logger.warning(
                        "Paystack %s for unknown transfer %s — ignoring",
                        event_type, transfer_code,
                    )
                    await mark_processed()
                    return {"detail": "Unknown transfer, ignoring"}

                new_status = transfer_status_map[event_type]
                # Guard on the current status: a retry after a crash-before-
                # marker-set sees the new status and skips, so the UPDATE and
                # the notification INSERT can never fire twice. UPDATE + INSERT
                # share one transaction — no partial state.
                if row.get("status") != new_status:
                    async with conn.transaction():
                        await conn.execute(
                            "UPDATE payouts SET status = $1, updated_at = NOW() "
                            "WHERE transfer_code = $2",
                            new_status, transfer_code,
                        )
                        if row.get("created_by"):
                            amount_kes = (row["amount_cents"] or 0) / 100
                            await conn.execute(
                                "INSERT INTO notifications "
                                "(user_id, type, message) VALUES ($1, 'payout', $2)",
                                row["created_by"],
                                f"Payout {new_status}: {transfer_code} (KES {amount_kes:,.2f})",
                            )
            await mark_processed()
            return {"detail": "Webhook received"}

        # Unknown event type — nothing to do, but still dedupe it (deterministic
        # no-op) so Paystack doesn't keep redelivering.
        await mark_processed()
        return {"detail": "Webhook received"}
    except HTTPException:
        raise
    except Exception:
        # A processing failure MUST NOT be swallowed as success: Paystack
        # retries non-2xx responses, and the marker was never set, so the
        # retry actually reprocesses. Log for visibility.
        logger.exception("Paystack webhook processing failed (event=%s)", event_type)
        raise HTTPException(status_code=500, detail="Webhook processing failed")
