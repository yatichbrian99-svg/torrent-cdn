"""TCDN-AI coordinator API (``/api/ai/v1``).

Auth split, deliberately:

* developer endpoints authenticate with an **AI API key** (HMAC-hashed at rest);
* worker endpoints are self-authenticating — the body is signed by the node's
  identity key, and the coordinator looks the key up by node id;
* admin endpoints use the repo's existing **admin JWT** dependency and can never
  be reached with an AI API key.

The router does no business logic: it validates transport concerns (size, rate,
auth), then delegates to ``Coordinator``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, Response

from tcdn_ai_sdk.protocol import (
    FINAL_FRAME,
    MAX_FRAME_BYTES,
    ProtocolError,
    decode_frames,
    encode_frame,
)

from ..database import get_db_pool, get_redis, spawn_background
from ..routes.admin import require_admin_jwt
from ..security import get_client_ip
from .canary_bank import install_from_path
from .clock import now_unix
from .config import AISettings, get_ai_settings
from .errors import (
    AIError,
    AuthenticationError,
    ConflictError,
    LimitExceeded,
    PayloadTooLarge,
    UnavailableError,
    ValidationError,
)
from .keyring import KeyRing, load_keyring
from .models import (
    AckPayload,
    BalanceResponse,
    CoordinatorKeyResponse,
    KillSwitchRequest,
    ModelInfo,
    NodeRegistrationResponse,
    PlacementRequest,
    RefundRequest,
    SettlementResponse,
    SignedEnvelope,
    TicketResponse,
    UsageResponse,
)
from .ratelimit import TokenBucketLimiter
from .service import AuthContext, Coordinator
from .status import admin_posture, admin_worker_health, build_status
from .store import PostgresStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ai/v1", tags=["tcdn-ai"])
admin_router = APIRouter(prefix="/api/ai/v1/admin", tags=["tcdn-ai-admin"])
# Mounted only when TCDN_AI_PULL_TRANSPORT is on (C3/R6). Off means these
# paths do not exist at all, not that they answer 503.
pull_router = APIRouter(prefix="/api/ai/v1", tags=["tcdn-ai-pull"])

_coordinator: Coordinator | None = None
_coordinator_override: Coordinator | None = None
_keyring_singleton: KeyRing | None = None
_key_limiter: TokenBucketLimiter | None = None
_ip_limiter: TokenBucketLimiter | None = None


def reset_for_tests() -> None:
    """Clear process singletons (tests only)."""
    global \
        _coordinator, \
        _coordinator_override, \
        _keyring_singleton, \
        _key_limiter, \
        _ip_limiter
    _coordinator = None
    _coordinator_override = None
    _keyring_singleton = None
    _key_limiter = None
    _ip_limiter = None


def set_coordinator_for_tests(coordinator: Coordinator | None) -> None:
    global _coordinator_override
    _coordinator_override = coordinator


def _keyring(settings: AISettings) -> KeyRing:
    global _keyring_singleton
    if _keyring_singleton is None:
        _keyring_singleton = load_keyring(settings)
    return _keyring_singleton


async def get_coordinator() -> Coordinator:
    global _coordinator
    if _coordinator_override is not None:
        return _coordinator_override
    if _coordinator is None:
        settings = get_ai_settings()
        pool = await get_db_pool()
        store = PostgresStore(pool, settings)
        redis_client = await get_redis()
        pull_store = None
        if settings.pull_transport_enabled:
            # A dedicated, bounded pool: one connection is held for the whole
            # long-poll, so parks must not compete with tickets/nonces.
            from .pull import PullStore

            # The pull store is its own database (TCDN_AI_REDIS_URL), never the
            # CDN's cache: see app/ai/pull_redis.py. The mount decision refuses
            # a deployment without it, so an empty value here means this call is
            # running outside a mounted app (a test harness), and no pull store
            # is built rather than silently borrowing the cache URL.
            redis_url = settings.pull_redis_url()
            if redis_url:
                pull_store = PullStore.from_url(redis_url, settings)
        _coordinator = Coordinator(
            store=store,
            keyring=_keyring(settings),
            settings=settings,
            redis_client=redis_client,
            pull_store=pull_store,
            clock=now_unix,
        )
    return _coordinator


def _limiters(settings: AISettings) -> tuple[TokenBucketLimiter, TokenBucketLimiter]:
    global _key_limiter, _ip_limiter
    if _key_limiter is None:
        _key_limiter = TokenBucketLimiter(
            rate_per_minute=settings.rate_limit_per_minute,
            burst=settings.rate_limit_burst,
        )
    if _ip_limiter is None:
        _ip_limiter = TokenBucketLimiter(
            rate_per_minute=settings.rate_limit_per_minute * 2,
            burst=settings.rate_limit_burst * 2,
        )
    return _key_limiter, _ip_limiter


def _bearer(request: Request, x_api_key: str | None) -> str:
    header = request.headers.get("authorization", "")
    raw = (
        header[7:].strip()
        if header.lower().startswith("bearer ")
        else (x_api_key or "")
    )
    if not raw:
        raise AuthenticationError("missing API key")
    return raw


async def enforce_body_size(
    request: Request,
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> None:
    """Reject oversized bodies before they are parsed.

    Signed endpoints (receipts, heartbeats, attestations, payment webhooks) do
    not authenticate with an API key, so they must apply the same limit as
    ``authenticate`` explicitly -- otherwise an anonymous caller can make the
    process buffer an arbitrarily large JSON body.
    """
    content_length = request.headers.get("content-length")
    if content_length is None:
        return
    try:
        declared = int(content_length)
    except ValueError as exc:
        raise ValidationError("invalid Content-Length header") from exc
    if declared > coordinator.settings.max_body_bytes:
        raise PayloadTooLarge("request body is too large")


async def authenticate(
    request: Request,
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> AuthContext:
    await enforce_body_size(request, coordinator)

    raw = _bearer(request, x_api_key)
    auth = await coordinator.authenticate(raw)

    ip = get_client_ip(request) or "unknown"
    key_limiter, ip_limiter = _limiters(coordinator.settings)
    # ``allow`` is async — calling it without awaiting returned a truthy coroutine
    # and silently disabled both buckets.
    key_result = await key_limiter.allow(f"key:{auth.key_prefix}")
    if not key_result.allowed:
        raise LimitExceeded(
            "rate limit exceeded for this API key",
            code="rate_limited",
            details={"retry_after": key_result.retry_after_seconds},
        )
    ip_result = await ip_limiter.allow(f"ip:{ip}")
    if not ip_result.allowed:
        raise LimitExceeded(
            "rate limit exceeded for this client address", code="rate_limited"
        )
    return auth


# ── catalogue ───────────────────────────────────────────────────────────────


@router.get("/status")
async def deployment_status(
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Unauthenticated liveness surface: build, flag, dependencies, workers.

    Public on purpose and detail-free (counts and ages, never node ids or
    endpoints) so an owner can check staging from a browser or curl. See
    ``app/ai/status.py`` for what is deliberately absent.
    """
    return await build_status(coordinator)


