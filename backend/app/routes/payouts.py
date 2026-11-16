"""Payout routes — Paystack Transfers API (Kenya, M-PESA). Admin-only.

Receiving money (plans) is handled in billing.py; this module is the other half
of the Paystack integration: moving money OUT of the Paystack balance to an
M-PESA wallet. Because every endpoint here either moves money or exposes the
bank/mobile-money details it is paid to, **all** of them use
``require_admin_jwt`` — a long-lived ``tcdn_`` API key must not be able to read
the balance, list recipients or send money (audit F-6's rule, applied to reads
as well as writes). Every transfer also references a recipient that was first
created (and stored) through this module — an admin can never pay an arbitrary
recipient code they typed by hand.

Guards on initiation, in order: a per-transfer cap and a daily total cap, then a
write-ahead row, then Paystack. A transfer above the approval threshold is
recorded as ``pending_approval`` and is **not** sent until a second admin calls
``POST /{reference}/approve``.

Flows (mirroring Seike's Paystack Transfers email 1:1):

  * POST /recipients            → Paystack ``transferrecipient`` (mobile_money,
                                  bank_code MPESA); the returned recipient_code
                                  is stored locally.
  * POST /                      → Paystack ``transfer`` (source=balance) with
                                  the recipient_code; the returned transfer_code
                                  is stored locally with its initial status
                                  (pending / otp / ...).
  * GET /{transfer_code}        → Paystack ``transfer/{code}``; local status is
                                  refreshed from the authoritative response.
  * Webhook (billing.py)        → transfer.success / transfer.failed /
                                  transfer.reversed update the local status and
                                  notify the creating admin.

Amounts are in the currency's smallest unit (KES cents) for the Paystack API —
same convention as the payment side (KES 4,000 plan = amount 400000). The UI
works in whole KES; this module converts (and stores cents).
"""
import logging
import uuid
from uuid import UUID

import httpx
from asyncpg.exceptions import UniqueViolationError
from fastapi import APIRouter, Depends, HTTPException

from ..config import get_settings
from ..database import get_db_pool
from ..models import (
    PayoutBalanceResponse,
    PayoutInitiateRequest,
    PayoutRecipientCreate,
    PayoutRecipientResponse,
    PayoutResponse,
)
from ..security import contains_control_chars
from ..security_events import record as record_event
from .admin import require_admin_jwt

# Same secret key + API base as the payment side (billing.py) — one source of
# truth; billing does not import this module, so there is no import cycle.
from .billing import _PAYSTACK_HEADERS, PAYSTACK_API_BASE

settings = get_settings()
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing/payouts", tags=["payouts"])

# Paystack's documented KES mobile-money floor is 1000 cents (KES 10.00).
# Anything below that is rejected before it ever reaches the API. (Verify
# against the live account — if the floor is ever raised, bump this to match.)
MIN_TRANSFER_CENTS = 1000

#: Advisory-lock key for the daily payout cap (R-09). Arbitrary but FIXED: every
#: worker must use the same number for the lock to serialise anything.
_PAYOUT_CAP_LOCK_KEY = 7080_6009


async def _mark_unconfirmed(pool, reference: str) -> None:
    """Record a transfer whose outcome we could not observe.

    Not ``failed``: a timeout after Paystack accepted the request may still have
    moved money, and labelling that row failed would invite a second transfer.
    ``unconfirmed`` keeps the reference single-use and hands the call to the
    operator (and to the transfer.* webhook, which matches on transfer_code once
    one is known).
    """
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE payouts SET status = 'unconfirmed', updated_at = NOW() "
                "WHERE reference = $1 AND status = 'initiating'",
                reference,
            )
    except Exception:
        logger.exception("Could not mark payout %s unconfirmed", reference)