@router.get("/models", response_model=list[ModelInfo])
async def list_models(
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> list[ModelInfo]:
    Coordinator.require_scope(auth, "inference")
    return await coordinator.list_models()


# ── placement ───────────────────────────────────────────────────────────────


@router.post("/placements", response_model=TicketResponse)
async def create_placement(
    request: PlacementRequest,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    # Optional, but a retry is the difference between one hold and two. See
    # Coordinator.place: the replay is scoped to the account and refuses a
    # reused key with a different body.
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> TicketResponse:
    placed = await coordinator.place(auth, request, idempotency_key=idempotency_key)
    # Direct mode: returning the ticket to the client IS the dispatch — the
    # client will connect to the worker itself — so the marker is set before the
    # response leaves, and a timeout after this point is never "abandoned".
    await coordinator.mark_dispatched(placed.job_id)
    return placed


# ── receipts / acks ─────────────────────────────────────────────────────────


# The body is the settlement for a customer job and the run's own result for a
# verification or a canary: all three report on this one route because the wire
# must not tell them apart (C9/X4). No single response model fits all three, so
# the payload is returned as-is.
@router.post("/jobs/{job_id}/receipt", response_model=None)
async def submit_receipt(
    job_id: str,
    envelope: SignedEnvelope,
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    _limit: Annotated[None, Depends(enforce_body_size)],
) -> Any:
    if envelope.payload.get("job_id") != job_id:
        raise ValidationError(
            "receipt job_id does not match the path", code="job_mismatch"
        )
    return await coordinator.submit_receipt(envelope)


@router.post("/jobs/{job_id}/ack", response_model=SettlementResponse)
async def submit_ack(
    job_id: str,
    ack: AckPayload,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> SettlementResponse:
    return await coordinator.submit_ack(auth, job_id, ack)


# ── node registry ───────────────────────────────────────────────────────────


@router.post("/nodes/register", response_model=NodeRegistrationResponse)
async def register_node(
    envelope: SignedEnvelope,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> NodeRegistrationResponse:
    return await coordinator.register_node(auth, envelope)


@router.post("/nodes/heartbeat")
async def heartbeat(
    envelope: SignedEnvelope,
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    _limit: Annotated[None, Depends(enforce_body_size)],
) -> dict:
    return await coordinator.heartbeat(envelope)


@pull_router.post("/nodes/{node_id}/pull")
async def park_node(
    node_id: str,
    envelope: SignedEnvelope,
    request: Request,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    _limit: Annotated[None, Depends(enforce_body_size)],
):
    """Long-poll for one job: 200 with a sealed envelope, or 204 on timeout.

    No database connection is held while parked: the node lookup and signature
    check finish before the blocking pop starts. The park budget is per
    instance, and the blocking connection comes from the dedicated park pool.
    """
    payload, _node = await coordinator.authorize_pull(auth, envelope)
    if payload.node_id != node_id:
        raise ValidationError(
            "park node_id does not match the path", code="node_mismatch"
        )
    pull = coordinator.pull
    if pull is None:
        raise UnavailableError(
            "pull transport is not configured on this coordinator",
            code="pull_store_unavailable",
            details={"retry_after": 2},
        )
    if not pull.try_acquire_park():
        raise UnavailableError(
            "this instance has no free park slots",
            code="pull_capacity",
            details={"retry_after": 1, "capacity": pull.capacity},
        )
    task = spawn_background(pull.open_park(node_id, payload.wait_seconds))
    try:
        while not task.done():
            if await request.is_disconnected():
                task.cancel()
                break
            await asyncio.sleep(0.2)
        if task.cancelled():
            return Response(status_code=204)
        try:
            item = await task
        except asyncio.CancelledError:
            return Response(status_code=204)
    finally:
        pull.release_park()
    if item is None:
        return Response(status_code=204)
    # The worker must acknowledge the handoff with its own signature (G3); the
    # park response only carries the random claim id it will sign.
    return JSONResponse(
        {
            "job_id": item["job_id"],
            "claim_id": item.get("claim_id"),
            "sealed": item.get("sealed"),
        }
    )


@pull_router.post("/jobs/{job_id}/pull-start")
async def pull_start(
    job_id: str,
    envelope: SignedEnvelope,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    _limit: Annotated[None, Depends(enforce_body_size)],
) -> dict:
    """Signed start-ack: only the node holding this claim can acknowledge it."""
    return await coordinator.ack_pull_started(auth, job_id, envelope)


@pull_router.post("/jobs/{job_id}/pull-frames")
async def upload_pull_frames(
    job_id: str,
    request: Request,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    x_tcdn_node_id: Annotated[str | None, Header(alias="X-TCDN-Node-Id")] = None,
    x_tcdn_claim_id: Annotated[str | None, Header(alias="X-TCDN-Claim-Id")] = None,
    x_tcdn_sent_at: Annotated[str | None, Header(alias="X-TCDN-Sent-At")] = None,
    x_tcdn_signature: Annotated[str | None, Header(alias="X-TCDN-Signature")] = None,
):
    """Stream sealed worker frames into the job's Redis stream (F1).

    The proof is the same signed claim document as the start-ack, carried in
    headers because the body is the frame stream. Frames are parsed as they
    arrive, capped per frame and in total, and appended one at a time so a
    consumer can start before the upload ends. An upload no consumer reads is
    aborted rather than left to fill Redis.
    """
    if not (x_tcdn_node_id and x_tcdn_claim_id and x_tcdn_sent_at and x_tcdn_signature):
        raise AuthenticationError(
            "the upload requires node, claim, sent_at and signature headers",
            code="missing_pull_proof",
        )
    try:
        sent_at = int(x_tcdn_sent_at)
    except ValueError as exc:
        raise ValidationError(
            "sent_at is not an integer", code="bad_pull_proof"
        ) from exc
    await coordinator.authorize_pull_upload(
        auth,
        job_id,
        node_id=x_tcdn_node_id,
        claim_id=x_tcdn_claim_id,
        sent_at=sent_at,
        signature=x_tcdn_signature,
    )
    frames = coordinator.pull_frames
    assert frames is not None  # authorize guaranteed it
    settings = coordinator.settings
    if await frames.exists(job_id) and (
        await frames.length(job_id) < settings.pull_frame_stream_maxlen
    ):
        # A stream that exists but is already at its cap is backpressure below,
        # not a replay: no successful upload can end at the cap and a failed one
        # deletes its stream.
        raise ConflictError(
            "frames were already uploaded for this job", code="pull_upload_replayed"
        )

    started = time.monotonic()
    buffer = b""
    total = 0
    appended = 0
    saw_final = False

    async def _check_backpressure() -> None:
        if await frames.length(job_id) >= settings.pull_frame_stream_maxlen:
            if coordinator.pull is not None:
                coordinator.pull.metrics.record_backpressure()
            raise UnavailableError(
                "the frame stream is full",
                code="pull_backpressure",
                details={"retry_after": 2},
            )
        age = await frames.consumer_age(job_id)
        limit = settings.pull_frame_backpressure_seconds
        if age is None:
            if time.monotonic() - started > limit:
                if coordinator.pull is not None:
                    coordinator.pull.metrics.record_backpressure()
                raise UnavailableError(
                    "no consumer has read this frame stream",
                    code="pull_backpressure",
                    details={"retry_after": 2},
                )
        elif age > limit:
            if coordinator.pull is not None:
                coordinator.pull.metrics.record_backpressure()
            raise UnavailableError(
                "the frame stream consumer has stalled",
                code="pull_backpressure",
                details={"retry_after": 2},
            )

    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > settings.pull_upload_max_bytes:
                raise PayloadTooLarge(
                    "the upload exceeds this deployment's decoded-output cap",
                    code="pull_upload_too_large",
                )
            buffer += chunk
            try:
                decoded, buffer = decode_frames(buffer)
            except ProtocolError as exc:
                raise ValidationError(
                    "malformed frame in the upload", code="bad_frame"
                ) from exc
            for frame in decoded:
                if len(frame.body) > MAX_FRAME_BYTES:
                    raise PayloadTooLarge(
                        "a frame exceeds the protocol frame cap", code="bad_frame"
                    )
                if frame.kind == FINAL_FRAME:
                    try:
                        document = json.loads(frame.body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise ValidationError(
                            "the final frame is not a receipt", code="bad_frame"
                        ) from exc
                    if not isinstance(document, dict) or not document.get("sig"):
                        raise ValidationError(
                            "the final frame is not a signed receipt",
                            code="bad_frame",
                        )
                    saw_final = True
                await _check_backpressure()
                await frames.append(job_id, encode_frame(frame.kind, frame.body))
                appended += 1
        if buffer:
            raise ValidationError(
                "the upload ended inside a frame", code="truncated_frame"
            )
        if not saw_final:
            raise ValidationError(
                "the upload ended without a final receipt frame", code="missing_final"
            )
    except BaseException:
        # A refused upload leaves no half-stream behind; a retry starts clean.
        await frames.delete(job_id)
        raise
    return {"job_id": job_id, "frames": appended, "final": True}


@pull_router.post("/jobs/{job_id}/pull-fail")
async def pull_fail(
    job_id: str,
    envelope: SignedEnvelope,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    _limit: Annotated[None, Depends(enforce_body_size)],
) -> dict:
    """Signed early failure: only the claimed node can release its own hold."""
    return await coordinator.fail_pull_from_node(auth, job_id, envelope)


def include_pull_routes(app, settings: AISettings) -> bool:
    """Mount the pull surface only when the flag is on (R6)."""
    if not settings.pull_transport_enabled:
        return False
    app.include_router(pull_router)
    return True


@router.post("/nodes/{node_id}/attestation-nonce")
async def attestation_nonce(
    node_id: str,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    Coordinator.require_scope(auth, "worker")
    node = await coordinator.store.get_node(node_id)
    if node is None or (node.owner_id and node.owner_id != auth.account_id):
        # Do not confirm that another account's node exists.
        from .errors import NotFoundError

        raise NotFoundError("unknown node")
    return {
        "node_id": node_id,
        "nonce": await coordinator.issue_attestation_nonce(node_id),
    }


@router.post("/attestations")
async def submit_attestation(
    envelope: SignedEnvelope,
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    _limit: Annotated[None, Depends(enforce_body_size)],
) -> dict:
    return await coordinator.attest(auth, envelope)


# ── account ─────────────────────────────────────────────────────────────────


@router.get("/balance", response_model=BalanceResponse)
async def balance(
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> BalanceResponse:
    return await coordinator.balance(auth)


@router.get("/usage", response_model=UsageResponse)
async def usage(
    auth: Annotated[AuthContext, Depends(authenticate)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    limit: int = 100,
) -> UsageResponse:
    return await coordinator.usage(auth, limit=limit)


@router.post("/billing/webhook")
async def payment_webhook(
    request: Request,
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    _limit: Annotated[None, Depends(enforce_body_size)],
) -> dict:
    """Signed provider webhook. No API key: the signature *is* the authority."""
    body = await request.body()
    signature = (
        request.headers.get("x-paystack-signature")
        or request.headers.get("x-tcdn-signature")
        or ""
    )
    return await coordinator.handle_payment_webhook(body, signature)


@router.get("/keys/coordinator", response_model=CoordinatorKeyResponse)
async def coordinator_keys(
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> CoordinatorKeyResponse:
    keys = coordinator.keys()
    return CoordinatorKeyResponse(
        bundle=keys["bundle"], revocations=keys["revocations"]
    )


# ── admin ───────────────────────────────────────────────────────────────────


@admin_router.post("/verification")
async def record_verification(
    job_id: str,
    outputs: dict[str, str],
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Record independent execution hashes for a sampled job."""
    outcome = await coordinator.record_verification(job_id, outputs)
    await coordinator.store.audit(
        "admin.verification_recorded",
        actor=str(admin_uid),
        subject=job_id,
        detail={"status": outcome.status},
    )
    return {
        "status": outcome.status,
        "faulty_nodes": list(outcome.faulty_nodes),
        "detail": outcome.detail,
    }


@admin_router.get("/verification-coverage")
async def verification_coverage(
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """How many sampled jobs actually got a completed comparison.

    C6b/Part 3: coverage is completed / sampled; its complement is a lost
    sample with the reason it was lost. A single-operator fleet is expected to
    report ``no_distinct_owner`` for every sample: no different-owner node
    exists, and the design refuses to fall back to same-owner pairing.
    """
    return {
        "verification": await coordinator.store.verification_coverage(),
        "pairing": "distinct_owner_or_lost_sample",
        "note": (
            "A single-operator fleet cannot be verified: samples become "
            "no_distinct_owner rather than pairing two nodes of one owner, and "
            "no_alternate_node only when a second owner exists but no node of "
            "it is eligible."
        ),
    }


@admin_router.post("/canaries/load")
async def load_canary_bank(
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Load the private canary bank from its configured path (C10/C-PRIV).

    The path is server configuration (``TCDN_AI_CANARY_BANK_FILE``), never a
    request parameter: no admin body can name a file to read. The response is
    counts only -- no prompt, no accepted hash -- so this route can never be
    used to read the bank back out of the registry.
    """
    result = await install_from_path(coordinator)
    await coordinator.store.audit(
        "admin.canary_bank_loaded",
        actor=str(admin_uid),
        subject=result["model_id"],
        detail={
            "loaded": result["loaded"],
            "confirmed": result["confirmed"],
            "retired": result["retired"],
        },
    )
    return result


@admin_router.get("/canaries")
async def canary_bank_status(
    model_id: str,
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Registry counts for one model: live, confirmed, retired, uses.

    Admin-only, and deliberately counts only: the prompts and accepted hashes
    are the bank, and no route returns them.
    """
    del admin_uid  # authentication is the point of this dependency
    probes = await coordinator.list_canary_probes(model_id)
    return {
        "model_id": model_id,
        "probes": len(probes),
        "live": sum(1 for probe in probes if not probe.retired),
        "confirmed": sum(1 for probe in probes if probe.confirmed),
        "retired": sum(1 for probe in probes if probe.retired),
        "uses": sum(probe.use_count for probe in probes),
    }


@admin_router.post("/api-keys")
async def create_api_key(
    account_id: str,
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
    scopes: str = "inference",
) -> dict:
    allowed = {"inference", "worker"}
    requested = tuple(scope.strip() for scope in scopes.split(",") if scope.strip())
    if not requested or not set(requested).issubset(allowed):
        raise ValidationError("scopes must be a subset of inference,worker")
    raw = await coordinator.provision_api_key(account_id, scopes=requested)
    await coordinator.store.audit(
        "admin.api_key_created",
        actor=str(admin_uid),
        subject=account_id,
        detail={"scopes": list(requested)},
    )
    # Shown exactly once; never logged.
    return {"api_key": raw, "account_id": account_id, "scopes": list(requested)}


@admin_router.get("/kill-switch")
async def read_kill_switch(
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Current state of the money-out switch (checklist 5.9)."""
    return await coordinator.payout_status()


@admin_router.post("/kill-switch")
async def set_kill_switch(
    body: KillSwitchRequest,
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Pause or resume refunds and payouts, with an audited reason.

    The switch is stored in the shared ``ai_controls`` row, so every coordinator
    instance honours it and a redeploy cannot quietly clear it.
    """
    state = await coordinator.set_payout_kill_switch(
        paused=body.paused, reason=body.reason, actor=str(admin_uid)
    )
    return {"paused": state["paused"], "state": state}


@admin_router.get("/stores")
async def read_store_posture(
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Where ephemeral state lives and how often Redis has failed (audit V-12).

    Admin-only: the public status page says whether dependencies answer, not
    which security controls are running per process.
    """
    del admin_uid  # authentication is the point of this dependency
    return admin_posture(coordinator)


@admin_router.get("/workers")
async def worker_health(
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Push/pull health counts. Admin-only: the public status keeps its keys."""
    del admin_uid  # authentication is the point of this dependency
    return await admin_worker_health(coordinator)


@admin_router.get("/tokenizer-shadow")
async def read_tokenizer_shadow(
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Canonical-count shadow aggregates: how far the two counts diverge.

    Admin-only and read-only. It reports the distribution and the decided
    go/no-go bar; it changes no price, hold or settlement, because enforcement
    is a later phase decided from this data.
    """
    del admin_uid  # authentication is the point of this dependency
    return await coordinator.shadow_tokenizer_report()


@admin_router.get("/payments-live")
async def read_payments_live(
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Live-purchase posture: flag, allowlist size, caps and the switch."""
    return await coordinator.payments_live_status()


@admin_router.post("/payments-live")
async def set_payments_live(
    body: KillSwitchRequest,
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Pause or resume real credit purchases (money in), with an audited reason.

    Independent of the payouts switch: pausing payouts must not stop customers
    from topping up, and pausing purchases must not strand node earnings.
    """
    state = await coordinator.set_payments_live_kill_switch(
        paused=body.paused, reason=body.reason, actor=str(admin_uid)
    )
    return {"paused": state["paused"], "state": state}


@admin_router.post("/refunds")
async def refund_credits(
    body: RefundRequest,
    admin_uid: Annotated[object, Depends(require_admin_jwt)],
    coordinator: Annotated[Coordinator, Depends(get_coordinator)],
) -> dict:
    """Credit an account as a double-entry ledger transaction (row 4.6).

    ``reference`` is required and doubles as the idempotency key, so a retried
    refund cannot pay twice. The audit row records who, how much and why.
    """
    await coordinator.refund_credits(
        account_id=body.account_id,
        amount_micro=body.amount_micro,
        reason=body.reason,
        reference=body.reference,
    )
    await coordinator.store.audit(
        "admin.refund",
        actor=str(admin_uid),
        subject=body.account_id,
        detail={
            "micro": body.amount_micro,
            "reason": body.reason,
            "reference": body.reference,
        },
    )
    return {
        "status": "refunded",
        "account_id": body.account_id,
        "amount_micro": body.amount_micro,
        "balance_micro": await coordinator.store.balance_micro(body.account_id),
    }


async def expire_jobs_loop(interval_seconds: int = 60) -> None:
    """Background safety net for jobs whose worker died mid-flight."""
    while True:
        try:
            coordinator = await get_coordinator()
            expired = await coordinator.expire_stale_jobs()
            if expired:
                logger.info("expired %s stale AI job(s); holds released", len(expired))
        except Exception as exc:  # never let the sweep kill the process
            logger.warning("stale AI job sweep failed: %s", exc)
        await asyncio.sleep(interval_seconds)


def _canary_period(
    interval: int, jitter_fraction: float, node_id: str, now: int
) -> int:
    """Jittered period before this node's next probe (C10/D1).

    Deterministic in the node and the interval index (so every coordinator
    derives the same schedule and a test can pin it) while still spreading
    probes out instead of firing a whole sweep at the interval boundary.
    """
    cycle = now // interval
    digest = hashlib.sha256(f"{node_id}:{cycle}".encode()).digest()
    fraction = int.from_bytes(digest[:8], "big") / float(2**64)
    return max(1, int(interval * (1 + jitter_fraction * fraction)))


async def dispatch_canaries(coordinator: Coordinator) -> int:
    """Run every scheduled canary and, when idle, probe every due node.

    Dispatch uses ``Gateway``, the same component that sends customer jobs and
    verification runs, so the envelope a node receives is byte-for-byte the
    same shape. Only the coordinator knows the prompt is a known-answer probe.

    C10/D1: the sweep is deterministic, not a random draw. Each eligible
    node has a persisted ``canary_next_due`` (``None`` probes first), the most
    overdue nodes are probed first, ties break by node id, and a successful
    probe sets the next due time with a jittered period. A pull node that is
    not parked keeps its past due time, so the probe is retried next tick.
    """
    from .gateway import Gateway

    settings = coordinator.settings
    batch = settings.canary_dispatch_batch
    if batch <= 0:
        return 0
    # A confirmation re-probe whose window elapsed is closed before anything is
    # dispatched: an expired obligation is evidence of nothing and must not
    # resurrect on a later park.
    await coordinator.expire_canary_obligations()
    runs = await coordinator.store.list_canary_runs(status="scheduled", limit=batch)
    if not runs:
        now = int(coordinator.clock())
        interval = max(30, int(settings.canary_interval_seconds))
        due = sorted(
            (
                node
                for node in await coordinator.store.list_nodes()
                if not node.suspended
                and node.last_heartbeat is not None
                # A pull node that is not parked refuses the handoff and
                # returns None, so its due time stays past: retried next
                # tick, not skipped for an interval.
                and (node.canary_next_due is None or node.canary_next_due <= now)
            ),
            key=lambda node: (node.canary_next_due or 0, node.node_id),
        )
        # ``batch`` caps probes *started*, not nodes looked at. A node that
        # cannot be asked (no confirmed probe, or a pull node between parks)
        # keeps its past due time so it is retried next tick -- but it must not
        # consume the batch, or a fleet of between-parks workers hides every
        # node behind them for as long as it is parked. Every due node is
        # therefore examined; only a started probe counts.
        sent = 0
        for node in due:
            if sent >= batch:
                break
            known = False
            for model_id in node.models:
                if await coordinator.store.list_canary_probes(model_id):
                    known = True
                    break
            if not known:
                # Nothing to ask this node: retry next interval, behind the
                # nodes that can actually be probed.
                await coordinator.store.set_canary_due(node.node_id, now + interval)
                continue
            if (
                await coordinator.schedule_canary(node.node_id, reason="schedule")
                is None
            ):
                continue
            sent += 1
            await coordinator.store.set_canary_due(
                node.node_id,
                now
                + _canary_period(
                    interval, settings.canary_jitter_fraction, node.node_id, now
                ),
            )
        runs = await coordinator.store.list_canary_runs(status="scheduled", limit=batch)
    gateway = Gateway(coordinator)
    sent = 0
    for run in runs:
        assignment = await coordinator.take_canary_assignment(run.job_id)
        if assignment is None:
            continue
        await gateway.run_canary(
            {
                "job_id": run.job_id,
                "assignment": assignment,
                "plaintext": assignment["plaintext"],
            }
        )
        sent += 1
    return sent


async def canary_loop() -> None:
    """Periodic known-answer probes, at ``canary_interval_seconds`` (C8/V2b)."""
    while True:
        interval = 600
        try:
            coordinator = await get_coordinator()
            interval = max(30, int(coordinator.settings.canary_interval_seconds))
            await dispatch_canaries(coordinator)
        except Exception as exc:  # never let the canary sweep kill the process
            logger.warning("canary sweep failed: %s", exc)
        # Tick faster than the interval: the due times spread the probes (D1),
        # so a cheater is caught within interval * (1 + jitter) + tick.
        await asyncio.sleep(max(5, min(60, interval // 6)))


#: Store outages are transient and retryable: tell clients how long to wait so
#: an SDK backs off instead of hammering a coordinator whose Redis is down.
#: The value is deliberately short — Redis reconnects are automatic.
_RETRY_AFTER_FOR_CODE = {
    "rate_limit_unavailable": "2",
    "ticket_store_unavailable": "2",
    # The tokenizer gate is shed, not queued (K3): one second is enough for a
    # slot to free, and telling the client avoids a hot retry loop.
    "tokenizer_busy": "1",
    "tokenizer_timeout": "1",
    # Pull capacity/store outages are transient: a slot frees, or Redis
    # reconnects, without a process restart.
    "pull_capacity": "1",
    # Overload is shed, not queued: no parked worker means try again shortly
    # (C6b/A5). Without this a 503 carried no hint at all.
    "no_eligible_worker": "1",
    "pull_store_unavailable": "2",
    "pull_handoff_failed": "2",
}


async def ai_redis_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """A Redis pool/socket failure on a pull or gateway path is a 503, not a 500.

    C6b/A3: a saturated pool raised ``MaxConnectionsError`` (and a closed socket
    raised ``ConnectionError``) through the generic handler, so a worker or
    client saw ``Internal Server Error`` with no code to retry on. The failure
    is capacity, not a bug: it gets the same stable code as any other pull
    store outage, with a Retry-After the caller can honour.
    """
    logger.warning(
        "ai redis failure %s %s %s",
        request.method,
        request.url.path,
        type(exc).__name__,
    )
    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "message": "the pull store is unavailable or saturated",
                "type": "server_error",
                "param": None,
                "code": "pull_store_unavailable",
            }
        },
        headers={"Retry-After": "1"},
    )


async def ai_error_handler(request: Request, exc: AIError) -> JSONResponse:
    # Codes and messages only: request bodies may contain prompts and are never
    # logged (no-retention invariant). Without this line a rejected receipt is
    # a bare 400 in the access log with no way to tell why.
    logger.info("ai error %s %s %s", request.method, request.url.path, exc.code)
    if request.url.path.endswith("/pull-start"):
        # A refused start-ack is how a handoff is lost; the code (job_failed,
        # pull_claim_expired, stale_pull_request, ...) is the only way to tell
        # a client bug from a coordinator race, and warning level is what the
        # app runs at (C10: a 1-in-40 restart failure was a bare 400 here).
        logger.warning("pull-start rejected %s %s", request.url.path, exc.code)
    headers = {}
    retry_after = exc.details.get("retry_after") or _RETRY_AFTER_FOR_CODE.get(exc.code)
    if retry_after:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(
        status_code=exc.status_code, content=exc.as_body(), headers=headers
    )