async def _send_transfer(pool, *, row, admin_id: UUID) -> PayoutResponse:
    """Call Paystack for a row that is already recorded locally.

    The row exists before this runs, so the worst case is a recorded-but-
    unresolved transfer rather than money that left with no record of it.
    """
    reference = row["reference"]
    payload = {
        "source": "balance",
        "amount": row["amount_cents"],
        "recipient": row["recipient_code"],
        "reason": row["reason"],
        "currency": row["currency"],
        # Paystack dedupes on reference: a retried request returns the original
        # transfer instead of sending the money twice.
        "reference": reference,
    }
    try:
        async with httpx.AsyncClient(
            base_url=PAYSTACK_API_BASE, headers=_PAYSTACK_HEADERS, timeout=15
        ) as client:
            resp = await client.post("/transfer", json=payload)
        if resp.status_code != 200:
            logger.error(
                "Paystack initiate transfer failed (HTTP %s): %s",
                resp.status_code, resp.text[:500],
            )
            await _mark_unconfirmed(pool, reference)
            raise HTTPException(status_code=502, detail="Transfer failed. Please try again.")
        body = resp.json()
        if not body.get("status"):
            await _mark_unconfirmed(pool, reference)
            raise HTTPException(status_code=502, detail="Transfer failed. Please try again.")
        ps_data = body.get("data") or {}
        transfer_code = ps_data.get("transfer_code")
        if not transfer_code:
            await _mark_unconfirmed(pool, reference)
            raise HTTPException(status_code=502, detail="Paystack returned no transfer code.")
    except httpx.HTTPError as exc:
        logger.error("Paystack initiate transfer request failed: %s", exc)
        await _mark_unconfirmed(pool, reference)
        raise HTTPException(status_code=502, detail="Transfer failed. Please try again.")

    async with pool.acquire() as conn:
        try:
            updated = await conn.fetchrow(
                "UPDATE payouts SET transfer_code = $1, status = $2, "
                "updated_at = NOW() WHERE reference = $3 RETURNING *",
                transfer_code,
                ps_data.get("status") or "pending",
                reference,
            )
        except UniqueViolationError:
            # Paystack deduped on our reference and returned a transfer another
            # row already holds: the money moved once, so return that row.
            updated = await conn.fetchrow(
                "SELECT * FROM payouts WHERE transfer_code = $1", transfer_code
            )
    logger.info(
        "Admin %s initiated payout %s (KES %s) to %s",
        admin_id, transfer_code, row["amount_cents"] / 100, row["recipient_code"],
    )
    record_event(
        "payout_initiate",
        detail=f"{admin_id} -> {row['recipient_code']} = KES {row['amount_cents'] / 100:.2f}",
    )
    return _payout_from_row(updated)


async def _reactivate_recipient(pool, recipient_code: str) -> None:
    """Best-effort revert of the local soft-deactivate (used when the Paystack
    call fails — see deactivate_recipient). Never raises: deactivation failure
    already surfaces as a 502; a failed revert is logged and left for retry."""
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE payout_recipients SET active = TRUE WHERE recipient_code = $1",
                recipient_code,
            )
    except Exception:
        logger.exception(
            "Could not revert local deactivation for recipient %s", recipient_code,
        )


def _payout_from_row(row) -> PayoutResponse:
    """Build the API response shape from a `payouts` table row."""
    return PayoutResponse(
        transfer_code=row["transfer_code"],
        recipient_code=row["recipient_code"],
        recipient_name=row.get("recipient_name") or "",
        amount_cents=row["amount_cents"],
        amount_kes=round(row["amount_cents"] / 100, 2),
        currency=row["currency"],
        reason=row.get("reason"),
        status=row["status"],
        reference=row.get("reference"),
        created_at=row["created_at"],
        updated_at=row.get("updated_at"),
    )


@router.get("/balance", response_model=PayoutBalanceResponse)
async def payout_balance(_: UUID = Depends(require_admin_jwt)):
    """Available Paystack balance for the configured currency (KES)."""
    try:
        async with httpx.AsyncClient(
            base_url=PAYSTACK_API_BASE, headers=_PAYSTACK_HEADERS, timeout=15
        ) as client:
            resp = await client.get("/balance")
        if resp.status_code != 200:
            logger.error("Paystack balance failed (HTTP %s): %s", resp.status_code, resp.text[:500])
            raise HTTPException(status_code=502, detail="Could not fetch balance. Please try again.")
        body = resp.json()
        if not body.get("status"):
            raise HTTPException(status_code=502, detail="Could not fetch balance. Please try again.")
        for entry in body.get("data") or []:
            if entry.get("currency") == settings.paystack_currency:
                cents = int(entry.get("balance") or 0)
                return PayoutBalanceResponse(
                    currency=entry["currency"],
                    balance_cents=cents,
                    balance_kes=round(cents / 100, 2),
                )
        raise HTTPException(status_code=502, detail=f"No {settings.paystack_currency} balance found")
    except httpx.HTTPError as e:
        logger.error("Paystack balance request failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not fetch balance. Please try again.")


@router.get("/recipients", response_model=list[PayoutRecipientResponse])
async def list_recipients(_: UUID = Depends(require_admin_jwt)):
    """All stored transfer recipients (active and deactivated)."""
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM payout_recipients ORDER BY created_at DESC LIMIT 100"
        )
    return [
        PayoutRecipientResponse(
            recipient_code=r["recipient_code"],
            name=r["name"],
            account_number=r["account_number"],
            bank_code=r["bank_code"],
            bank_name=r.get("bank_name"),
            type=r["type"],
            currency=r["currency"],
            active=bool(r.get("active", True)),
            created_at=r["created_at"],
        )
        for r in rows
    ]


@router.post("/recipients", response_model=PayoutRecipientResponse)
async def create_recipient(
    data: PayoutRecipientCreate,
    admin_id: UUID = Depends(require_admin_jwt),
):
    """Create an M-PESA transfer recipient on Paystack and store it locally.

    `account_number` is the recipient's M-PESA phone number. Paystack returns a
    recipient_code (RCP_...) which is the handle every future transfer uses.
    """
    # Validate BEFORE calling Paystack: `name`/`account_number` are written to
    # payout_recipients verbatim and a control character (NUL) is unstorable in
    # Postgres — reject it as a 400 rather than creating a charge-less Paystack
    # recipient and then 500ing on the INSERT.
    for _label, _value in (("name", data.name), ("account number", data.account_number),
                           ("description", data.description)):
        if _value and contains_control_chars(_value):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid recipient {_label}: control characters are not allowed",
            )
    try:
        async with httpx.AsyncClient(
            base_url=PAYSTACK_API_BASE, headers=_PAYSTACK_HEADERS, timeout=15
        ) as client:
            resp = await client.post(
                "/transferrecipient",
                json={
                    "type": data.type,
                    "name": data.name,
                    "account_number": data.account_number,
                    "bank_code": data.bank_code,
                    "currency": data.currency,
                    "description": data.description,
                },
            )
        if resp.status_code != 200:
            logger.error(
                "Paystack create recipient failed (HTTP %s): %s",
                resp.status_code, resp.text[:500],
            )
            raise HTTPException(status_code=502, detail="Could not create recipient. Please try again.")
        body = resp.json()
        if not body.get("status"):
            raise HTTPException(status_code=502, detail="Could not create recipient. Please try again.")
        ps_data = body.get("data") or {}
        recipient_code = ps_data.get("recipient_code")
        if not recipient_code:
            raise HTTPException(status_code=502, detail="Paystack returned no recipient code.")
    except httpx.HTTPError as e:
        logger.error("Paystack create recipient request failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not create recipient. Please try again.")

    details = ps_data.get("details") or {}
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO payout_recipients
                (recipient_code, name, account_number, bank_code, bank_name,
                 type, currency, created_by)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING *
            """,
            recipient_code,
            data.name,
            data.account_number,
            data.bank_code,
            details.get("bank_name"),
            data.type,
            data.currency,
            admin_id,
        )
    logger.info("Admin %s created payout recipient %s (%s)", admin_id, recipient_code, data.name)
    record_event("payout_recipient_create", detail=f"{admin_id} -> {recipient_code} ({data.name})")
    return PayoutRecipientResponse(
        recipient_code=row["recipient_code"],
        name=row["name"],
        account_number=row["account_number"],
        bank_code=row["bank_code"],
        bank_name=row.get("bank_name"),
        type=row["type"],
        currency=row["currency"],
        active=bool(row.get("active", True)),
        created_at=row["created_at"],
    )


@router.delete("/recipients/{recipient_code}")
async def deactivate_recipient(
    recipient_code: str,
    admin_id: UUID = Depends(require_admin_jwt),
):
    """Deactivate a transfer recipient (local soft-deactivate + Paystack).

    Soft-deactivate locally FIRST so the `active` gate blocks any new transfer
    to this recipient the instant the admin confirms. Paystack's endpoint
    permanently deactivates on their side. The local existence check runs
    before anything else so a 404 can never leave Paystack already deactivated
    for a recipient we don't know about.

    If the Paystack call then fails, the local row is REVERTED to active=TRUE
    (best effort) before the 502 — Paystack is still active, so money can
    still move and the admin can simply retry the deactivation later. Without
    the revert the recipient would be stuck inactive with no re-activate
    endpoint, and recreating it would hit the recipient_code UNIQUE constraint
    (Paystack dedupes recipients by account details and returns the same
    recipient_code).
    """
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM payout_recipients WHERE recipient_code = $1",
            recipient_code,
        )
        if not exists:
            raise HTTPException(status_code=404, detail="Recipient not found")
        # Gate first: block new transfers to this recipient immediately.
        await conn.execute(
            "UPDATE payout_recipients SET active = FALSE WHERE recipient_code = $1",
            recipient_code,
        )

    try:
        async with httpx.AsyncClient(
            base_url=PAYSTACK_API_BASE, headers=_PAYSTACK_HEADERS, timeout=15
        ) as client:
            resp = await client.delete(f"/transferrecipient/{recipient_code}")
        if resp.status_code != 200:
            logger.error(
                "Paystack deactivate recipient failed (HTTP %s): %s",
                resp.status_code, resp.text[:500],
            )
            await _reactivate_recipient(pool, recipient_code)
            raise HTTPException(status_code=502, detail="Could not deactivate recipient.")
        body = resp.json()
        if not body.get("status"):
            await _reactivate_recipient(pool, recipient_code)
            raise HTTPException(status_code=502, detail="Could not deactivate recipient.")
    except httpx.HTTPError as e:
        logger.error("Paystack deactivate recipient request failed: %s", e)
        await _reactivate_recipient(pool, recipient_code)
        raise HTTPException(status_code=502, detail="Could not deactivate recipient.")

    logger.info("Admin %s deactivated payout recipient %s", admin_id, recipient_code)
    record_event("payout_recipient_deactivate", detail=f"{admin_id} -> {recipient_code}")
    return {"detail": "Recipient deactivated"}


@router.get("", response_model=list[PayoutResponse])
async def list_payouts(_: UUID = Depends(require_admin_jwt)):
    """Recent payouts, newest first."""
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM payouts ORDER BY created_at DESC LIMIT 100"
        )
    return [_payout_from_row(r) for r in rows]


@router.post("", response_model=PayoutResponse)
async def initiate_payout(
    data: PayoutInitiateRequest,
    admin_id: UUID = Depends(require_admin_jwt),
):
    """Initiate a transfer from the Paystack balance to a stored recipient.

    `amount` is in whole KES; it is converted to cents (same smallest-unit
    convention as the payment side) before calling Paystack. Only recipients
    created through this module (present in the local table, still active) can
    be paid — an admin can never hand-type a recipient_code.

    Idempotent initiation: the `idempotency_key` is forwarded to Paystack as the
    transfer `reference`. When a caller omits it, the server mints one, so no
    transfer is ever sent without a key. Paystack dedupes on reference, so a
    retry (double-click, network timeout) can never create a second transfer of
    the same money. A locally-stored payout with that reference short-circuits
    before any outbound call, and the DB unique index on reference catches the
    concurrent same-key race (returning the existing row).

    First transfers from a new balance may come back with status "otp"
    (Paystack requires a phone OTP to approve the first payout). The status is
    stored/surfaced as-is and the OTP is completed in the Paystack dashboard
    (Settings -> Preferences) — implementing POST /transfer/finalize_transfer
    is a known follow-up.
    """
    cents = data.amount * 100
    if cents < MIN_TRANSFER_CENTS:
        raise HTTPException(
            status_code=400,
            detail=f"Minimum payout is KES {MIN_TRANSFER_CENTS // 100}",
        )
    if cents > settings.payout_max_cents:
        raise HTTPException(
            status_code=400,
            detail=(
                "Single payout above the configured limit "
                f"(KES {settings.payout_max_cents // 100})"
            ),
        )

    pool = await get_db_pool()

    # Every payout carries a key. A caller that omits one gets a server-minted
    # key instead of a transfer with no idempotency at all — the key is returned
    # as `reference`, so a retry can reuse it and a network timeout cannot turn
    # into a second transfer.
    key = (data.idempotency_key or "").strip() or f"payout-{uuid.uuid4().hex}"

    # Idempotency short-circuit: same key -> same transfer, returned as-is.
    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT * FROM payouts WHERE reference = $1", key
        )
    if existing:
        logger.info(
            "Admin %s re-sent idempotent payout key %s — returning existing %s",
            admin_id, key, existing["transfer_code"],
        )
        return _payout_from_row(existing)

    needs_approval = cents > settings.payout_approval_threshold_cents

    # R-09: the cap used to be read in one connection and acted on after that
    # connection was released, so two concurrent payouts could both see room and
    # both insert — together crossing the cap. The recipient check, the sum, the
    # comparison and the write-ahead INSERT now share ONE transaction holding a
    # transaction-scoped advisory lock, which serialises every initiate across all
    # workers on this database (the lock is released by COMMIT/ROLLBACK, so a
    # crashed request cannot wedge the cap).
    #
    # Write-ahead: the row exists BEFORE the provider is asked to move money, so
    # a crash after Paystack succeeds can never leave an unrecorded transfer.
    # `transfer_code` starts as our reference (unique, and replaced by Paystack's
    # code on success) because it is NOT NULL and we do not have the code yet.
    try:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _PAYOUT_CAP_LOCK_KEY)
            recipient = await conn.fetchrow(
                "SELECT recipient_code, name, active FROM payout_recipients "
                "WHERE recipient_code = $1",
                data.recipient_code,
            )
            if not recipient or not recipient["active"]:
                raise HTTPException(
                    status_code=404,
                    detail="Recipient not found — create it first (or it was deactivated)",
                )
            spent_today = await conn.fetchval(
                "SELECT COALESCE(SUM(amount_cents), 0) FROM payouts "
                "WHERE created_at >= date_trunc('day', NOW()) "
                "AND status NOT IN ('failed', 'reversed')",
            )
            if int(spent_today) + cents > settings.payout_daily_cap_cents:
                record_event(
                    "payout_daily_cap_hit",
                    detail=(
                        f"{admin_id} -> {data.recipient_code} = KES {data.amount}; "
                        f"spent today KES {int(spent_today) / 100:.2f}"
                    ),
                )
                raise HTTPException(
                    status_code=429,
                    detail=(
                        "Daily payout limit reached "
                        f"(KES {settings.payout_daily_cap_cents // 100})"
                    ),
                )
            row = await conn.fetchrow(
                """
                INSERT INTO payouts
                    (transfer_code, recipient_code, recipient_name, amount_cents,
                     currency, reason, status, reference, created_by)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                RETURNING *
                """,
                key,
                data.recipient_code,
                recipient["name"],
                cents,
                settings.paystack_currency,
                data.reason,
                "pending_approval" if needs_approval else "initiating",
                key,
                admin_id,
            )
    except UniqueViolationError:
        # Concurrent same-key initiate: the other request recorded the intent
        # first. Return its row; nothing has been sent twice.
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM payouts WHERE reference = $1", key
            )
        if row is None:
            raise HTTPException(
                status_code=409,
                detail="Transfer already recorded but could not be retrieved — please refresh.",
            )
        return _payout_from_row(row)

    if needs_approval:
        logger.warning(
            "Payout %s (KES %s) needs a second admin: above the KES %s threshold",
            key, data.amount, settings.payout_approval_threshold_cents // 100,
        )
        record_event(
            "payout_pending_approval",
            detail=f"{admin_id} -> {data.recipient_code} = KES {data.amount}",
        )
        return _payout_from_row(row)

    return await _send_transfer(pool, row=row, admin_id=admin_id)


@router.post("/{reference}/approve", response_model=PayoutResponse)
async def approve_payout(
    reference: str,
    admin_id: UUID = Depends(require_admin_jwt),
):
    """Second-admin approval for a transfer above the review threshold.

    The initiating admin's row is already recorded (status ``pending_approval``)
    but nothing was sent. A *different* admin approves it here, and only then is
    Paystack called. Separation of duties is enforced by identity, not by a flag:
    the creator cannot approve their own transfer.
    """
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM payouts WHERE reference = $1", reference
        )
    if row is None:
        raise HTTPException(status_code=404, detail="Transfer not found")
    if row["status"] != "pending_approval":
        raise HTTPException(
            status_code=409,
            detail=f"Transfer is {row['status']}, not awaiting approval",
        )
    if row["created_by"] is not None and row["created_by"] == admin_id:
        raise HTTPException(
            status_code=403,
            detail="A payout must be approved by a second admin",
        )

    async with pool.acquire() as conn:
        claimed = await conn.fetchval(
            "UPDATE payouts SET status = 'initiating', updated_at = NOW() "
            "WHERE reference = $1 AND status = 'pending_approval' RETURNING 1",
            reference,
        )
    if not claimed:
        raise HTTPException(
            status_code=409,
            detail="Transfer was already approved by someone else",
        )
    record_event(
        "payout_approved",
        detail=f"{admin_id} approved {reference} (KES {row['amount_cents'] / 100:.2f})",
    )
    return await _send_transfer(pool, row=row, admin_id=admin_id)


@router.get("/{transfer_code}", response_model=PayoutResponse)
async def fetch_payout(
    transfer_code: str,
    _: UUID = Depends(require_admin_jwt),
):
    """Fetch a transfer from Paystack and refresh the local status.

    The local row is checked FIRST so an unknown transfer_code 404s without
    making an outbound call. The response from Paystack is authoritative — a
    transfer stuck in `pending` locally but `success` upstream gets corrected
    here.
    """
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM payouts WHERE transfer_code = $1",
            transfer_code,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Transfer not found")

    try:
        async with httpx.AsyncClient(
            base_url=PAYSTACK_API_BASE, headers=_PAYSTACK_HEADERS, timeout=15
        ) as client:
            resp = await client.get(f"/transfer/{transfer_code}")
        if resp.status_code != 200:
            logger.error(
                "Paystack fetch transfer failed (HTTP %s): %s",
                resp.status_code, resp.text[:500],
            )
            raise HTTPException(status_code=502, detail="Could not fetch transfer.")
        body = resp.json()
        if not body.get("status"):
            raise HTTPException(status_code=502, detail="Could not fetch transfer.")
        ps_data = body.get("data") or {}
    except httpx.HTTPError as e:
        logger.error("Paystack fetch transfer request failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not fetch transfer.")

    async with pool.acquire() as conn:
        new_status = ps_data.get("status")
        if new_status and new_status != row["status"]:
            await conn.execute(
                "UPDATE payouts SET status = $1, updated_at = NOW() WHERE transfer_code = $2",
                new_status,
                transfer_code,
            )
            row = await conn.fetchrow(
                "SELECT * FROM payouts WHERE transfer_code = $1",
                transfer_code,
            )
    return _payout_from_row(row)
