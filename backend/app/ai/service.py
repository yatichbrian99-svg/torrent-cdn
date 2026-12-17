"""Coordinator service — the only place that combines auth, money and placement.

Routes are thin wrappers over these methods so the same guarantees hold whether a
call arrives over HTTP, a test, or the provisioning script.

Ordering rules that matter for money and security:

* A hold is placed **before** the job exists, so a failed job insert releases it
  rather than leaving an untracked reservation.
* A receipt is verified against the worker key registered for the node that was
  *assigned* the job — a valid receipt from a different node is rejected.
* Settlement never bills more than the worker's signed count, and never more
  than the placed hold.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import random
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from ..database import spawn_background
from . import crypto
from .attestation import AttestationService
from .clock import now_unix
from .config import AISettings
from .errors import (
    AuthenticationError,
    AuthorizationError,
    ConcurrencyLimitExceeded,
    ConflictError,
    LimitExceeded,
    NoEligibleWorker,
    NotFoundError,
    RateLimitedError,
    ReceiptError,
    UnavailableError,
    ValidationError,
)
from .keyring import KeyRing
from .ledger import (
    PLATFORM_REVENUE,
    SIGNUP_GRANTS,
    Split,
    compute_earnings,
    split_amounts,
)
from .models import (
    AckPayload,
    AttestationEvidencePayload,
    BalanceResponse,
    Confidentiality,
    GatewayMeasurement,
    HeartbeatPayload,
    JobStatus,
    ModelInfo,
    NodeRegistrationResponse,
    NodeType,
    PlacementRequest,
    PullRequestPayload,
    PullStartPayload,
    ReceiptPayload,
    SettlementResponse,
    SignedEnvelope,
    TicketResponse,
    UsageRecord,
    UsageResponse,
    VerificationReceiptResponse,
    WorkerRegistrationPayload,
    parse_signed_payload,
)
from .payments import PaymentEvent, PaymentProvider, get_payment_provider
from .pricing import MICRO_PER_MTOK, ModelPrice, PriceTable, ceil_div, micro_to_credits
from .pull_frames import PullFrameStream
from .receipts import (
    RECEIPT_DOMAIN,
    JobContext,
    Reconciliation,
    reconcile,
    verify_receipt,
)
from .scheduler import Requirements, WorkerCandidate, select_worker
from .signup_policy import (
    canonical_email,
    email_domain,
    email_hash,
    is_disposable_domain,
)
from .signup_policy import device_hash as device_bucket
from .store import (
    CanaryProbeRecord,
    CanaryRunRecord,
    ClaimTarget,
    JobRecord,
    NodeRecord,
    Store,
    VerificationPenaltyRecord,
    VerificationRecord,
)
from .tokenizer_count import TokenCounter
from .tokenizer_profiles import ProfileRegistry
from .verification import VerificationOutcome, VerificationSampler, resolve_executions

logger = logging.getLogger(__name__)

from .ratelimit import RateLimiter

NODE_REGISTER_DOMAIN = "tcdn-ai/node-register/v1"
HEARTBEAT_DOMAIN = "tcdn-ai/heartbeat/v1"
# Worker heartbeat interval is 30s; three missed beats means the node is gone.
HEARTBEAT_TIMEOUT_SECONDS = 120
ATTESTATION_EVIDENCE_DOMAIN = "tcdn-ai/attestation-evidence/v1"
PULL_DOMAIN = "tcdn-ai/pull/v1"
PULL_START_DOMAIN = "tcdn-ai/pull-start/v1"

JOB_TTL_SECONDS = 900

CONFIDENTIALITY_NOTICES = {
    Confidentiality.NONE.value: (
        "Standard tier (confidentiality: none). The host operator can in principle "
        "read prompts and outputs on their machine. Do not send confidential data."
    ),
    Confidentiality.ATTESTED_TEE.value: (
        "Confidential tier (confidentiality: attested-tee). Prompts are decrypted only "
        "inside an attested confidential VM/GPU environment; the coordinator never sees them."
    ),
}


@dataclass(frozen=True)
class AuthContext:
    account_id: str
    scopes: tuple[str, ...]
    key_prefix: str


@dataclass(frozen=True)
class StorePosture:
    """Where the coordinator's ephemeral state actually lives (audit V-12).

    Every field is ``redis`` (shared, safe across instances) or a per-process
    variant. ``shared`` is true only when all four are ``redis``; the status
    endpoint publishes this so "are the replay caches shared?" is answerable
    without a shell, and an operator can see a degradation instead of inferring
    it from duplicated quota.
    """

    nonce_store: str
    replay_cache: str
    rate_limiter: str
    verification_counter: str
    shared: bool
    in_process_allowed: bool
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "nonce_store": self.nonce_store,
            "replay_cache": self.replay_cache,
            "rate_limiter": self.rate_limiter,
            "verification_counter": self.verification_counter,
            "shared": self.shared,
            "in_process_allowed": self.in_process_allowed,
            "detail": self.detail,
        }


class Coordinator:
    def __init__(
        self,
        *,
        store: Store,
        keyring: KeyRing,
        settings: AISettings,
        attestation: AttestationService | None = None,
        payment_provider: PaymentProvider | None = None,
        redis_client: Any = None,
        pull_store: Any = None,
        clock=now_unix,
    ) -> None:
        self.store = store
        self.keyring = keyring
        self.settings = settings
        self.clock = clock
        # Pull transport (C3). None when the flag is off; placement then never
        # considers a pull node (`pull_not_parked`), and the routes are not
        # mounted. Injected so tests and the two-replica lane can share one
        # real Redis without constructing the HTTP app's pool twice.
        self.pull = pull_store
        if pull_store is not None:
            # A park cancelled after the server moved a job to the inflight
            # list must fail that job early (G1), not leave its hold to the
            # 900 s sweep.
            pull_store.on_lost_handoff = lambda job_id: self.fail_pull_job(
                job_id, "pull_park_cancelled"
            )
        self._pull_watch_tasks: set[asyncio.Task[Any]] = set()
        # Deferred settlements waiting out the R9 measurement window (C10/R9).
        # Held so the loop does not garbage-collect a pending task; a process
        # that exits with one pending leaves the job to the TTL sweep.
        self._background_settles: set[asyncio.Task[None]] = set()
        # How many parked slots the last customer placement left for
        # verification (C10/D2). Read by the overload path so a shed placement
        # says whether the floor or genuine saturation caused it.
        self._verification_floor_held = 0
        # Canonical token counting (Phase B2, shadow only). The registry starts
        # empty unless verified documents were injected; an empty registry means
        # "no model can be counted", which the gateway records as a shadow error
        # rather than guessing.
        self.tokenizer_profiles = ProfileRegistry()
        self._load_tokenizer_profiles()
        self.tokenizers = TokenCounter.from_settings(settings)
        # Fail closed before any state is built. ``_validate`` already refuses to
        # boot a production deployment with neither Redis nor the opt-in; this
        # covers callers that construct a Coordinator with production settings
        # directly (scripts, tests, a future entry point).
        if redis_client is None and not settings.in_process_stores_allowed:
            raise RuntimeError(
                "TCDN-AI requires Redis in production: in-process nonce, replay "
                "and rate-limit state is unsafe across coordinator instances. "
                "Set REDIS_URL, or TCDN_AI_ALLOW_IN_PROCESS_STORES=true to "
                "accept per-process state."
            )
        self.attestation = attestation or AttestationService(
            keyring=keyring, settings=settings, clock=clock
        )
        shared_nonces = False
        if redis_client is not None:
            shared_nonces = self.attestation.configure_redis(
                on_failure=self._note_redis_failure, redis_client=redis_client
            )
        # Imported here to avoid a module cycle: tickets only needs the keyring.
        from .ratelimit import MemoryRateLimiter, NoOpRateLimiter, RedisRateLimiter
        from .tickets import TicketService

        try:
            self.tickets = TicketService.from_redis(
                keyring,
                redis_client,
                ttl_seconds=settings.ticket_ttl_seconds,
                skew_seconds=settings.ticket_skew_seconds,
                clock=clock,
                on_failure=self._note_redis_failure,
            )
        except Exception:
            self.tickets = TicketService(
                keyring,
                ttl_seconds=settings.ticket_ttl_seconds,
                skew_seconds=settings.ticket_skew_seconds,
                clock=clock,
            )
        if redis_client is not None:
            self._rate_limiter: RateLimiter = RedisRateLimiter(
                redis_client,
                max_per_window=settings.rate_limit_per_minute,
                window_seconds=60,
            )
        elif settings.is_production:
            # The opt-in was given, so limits may be per process — but they must
            # still exist. NoOp would mean a production deployment with no rate
            # limiting at all, which is not what "accept in-process state" means.
            self._rate_limiter = MemoryRateLimiter(
                max_per_window=settings.rate_limit_per_minute, window_seconds=60
            )
        else:
            self._rate_limiter = NoOpRateLimiter()
        self.verification = VerificationSampler(
            settings.verification_sample_pct,
            secret=settings.verification_sampling_secret(),
        )
        # Kept for the shared daily-cap counter (and for anything else that needs
        # cross-instance state); None in dev/test without Redis.
        self._redis = redis_client
        # Frames are sealed binary, so the stream needs a client that does not
        # decode responses (the coordinator's normal client does). It gets its
        # OWN pool: borrowing the park pool meant a process with every park slot
        # taken could not read a frame, which surfaced as MaxConnectionsError
        # 500s mid-stream (C6b/A3).
        frames_redis = (
            getattr(pull_store, "frames", None)
            or getattr(pull_store, "redis", None)
            or redis_client
        )
        self.pull_frames = (
            PullFrameStream(frames_redis, settings)
            if frames_redis is not None
            else None
        )
        self.store_posture = self._record_store_posture(
            redis_client, shared_nonces=shared_nonces
        )
        # Daily dispatch cap so a sample rate cannot turn into an unbounded
        # second-inference bill. Shared through Redis when present, so two
        # coordinator instances cannot each spend the whole cap (checklist 5.4);
        # the process-local fallback is for deployments without Redis.
        self._verification_count = 0
        self._verification_day = -1
        # Redis failures observed by the synchronous security paths (ticket
        # claim, nonce consume, set-if-absent). Those paths run either inside
        # the event loop or on the sync-bridge helper thread, so the audit write
        # is scheduled when a loop is running locally and otherwise drained by
        # flush_redis_failures() (the background sweep calls it every tick).
        self.redis_failures: deque[dict[str, Any]] = deque(maxlen=200)
        self._redis_audit_tasks: set[asyncio.Task[Any]] = set()
        self.payment_provider = payment_provider or get_payment_provider(
            settings,
            secret_key=os.environ.get("TCDN_AI_PAYSTACK_SECRET_KEY", ""),
        )

    def _load_tokenizer_profiles(self) -> None:
        """Register injected profile documents, refusing each bad one on its own.

        One malformed entry must not take the deployment's other profiles with
        it, and it must never be accepted approximately: an ERROR naming the
        code and the model is the whole response, and counting for that model
        stays unavailable.
        """
        raw = self.settings.tokenizer_profiles_json.strip()
        if not raw:
            return
        try:
            documents = json.loads(raw)
        except json.JSONDecodeError:
            logger.error(
                "TCDN_AI_TOKENIZER_PROFILES_JSON is not valid JSON; no tokenizer "
                "profiles are registered"
            )
            return
        if isinstance(documents, dict):
            documents = [documents]
        if not isinstance(documents, list):
            logger.error(
                "TCDN_AI_TOKENIZER_PROFILES_JSON must be an object or an array; no "
                "tokenizer profiles are registered"
            )
            return
        for document in documents:
            if not isinstance(document, dict):
                logger.error("refused a tokenizer profile (tokenizer_profile_mismatch)")
                continue
            try:
                self.tokenizer_profiles.register_document(
                    document, manifest_hash=str(document.get("manifest_hash", ""))
                )
            except Exception as exc:
                logger.error(
                    "refused a tokenizer profile for %s (%s)",
                    document.get("model_id", "unknown"),
                    getattr(exc, "code", type(exc).__name__),
                )

    async def note_shadow_error(self, code: str, *, model: str) -> None:
        """Record a counting failure without letting it reach the request.

        Audit only, and never with prompt text: the code and the model are
        enough to tell an operator that the shadow count is not being produced.
        """
        try:
            await self.store.audit(
                "tokenizer.shadow_error",
                actor="coordinator",
                subject=model,
                detail={"code": code},
            )
        except Exception:  # pragma: no cover - the store itself is down
            logger.exception("tokenizer shadow error could not be recorded")

    async def note_shadow_skipped(self, code: str, *, model: str, bound: str) -> None:
        """Record a shadow count that was skipped, and which bound replaced it.

        K3b: a saturated or hung tokenizer no longer sheds the request in
        shadow mode, so "no shadow row" needs a visible reason. ``bound`` says
        whether the UTF-8 lower bound proved the prompt fits the context
        window, or whether the request continued on the existing
        max_prompt_chars/body limits because the count was unavailable.
        """
        try:
            await self.store.audit(
                "tokenizer.shadow_skipped",
                actor="coordinator",
                subject=model,
                detail={"code": code, "bound": bound},
            )
        except Exception:  # pragma: no cover - the store itself is down
            logger.exception("tokenizer shadow skip could not be recorded")

    async def shadow_tokenizer_report(self) -> dict[str, Any]:
        """Aggregates for the admin surface, with the go/no-go bar attached."""
        report = await self.store.shadow_tokenizer_report()
        report.update(
            {
                "shadow_enabled": self.settings.tokenizer_shadow_enabled,
                "unknown_tokenizer_policy": self.settings.gateway_unknown_tokenizer,
                "profiles_registered": len(self.tokenizer_profiles.profiles()),
                # The decided bar, stated where the numbers are read: prompts
                # exact, outputs within +1 token, none beyond 1 % of tokens.
                "go_bar": {
                    "min_requests": 2000,
                    "output_tolerance_tokens": 1,
                    "prompt_tolerance_tokens": 0,
                    "max_rate_beyond_one_percent": 0.0,
                },
            }
        )
        return report

    def _record_store_posture(
        self, redis_client: Any, *, shared_nonces: bool
    ) -> StorePosture:
        """Describe and log where ephemeral state lives (audit V-12).

        Construction-time fallbacks used to be silent: a missing Redis gave a
        no-op rate limiter, a per-process replay cache and a per-process nonce
        store, and the only way to find out was duplicated quota or a rejected
        nonce from another instance. Everything here is now either shared or
        logged and published.
        """
        from .ratelimit import MemoryRateLimiter, RedisRateLimiter
        from .redis_cache import RedisReplayCache
        from .tickets import MemoryReplayCache

        nonce = "redis" if shared_nonces else "in-process"
        replay_obj = getattr(self.tickets, "replay", None)
        if isinstance(replay_obj, RedisReplayCache):
            replay = "redis"
        else:
            replay = (
                "in-process" if isinstance(replay_obj, MemoryReplayCache) else "custom"
            )
        if isinstance(self._rate_limiter, RedisRateLimiter):
            limiter = "redis"
        elif isinstance(self._rate_limiter, MemoryRateLimiter):
            limiter = "in-process"
        else:
            limiter = "in-process (no-op)"
        counter = "redis" if redis_client is not None else "in-process"

        states = (nonce, replay, limiter, counter)
        shared = all(state == "redis" for state in states)
        detail = None
        if redis_client is None:
            detail = (
                "no Redis client: ticket replay, attestation nonces, rate limits "
                "and the daily verification counter are per process"
            )
            message = (
                "tcdn-ai has no Redis — nonce store, ticket replay cache, rate "
                "limiter and daily verification counter are per-process"
            )
            if self.settings.is_production:
                logger.error(
                    "%s; allowed by TCDN_AI_ALLOW_IN_PROCESS_STORES=true, so "
                    "limits and replay protection do not span instances",
                    message,
                )
            else:
                logger.warning("%s (fine for one development instance)", message)
        elif not shared:
            per_process = [
                name
                for name, state in zip(
                    (
                        "nonce_store",
                        "replay_cache",
                        "rate_limiter",
                        "verification_counter",
                    ),
                    states,
                    strict=True,
                )
                if state != "redis"
            ]
            detail = "not shared with Redis: " + ", ".join(per_process)
            logger.error(
                "tcdn-ai is only partly Redis-backed — %s; those controls are "
                "per instance",
                detail,
            )
        return StorePosture(
            nonce_store=nonce,
            replay_cache=replay,
            rate_limiter=limiter,
            verification_counter=counter,
            shared=shared,
            in_process_allowed=self.settings.in_process_stores_allowed,
            detail=detail,
        )

    # ── authentication ─────────────────────────────────────────────────────

    async def authenticate(self, raw_key: str) -> AuthContext:
        if not raw_key or not raw_key.startswith(crypto.API_KEY_PREFIX):
            raise AuthenticationError("missing or malformed API key")
        digest = crypto.hash_api_key(raw_key, self.settings.pepper_bytes())
        record = await self.store.get_api_key(digest)
        if record is None or record.status != "active":
            # Same error for unknown and revoked: do not confirm key existence.
            raise AuthenticationError("invalid API key")
        await self.store.touch_api_key(digest, int(self.clock()))
        return AuthContext(
            account_id=record.account_id,
            scopes=record.scopes,
            key_prefix=record.prefix,
        )

    @staticmethod
    def require_scope(auth: AuthContext, scope: str) -> None:
        if scope not in auth.scopes:
            raise AuthorizationError(f"API key is missing the '{scope}' scope")

    async def provision_api_key(
        self, account_id: str, *, scopes: tuple[str, ...] = ("inference",)
    ) -> str:
        raw, prefix, digest = crypto.new_api_key(self.settings.pepper_bytes())
        from .store import ApiKeyRecord

        await self.store.create_api_key(
            ApiKeyRecord(
                account_id=account_id,
                key_hash=digest,
                prefix=prefix,
                scopes=scopes,
                pepper_id=self.settings.api_key_pepper_id,
                created_at=int(self.clock()),
            )
        )
        return raw

    # ── catalogue ──────────────────────────────────────────────────────────

    def _confidential_rates(self, input_rate: int, output_rate: int) -> tuple[int, int]:
        factor = 100 + self.settings.confidential_uplift_pct
        return input_rate * factor // 100, output_rate * factor // 100

    async def list_models(self) -> list[ModelInfo]:
        records = await self.store.list_models()
        out: list[ModelInfo] = []
        for record in records:
            confidential_in, confidential_out = self._confidential_rates(
                record.input_micro_per_mtok, record.output_micro_per_mtok
            )
            out.append(
                ModelInfo(
                    model_id=record.model_id,
                    name=record.name,
                    format=record.format,
                    manifest_hash=record.manifest_hash,
                    size_bytes=record.size_bytes,
                    required_vram_gb=record.required_vram_gb,
                    license_note=record.license_note,
                    allowlisted=record.allowlisted,
                    input_micro_per_mtok=record.input_micro_per_mtok,
                    output_micro_per_mtok=record.output_micro_per_mtok,
                    confidential_input_micro_per_mtok=confidential_in,
                    confidential_output_micro_per_mtok=confidential_out,
                    launch_pricing_until=self.settings.launch_pricing_until,
                )
            )
        return out

    def _price_table(self, record: Any) -> PriceTable:
        history = getattr(record, "history", None) or []
        rows = [
            ModelPrice(
                model_id=record.model_id,
                input_micro_per_mtok=input_rate,
                output_micro_per_mtok=output_rate,
                effective_from=effective_from,
            )
            for effective_from, input_rate, output_rate in history
        ]
        if not rows:
            rows = [
                ModelPrice(
                    model_id=record.model_id,
                    input_micro_per_mtok=record.input_micro_per_mtok,
                    output_micro_per_mtok=record.output_micro_per_mtok,
                    effective_from=record.effective_from,
                )
            ]
        return PriceTable(rows)

    # ── placement ──────────────────────────────────────────────────────────

    #: Idempotency keys are namespaced per operation so a key can never replay a
    #: different kind of creation request (a key used for a placement must not
    #: shadow an API-key creation with the same value).
    _IDEMPOTENCY_SCOPE = "placement"

    async def place(
        self,
        auth: AuthContext,
        request: PlacementRequest,
        *,
        idempotency_key: str | None = None,
        via_gateway: bool = False,
        sampling_deterministic: bool = False,
    ) -> TicketResponse:
        """Place a job, replaying the original ticket for a repeated key.

        A client that retries after a dropped response must not be charged a
        second hold, and a retry must not be able to place a *different* job
        under the same key. Both are enforced here rather than in the route, so
        every caller (SDK, gateway, HTTP) gets the same guarantee.
        """
        if idempotency_key is None:
            return await self._place(
                auth,
                request,
                via_gateway=via_gateway,
                sampling_deterministic=sampling_deterministic,
            )
        if not 1 <= len(idempotency_key) <= 128:
            raise ValidationError(
                "Idempotency-Key must be 1-128 characters",
                code="invalid_idempotency_key",
            )
        request_hash = hashlib.sha256(
            crypto.canonical_json(request.model_dump(mode="json"))
        ).hexdigest()
        existing = await self.store.reserve_idempotency(
            auth.account_id, self._IDEMPOTENCY_SCOPE, idempotency_key, request_hash
        )
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise ConflictError(
                    "Idempotency-Key was already used with a different request body",
                    code="idempotency_key_reused",
                )
            if existing["response"] is None:
                # The original request is still running. Returning a half-built
                # job would be worse than asking the client to retry once.
                raise ConflictError(
                    "a request with this Idempotency-Key is still in progress",
                    code="idempotency_in_progress",
                )
            return TicketResponse.model_validate(existing["response"])
        try:
            response = await self._place(
                auth,
                request,
                via_gateway=via_gateway,
                sampling_deterministic=sampling_deterministic,
            )
        except BaseException:
            # A failed attempt must not burn the key: the client's retry is a new
            # attempt at the same request, not a replay of a response.
            await self.store.clear_idempotency(
                auth.account_id, self._IDEMPOTENCY_SCOPE, idempotency_key
            )
            raise
        await self.store.complete_idempotency(
            auth.account_id,
            self._IDEMPOTENCY_SCOPE,
            idempotency_key,
            response.model_dump(mode="json"),
        )
        return response

    async def _place(
        self,
        auth: AuthContext,
        request: PlacementRequest,
        *,
        via_gateway: bool = False,
        sampling_deterministic: bool = False,
    ) -> TicketResponse:
        self.require_scope(auth, "inference")
        # Concurrency cap (row 2.6): a key may hold at most
        # ``max_concurrent_jobs_per_key`` un-settled jobs. Counted from the store
        # so it is the account's number on every instance, and placed before any
        # pricing or hold work so a capped client cannot spend anything to be
        # told to stop. Abandoned jobs stop counting when the TTL sweep expires
        # them, which is what keeps a crashed client from wedging its own key.
        active = await self.store.count_active_jobs(auth.account_id)
        if active >= self.settings.max_concurrent_jobs_per_key:
            raise ConcurrencyLimitExceeded(
                "too many jobs in flight for this key",
                details={
                    "limit": self.settings.max_concurrent_jobs_per_key,
                    "in_flight": active,
                    "ttl_seconds": JOB_TTL_SECONDS,
                },
            )
        rate_result = await self._rate_limiter.allow(
            f"placement:{auth.account_id}:{request.model}", cost=1
        )
        if not rate_result.allowed:
            raise RateLimitedError(
                "rate limit exceeded for this model",
                code="rate_limited",
                details={"retry_after_seconds": rate_result.retry_after_seconds},
            )
        if request.max_tokens > self.settings.max_tokens_per_request:
            raise ValidationError(
                "max_tokens exceeds the configured limit",
                code="token_limit_exceeded",
                details={"limit": self.settings.max_tokens_per_request},
            )

        model = await self.store.get_model(request.model)
        if model is None:
            raise NotFoundError("unknown model", details={"model": request.model})
        if not model.allowlisted:
            raise AuthorizationError("model is not allowlisted for inference")

        now = int(self.clock())
        lock_until = await self.store.account_price_lock(auth.account_id)
        quote = self._price_table(model).quote(
            request.model,
            input_tokens=request.prompt_tokens_estimate,
            output_tokens=request.max_tokens,
            confidential=request.confidential,
            at=now,
            uplift_pct=self.settings.confidential_uplift_pct,
            price_lock_until=lock_until,
        )
        if (
            request.max_price_micro is not None
            and quote.total_micro > request.max_price_micro
        ):
            raise ValidationError(
                "quoted price exceeds max_price_micro",
                code="price_cap_exceeded",
                details={"quoted_micro": quote.total_micro},
            )

        # Liveness gate: a node that stopped heartbeating is gone. Without this
        # the scheduler kept handing tickets to dead workers (every job failed
        # at the first streamed byte until the node was manually removed).
        nodes = [
            node
            for node in await self.store.list_nodes()
            if node.last_heartbeat is not None
            and now - int(node.last_heartbeat) <= HEARTBEAT_TIMEOUT_SECONDS
        ]

        async def _candidates() -> list[WorkerCandidate]:
            """Score every live node, with the pull readiness of the moment."""
            current = [self._candidate(node, now=now) for node in nodes]
            if self.pull is None:
                return current
            enriched: list[WorkerCandidate] = []
            for candidate in current:
                if candidate.transport == "pull":
                    # Backoff suppresses pull_ready on every replica, not just
                    # the one that saw the failure (G4).
                    ready = await self.pull.is_ready(candidate.node_id)
                    p95, _measured = self.pull.metrics.dispatch_p95(candidate.node_id)
                    candidate = replace(candidate, parked=ready, dispatch_ms_p95=p95)
                enriched.append(candidate)
            return enriched

        candidates = await self._hold_verification_floor(await _candidates())
        requirements = Requirements(
            model=request.model,
            vram_gb=request.vram_gb or model.required_vram_gb,
            region=request.region,
            latency_target_ms=request.latency_target_ms,
            max_price_micro=request.max_price_micro,
            confidential=request.confidential,
            allow_simulated_attestation=(
                self.settings.allow_simulated_attestation
                and not self.settings.is_production
            ),
            via_gateway=via_gateway,
        )
        # Overload behaviour (C6b/A5). With no parked worker the honest answer
        # is a fast 503 with Retry-After; a deployment can instead raise
        # ``pull_dispatch_wait_seconds`` to wait for one, bounded by that
        # deadline and re-reading pull readiness on every poll. Either way the
        # failure is the same stable code, so a client behaves identically.
        wait_seconds = float(self.settings.pull_dispatch_wait_seconds)
        dispatch_deadline = time.monotonic() + wait_seconds
        while True:
            try:
                selection = select_worker(candidates, requirements, now=now)
                break
            except NoEligibleWorker:
                if self._verification_floor_held:
                    # Name the reason: this shed is deliberate capacity
                    # reservation (D2), not a worker shortage.
                    await self.store.audit(
                        "pull.verification_floor_held",
                        actor="coordinator",
                        detail={"slots": self._verification_floor_held},
                    )
                if self.pull is None or wait_seconds <= 0:
                    raise
                if time.monotonic() >= dispatch_deadline:
                    raise
                self.pull.metrics.record_dispatch_wait()
                await asyncio.sleep(0.05)
                candidates = await _candidates()
        worker = selection.worker
        node = next(n for n in nodes if n.node_id == worker.node_id)
        job_id = uuid.uuid4().hex
        # C7/B3: one parked worker serves one job. The slot is reserved here,
        # before a hold exists, so a second placement for the same worker is
        # shed with the fast overload 503 instead of being queued behind the
        # first job and missing its start window. A worker kill is then the
        # only handoff failure left, and it is not the coordinator's race.
        reserved_pull = False
        if self.pull is not None and node.transport == "pull":
            tried = {node.node_id}
            while True:
                park = await self.pull.current_park(node.node_id, raise_on_error=True)
                reserved_pull = bool(park) and await self.pull.reserve_park(
                    node.node_id,
                    str(park["park_id"]),
                    job_id,
                    JOB_TTL_SECONDS,
                )
                if reserved_pull:
                    break
                await self.store.audit(
                    "pull.reservation_miss",
                    actor="coordinator",
                    subject=job_id,
                    detail={"node_id": node.node_id},
                )
                selection = select_worker(
                    [c for c in candidates if c.node_id not in tried],
                    requirements,
                    now=now,
                )
                tried.add(selection.worker.node_id)
                worker = selection.worker
                node = next(n for n in nodes if n.node_id == worker.node_id)

        # The hold reserves the WORST CASE, so it must cover the tokens a real
        # engine reports (chat-template overhead included) — the client estimate
        # cannot know that offset. The quoted price stays exact: the headroom
        # only widens the reservation, and unused reservation is released at
        # settlement.
        hold_extra_tokens = self.settings.hold_input_margin_tokens + (
            request.prompt_tokens_estimate * self.settings.hold_input_margin_pct // 100
        )
        hold_micro = quote.total_micro + ceil_div(
            hold_extra_tokens * quote.input_rate, MICRO_PER_MTOK
        )

        # Z1b: reserve_park took one worker's only slot. Every way this
        # placement can fail before the job row exists must give that slot
        # back at once; a leaked reservation blocks the node for
        # JOB_TTL_SECONDS with no job that could ever claim it. At 50 clients a
        # few DB pool sheds were enough to strand all 20 nodes and collapse the
        # run into no_eligible_worker.
        try:
            ticket_document, ticket = self.tickets.issue(
                job_id=job_id,
                account_id=auth.account_id,
                node_id=node.node_id,
                model=request.model,
                worker_public_key=node.session_public_key,
                confidentiality=Confidentiality(node.confidentiality),
                max_tokens=request.max_tokens,
                max_price_micro=quote.total_micro,
                now=now,
            )

            await self.store.place_hold(job_id, auth.account_id, hold_micro)
            job = JobRecord(
                job_id=job_id,
                account_id=auth.account_id,
                node_id=node.node_id,
                model=request.model,
                manifest_hash=model.manifest_hash,
                status="placed",
                tier=ticket.tier,
                confidentiality=node.confidentiality,
                max_tokens=request.max_tokens,
                max_price_micro=quote.total_micro,
                prompt_tokens_estimate=request.prompt_tokens_estimate,
                hold_micro=hold_micro,
                ticket_hash=hashlib.sha256(
                    crypto.canonical_json(ticket_document)
                ).hexdigest(),
                price_effective_from=quote.price_effective_from,
                split=self._split(),
                input_micro_per_mtok=quote.input_rate,
                output_micro_per_mtok=quote.output_rate,
                created_at=now,
                via_gateway=via_gateway,
            )
            await self.store.create_job(job)
        except Exception:
            release = getattr(self.store, "release_hold", None)
            if release is not None:
                try:
                    await release(job_id)
                except Exception:
                    logger.warning("could not release hold for %s", job_id)
            if reserved_pull and self.pull is not None:
                try:
                    await self.pull.release_park_reservation(job_id)
                except Exception:
                    logger.warning("could not release park reservation for %s", job_id)
            raise

        # The job row now exists and owns the reservation until it is claimed
        # or swept. A DB shed in the audit or in verification sampling must
        # not turn this already-placed job into a failed request: the client
        # would retry and the original would sit until the 900 s sweep.
        try:
            await self.store.audit(
                "job.placed",
                actor=auth.account_id,
                subject=job_id,
                detail={
                    "node_id": node.node_id,
                    "model": request.model,
                    "tier": ticket.tier,
                    "hold_micro": hold_micro,
                    "quoted_micro": quote.total_micro,
                },
            )
        except Exception as exc:
            logger.warning("could not audit job.placed for %s: %s", job_id, exc)
        logger.info(
            "placed job %s model=%s node=%s tier=%s hold_micro=%s",
            job_id,
            request.model,
            node.node_id,
            ticket.tier,
            hold_micro,
        )
        try:
            await self._schedule_verification(
                job_id=job_id,
                account_id=auth.account_id,
                primary_node=node,
                candidates=candidates,
                requirements=requirements,
                request=request,
                quote=quote,
                now=now,
                deterministic=sampling_deterministic,
            )
        except Exception as exc:
            logger.warning("verification scheduling failed for %s: %s", job_id, exc)
        return TicketResponse(
            job_id=job_id,
            model=request.model,
            confidentiality=Confidentiality(node.confidentiality),
            confidentiality_notice=CONFIDENTIALITY_NOTICES[node.confidentiality],
            worker_endpoint=node.endpoint,
            worker_public_key=node.session_public_key,
            key_attestation_ref=node.attestation_ref,
            expires_at=ticket.expires_at,
            tier=ticket.tier,
            ticket=ticket_document,
            coordinator_key_id=self.keyring.active.key_id,
        )

    # ── redundant execution (checklist 6.1) ────────────────────────────────

    async def _schedule_verification(
        self,
        *,
        job_id: str,
        account_id: str,
        primary_node: NodeRecord,
        candidates: list[WorkerCandidate],
        requirements: Requirements,
        request: PlacementRequest,
        quote: Any,
        now: int,
        deterministic: bool,
    ) -> None:
        """Decide the sample and issue a second ticket to a *different* operator.

        Three rules, in this order:

        * only a deterministic request is sampled (``temperature == 0``; the
          gateway refuses ``seed`` outright, so that is the only marker a
          caller can set) — a sampled job that cannot be reproduced would turn
          every honest node into a mismatch candidate;
        * the verifier must differ by node id **and** owner id, so one operator
          running two nodes cannot verify itself; a node with no owner is
          excluded by id only and the record says so;
        * the run is an ordinary signed ticket with no hold, and its job id has
          exactly the shape of a customer job id so a node cannot tell from the
          envelope that it is executing a verification.
        """
        decision = self.verification.decide(job_id)
        if not decision.sampled:
            return
        if not deterministic:
            await self.store.save_verification(
                VerificationRecord(
                    job_id=job_id,
                    account_id=account_id,
                    primary_node_id=primary_node.node_id,
                    verification_job_id=uuid.uuid4().hex,
                    verification_node_id="",
                    status="skipped_nondeterministic",
                    outcome="not_sampled",
                    reason="nondeterministic_request",
                    created_at=now,
                )
            )
            await self.store.audit(
                "job.verification_skipped",
                actor=account_id,
                subject=job_id,
                detail={"reason": "nondeterministic_request"},
            )
            return
        if not await self._claim_verification_slot(now):
            await self.store.save_verification(
                VerificationRecord(
                    job_id=job_id,
                    account_id=account_id,
                    primary_node_id=primary_node.node_id,
                    verification_job_id=uuid.uuid4().hex,
                    verification_node_id="",
                    status="daily_cap_reached",
                    outcome="not_sampled",
                    reason="daily_cap_reached",
                    created_at=now,
                )
            )
            return

        # C9/L1: a pull verifier's single park slot is taken for this sample at
        # the moment it is chosen, and held until the gateway hands it over. A
        # candidate whose park ended, or whose slot is already a customer job's,
        # is skipped; if no candidate is left the sample is lost with a reason
        # rather than scheduled against a node that can never receive it.
        tried: set[str] = set()
        blocked_reason = ""
        verification_job_id = uuid.uuid4().hex
        parked_before = sum(1 for candidate in candidates if candidate.parked)
        # C11/B2: tell "this fleet has no second owner" apart from "the second
        # owner had no free slot". A single-operator fleet cannot verify by
        # design, and reporting that as a slot problem sent C10's D2
        # investigation after the reserved floor instead of the owner rule.
        primary_owner = primary_node.owner_id
        has_distinct_owner = any(
            candidate.node_id != primary_node.node_id
            and (not primary_owner or candidate.owner_id != primary_owner)
            for candidate in candidates
        )
        candidates = await self._verification_candidates(candidates)
        busy_slots = parked_before - sum(
            1 for candidate in candidates if candidate.parked
        )
        while True:
            try:
                selection = select_worker(
                    candidates,
                    replace(requirements, verification=True),
                    now=now,
                    exclude=frozenset({primary_node.node_id}) | tried,
                    exclude_owners=(
                        frozenset({primary_node.owner_id})
                        if primary_node.owner_id
                        else frozenset()
                    ),
                )
            except NoEligibleWorker:
                if not has_distinct_owner:
                    status = "lost_sample"
                    reason = "no_distinct_owner"
                elif tried or busy_slots:
                    status = "lost_sample"
                    reason = blocked_reason or "verification_slot_busy"
                else:
                    status = "no_alternate_node"
                    reason = "no_alternate_node"
                await self.store.save_verification(
                    VerificationRecord(
                        job_id=job_id,
                        account_id=account_id,
                        primary_node_id=primary_node.node_id,
                        verification_job_id=verification_job_id,
                        verification_node_id="",
                        status=status,
                        outcome="not_sampled",
                        reason=reason,
                        created_at=now,
                    )
                )
                await self.store.audit(
                    "job.verification_skipped",
                    actor=account_id,
                    subject=job_id,
                    detail={"reason": reason, "model": request.model},
                )
                return

            second = await self.store.get_node(selection.worker.node_id)
            if second is None:  # pragma: no cover - the candidate came from the store
                return
            blocked_reason = await self._hold_verification_slot(
                second, verification_job_id
            )
            if not blocked_reason:
                break
            tried.add(second.node_id)
        ticket_document, _ticket = self.tickets.issue(
            job_id=verification_job_id,
            account_id=account_id,
            node_id=second.node_id,
            model=request.model,
            worker_public_key=second.session_public_key,
            confidentiality=Confidentiality(second.confidentiality),
            max_tokens=request.max_tokens,
            max_price_micro=quote.total_micro,
            now=now,
            ttl_seconds=int(self.settings.ticket_ttl_seconds),
        )
        await self.store.save_verification(
            VerificationRecord(
                job_id=job_id,
                account_id=account_id,
                primary_node_id=primary_node.node_id,
                verification_job_id=verification_job_id,
                verification_node_id=second.node_id,
                status="scheduled",
                created_at=now,
                ticket=ticket_document,
                owner_unknown=selection.owner_unknown,
            )
        )
        await self.store.audit(
            "job.verification_scheduled",
            actor=account_id,
            subject=job_id,
            detail={
                "bucket": decision.bucket,
                "primary_node_id": primary_node.node_id,
                "verification_node_id": second.node_id,
                "verification_job_id": verification_job_id,
                "owner_unknown": selection.owner_unknown,
            },
        )

    def _reserved_pull_slots(self, free: int) -> int:
        """Parked pull slots customer placement must leave alone (C10/D2).

        ``max(1, ceil(free * fraction))``, capped at ``free - 1``: reserving the
        only free slot would starve customers, which is the failure the same
        item forbids in the other direction. 0 when there is nothing to divide.
        """
        fraction = float(self.settings.verification_reserved_slots_fraction)
        if free <= 1 or fraction <= 0:
            return 0
        return min(free - 1, max(1, math.ceil(free * fraction)))

    async def _free_parked_pull(
        self, candidates: list[WorkerCandidate]
    ) -> list[WorkerCandidate]:
        """Pull candidates parked with no reservation holding their slot."""
        if self.pull is None:
            return []
        free: list[WorkerCandidate] = []
        for candidate in candidates:
            if candidate.transport != "pull" or not candidate.parked:
                continue
            if await self.pull.park_reservation(candidate.node_id) is None:
                free.append(candidate)
        return free

    async def _hold_verification_floor(
        self, candidates: list[WorkerCandidate]
    ) -> list[WorkerCandidate]:
        """Drop the parked slots reserved for verification and canaries (D2).

        The reserved nodes are the last ``reserve`` free pull candidates by
        node id, so the floor is stable across placements and every coordinator
        derives the same answer. Push workers are untouched: they do not
        consume a park slot.
        """
        free = await self._free_parked_pull(candidates)
        reserve = self._reserved_pull_slots(len(free))
        self._verification_floor_held = reserve
        if reserve <= 0:
            return candidates
        held = {
            candidate.node_id
            for candidate in sorted(free, key=lambda candidate: candidate.node_id)[
                -reserve:
            ]
        }
        return [c for c in candidates if c.node_id not in held]

    async def _verification_candidates(
        self, candidates: list[WorkerCandidate]
    ) -> list[WorkerCandidate]:
        """Candidates whose pull slot is actually free right now (C9/L1).

        ``parked`` only says the worker is parked; its one slot can already
        belong to a customer placement or another sample. Picking such a node
        scheduled a sample that could never be handed over, which is what turned
        the lane's coverage into ``lost_sample`` rows in the first soak.
        """
        if self.pull is None:
            return candidates
        out: list[WorkerCandidate] = []
        for candidate in candidates:
            if candidate.transport != "pull":
                out.append(candidate)
                continue
            busy = await self.pull.park_reservation(candidate.node_id)
            out.append(replace(candidate, parked=candidate.parked and busy is None))
        return out

    async def _verification_pool(self, now: int) -> list[WorkerCandidate]:
        """Every live node, with pull readiness and only free slots (C9/L1)."""
        candidates = [
            self._candidate(node, now=now)
            for node in await self.store.list_nodes()
            if node.last_heartbeat is not None
            and now - int(node.last_heartbeat) <= HEARTBEAT_TIMEOUT_SECONDS
        ]
        if self.pull is None:
            return candidates
        enriched: list[WorkerCandidate] = []
        for candidate in candidates:
            if candidate.transport == "pull":
                ready = await self.pull.is_ready(candidate.node_id)
                busy = await self.pull.park_reservation(candidate.node_id)
                p95, _measured = self.pull.metrics.dispatch_p95(candidate.node_id)
                candidate = replace(
                    candidate,
                    parked=ready and busy is None,
                    dispatch_ms_p95=p95,
                )
            enriched.append(candidate)
        return enriched

    async def _retarget_second_run(
        self, record: VerificationRecord, *, job: Any, model: Any
    ) -> NodeRecord | None:
        """Replace a verifier that is not parked any more, at dispatch (C9/L1).

        Waiting for one worker is not enough under saturation: it re-parks and
        a customer placement takes the slot again. A different parked, free
        operator is picked instead, and the same verification run gets a fresh
        ticket for it -- the run id can be re-issued because no receipt exists
        yet, and the worker still cannot tell it is a sample.
        """
        now = int(self.clock())
        primary = await self.store.get_node(record.primary_node_id)
        try:
            selection = select_worker(
                await self._verification_pool(now),
                Requirements(
                    model=job.model,
                    vram_gb=model.required_vram_gb if model is not None else None,
                    via_gateway=True,
                    verification=True,
                ),
                now=now,
                exclude=frozenset(
                    {record.primary_node_id, record.verification_node_id}
                ),
                exclude_owners=frozenset(
                    {primary.owner_id}
                    if primary is not None and primary.owner_id
                    else ()
                ),
            )
        except NoEligibleWorker:
            return None
        node = await self.store.get_node(selection.worker.node_id)
        if node is None:  # pragma: no cover - the candidate came from the store
            return None
        held = await self._hold_verification_slot(node, record.verification_job_id)
        if held:
            return None
        ticket_document, _ticket = self.tickets.issue(
            job_id=record.verification_job_id,
            account_id=record.account_id,
            node_id=node.node_id,
            model=job.model,
            worker_public_key=node.session_public_key,
            confidentiality=Confidentiality(node.confidentiality),
            max_tokens=job.max_tokens,
            max_price_micro=job.max_price_micro or 0,
            now=now,
            ttl_seconds=int(self.settings.ticket_ttl_seconds),
        )
        await self.store.update_verification(
            record.job_id, verification_node_id=node.node_id, ticket=ticket_document
        )
        await self.store.audit(
            "job.verification_retargeted",
            subject=record.job_id,
            detail={
                "from_node_id": record.verification_node_id,
                "to_node_id": node.node_id,
                "owner_unknown": selection.owner_unknown,
            },
        )
        return node

    async def _hold_verification_slot(self, node: NodeRecord, run_id: str) -> str:
        """Hold a pull verifier's single park slot for ``run_id`` (C9/L1).

        Returns ``""`` when the slot is ours (or when the node is not a pull
        node and has no slot to hold), otherwise the reason it could not be
        taken. Holding the slot is what makes the lane real: a customer
        placement can no longer take the worker between the sample being chosen
        and the gateway handing it over, which is exactly how the C8 soak lost
        309 of 489 samples as ``verification_transport_failed``.
        """
        if self.pull is None or node.transport != "pull":
            return ""
        try:
            park = await self.pull.current_park(node.node_id)
        except UnavailableError:
            return "verification_store_unavailable"
        if park is None:
            return "verification_no_park"
        try:
            held = await self.pull.reserve_park(
                node.node_id,
                str(park["park_id"]),
                run_id,
                int(self.settings.verification_reservation_ttl_seconds),
            )
        except UnavailableError:
            return "verification_store_unavailable"
        return "" if held else "verification_slot_busy"

    async def _ensure_verification_slot(self, node: NodeRecord, run_id: str) -> str:
        """Re-hold the slot at dispatch time, after a possible re-park (C9/L1)."""
        if self.pull is None or node.transport != "pull":
            return ""
        held = await self.pull.park_reservation(node.node_id)
        park = await self.pull.current_park(node.node_id)
        if (
            held is not None
            and held[0] == run_id
            and park is not None
            and held[1] == str(park["park_id"])
        ):
            return ""
        if held is not None and held[0] == run_id:
            # The worker re-parked after the sample was scheduled: the old hold
            # names a queue nobody reads any more, so take the current park.
            await self.pull.release_park_reservation(run_id)
        return await self._hold_verification_slot(node, run_id)

    async def _dispatch_slot(self, node: NodeRecord, run_id: str) -> str:
        """Hold the run's slot, waiting briefly for the worker to re-park (L1).

        A pull verifier chosen while parked can take a customer job or let its
        park expire before the sample is handed over -- measured as 68 of 293
        samples in a 300 s soak. The worker re-parks within seconds and the
        ticket is still valid for that node, so the lane waits for it rather
        than losing the sample; the wait is bounded so a worker that is gone
        for good cannot hold the sample open.
        """
        if self.pull is None or node.transport != "pull":
            return ""
        deadline = time.monotonic() + float(
            self.settings.verification_slot_wait_seconds
        )
        while True:
            reason = await self._ensure_verification_slot(node, run_id)
            if not reason:
                return ""
            if time.monotonic() >= deadline:
                return reason
            await asyncio.sleep(0.05)

    async def _release_verification_slots(
        self, record: VerificationRecord | None
    ) -> None:
        """Give back every park slot a verification record was holding (L1)."""
        if record is None or self.pull is None:
            return
        run_ids = [record.verification_job_id, record.tertiary_job_id or ""]
        run_ids.extend(str(run.get("job_id") or "") for run in record.extra_runs)
        for run_id in run_ids:
            if run_id:
                await self.pull.release_park_reservation(run_id)

    async def _lose_verification_sample(self, job_id: str, reason: str) -> None:
        """Record a sample that could not hold the verification lane (C9/L1).

        Terminal, but not a transport failure: the run was never offered to
        anyone, so the coverage report counts a lost sample with a reason and
        no node is penalised.
        """
        record = await self.store.get_verification(job_id)
        await self.store.update_verification(
            job_id,
            status="lost_sample",
            reason=reason[:48],
            completed_at=int(self.clock()),
        )
        await self.store.audit(
            "job.verification_lost",
            subject=job_id,
            detail={"reason": reason[:300]},
        )
        await self._release_verification_slots(record)

    async def _claim_verification_slot(self, now: int) -> bool:
        """Take one slot from the shared per-UTC-day dispatch budget.

        Redis-backed when available (INCR + a TTL past midnight), so N coordinator
        instances share one cap instead of N caps. Without Redis the in-process
        counter is used, which is the documented single-instance limitation.
        """
        cap = self.settings.verification_daily_cap
        if cap <= 0:
            return False
        if self._redis is not None:
            key = f"tcdn:ai:verification:dispatches:{int(now) // 86_400}"
            try:
                claimed = await self._redis.incr(key)
                if claimed == 1:
                    await self._redis.expire(key, 2 * 86_400)
                return int(claimed) <= cap
            except Exception:
                logger.warning(
                    "verification dispatch counter unavailable in Redis; "
                    "falling back to the process-local counter"
                )
        today = int(now) // 86_400
        if today != self._verification_day:
            self._verification_day = today
            self._verification_count = 0
        self._verification_count += 1
        return self._verification_count <= cap

    async def verification_assignment(self, job_id: str) -> dict[str, Any] | None:
        """Hand the caller a ready-to-send verification run, once.

        The gateway is the only caller with the plaintext, so it owns the
        dispatch; the coordinator only supplies the signed ticket and the node
        to send it to. Asking twice returns None — a job cannot be dispatched
        to two verifiers.
        """
        record = await self.store.get_verification(job_id)
        if record is None or record.status != "scheduled":
            return None
        # The stored ticket is durable evidence that the sample was scheduled;
        # the one handed over is minted below, at handoff time (C10/X4).
        ticket = record.ticket or {}
        node = await self.store.get_node(record.verification_node_id)
        if node is None or (not node.endpoint and node.transport != "pull"):
            await self.store.update_verification(job_id, status="no_alternate_endpoint")
            return None
        # C9/L1: the handoff only happens while the verifier's slot is held for
        # this run. A re-parked worker is re-held here; a slot a customer job
        # owns (or a park that ended) loses the sample instead of handing it to
        # a queue nobody reads.
        lost = await self._dispatch_slot(node, record.verification_job_id)
        if lost and node.transport == "pull":
            job = await self.store.get_job(job_id)
            model = await self.store.get_model(job.model) if job is not None else None
            if job is not None:
                replacement = await self._retarget_second_run(
                    record, job=job, model=model
                )
                if replacement is not None:
                    node = replacement
                    refreshed = await self.store.get_verification(job_id)
                    if refreshed is not None and refreshed.ticket:
                        record = refreshed
                        ticket = refreshed.ticket
                        lost = ""
        if lost:
            await self._lose_verification_sample(job_id, lost)
            return None
        ticket = await self._fresh_verification_ticket(record, node)
        await self.store.update_verification(job_id, status="dispatched")
        await self.store.audit(
            "job.verification_dispatched",
            subject=job_id,
            detail={
                "verification_job_id": record.verification_job_id,
                "verification_node_id": record.verification_node_id,
                "transport": node.transport,
            },
        )
        return self._assignment(
            record,
            node=node,
            verification_job_id=record.verification_job_id,
            ticket=ticket,
        )

    async def _fresh_verification_ticket(
        self, record: VerificationRecord, node: NodeRecord
    ) -> dict[str, Any]:
        """Mint the sample's ticket at handoff time, with a customer lifetime.

        The ticket is a wire object: the worker reads ``expires_at -
        issued_at`` before it runs anything, so a sample carrying a longer
        lifetime than every customer job is a check announced in the envelope
        (C10/X4). The run waits behind the primary completion, so the ticket is
        issued now -- at the handoff -- rather than kept alive from scheduling
        time with a longer life.
        """
        job = await self.store.get_job(record.job_id)
        if job is None:  # pragma: no cover - the record outlived its job
            return record.ticket or {}
        document, _ticket = self.tickets.issue(
            job_id=record.verification_job_id,
            account_id=job.account_id,
            node_id=node.node_id,
            model=job.model,
            worker_public_key=node.session_public_key,
            confidentiality=Confidentiality(node.confidentiality),
            max_tokens=job.max_tokens,
            max_price_micro=job.max_price_micro or 0,
            now=int(self.clock()),
        )
        await self.store.update_verification(record.job_id, ticket=document)
        return document

    @staticmethod
    def _assignment(
        record: VerificationRecord,
        *,
        node: NodeRecord,
        verification_job_id: str,
        ticket: dict[str, Any],
    ) -> dict[str, Any]:
        """The one shape a verification dispatch sees, push or pull.

        A pull node has no endpoint by design; the gateway hands the same
        sealed envelope to the pull store instead of dialling it.
        """
        return {
            "job_id": record.job_id,
            "verification_job_id": verification_job_id,
            "node_id": node.node_id,
            "endpoint": node.endpoint,
            "transport": node.transport,
            "worker_public_key": node.session_public_key,
            "ticket": ticket,
        }

    async def submit_verification_receipt(self, envelope: SignedEnvelope) -> dict:
        """Reconcile a verification run's receipt against the primary result.

        No money moves here: the verification run has no hold and never settles.
        Its only product is the comparison, and the penalty path it feeds is the
        existing one (`record_verification`).
        """
        shadow_job_id = str(envelope.payload.get("job_id", ""))
        record = await self.store.get_verification_by_shadow(shadow_job_id)
        if record is None:
            raise NotFoundError("unknown verification job")
        extra_index: int | None = None
        if shadow_job_id == record.verification_job_id:
            node_id = record.verification_node_id
            hash_field = "shadow_output_sha256"
        elif shadow_job_id == record.tertiary_job_id:
            node_id = record.tertiary_node_id or ""
            hash_field = "tertiary_output_sha256"
        else:
            extra_index = next(
                (
                    index
                    for index, run in enumerate(record.extra_runs)
                    if run.get("job_id") == shadow_job_id
                ),
                None,
            )
            if extra_index is None:  # pragma: no cover - the lookup matched a run
                raise NotFoundError("unknown verification job")
            node_id = str(record.extra_runs[extra_index].get("node_id", ""))
            hash_field = ""
        node = await self.store.get_node(node_id)
        if node is None:
            raise NotFoundError("the verification node is no longer registered")
        self._verify_self_signed(envelope, RECEIPT_DOMAIN, node.identity_public_key)

        shadow_hash = envelope.payload.get("output_sha256")
        if not isinstance(shadow_hash, str) or len(shadow_hash) != 64:
            raise ReceiptError(
                "verification receipt is missing output_sha256", code="bad_receipt"
            )
        if hash_field:
            stored_hash = getattr(record, hash_field)
        else:
            assert extra_index is not None
            stored_hash = record.extra_runs[extra_index].get("output_sha256")
        if stored_hash is not None and not crypto.constant_time_eq(
            stored_hash, shadow_hash
        ):
            raise ConflictError(
                "a different verification receipt already exists for this job",
                code="duplicate_receipt",
            )
        input_tokens = self._receipt_token(envelope.payload, "input_tokens")
        output_tokens = self._receipt_token(envelope.payload, "output_tokens")
        if hash_field:
            await self.store.update_verification(
                record.job_id, **{hash_field: shadow_hash}
            )
        else:
            assert extra_index is not None
            runs = [dict(run) for run in record.extra_runs]
            runs[extra_index] = {**runs[extra_index], "output_sha256": shadow_hash}
            await self.store.update_verification(record.job_id, extra_runs=runs)
        paid = await self._pay_verification_node(
            record,
            node,
            verification_job_id=shadow_job_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        # Whichever run finishes second triggers the comparison; the hash is
        # persisted so a restart between the two does not lose the sample.
        result = await self._reconcile_verification(record.job_id)
        result["payout_micro"] = paid
        return result

    @staticmethod
    def _receipt_token(payload: dict[str, Any], name: str) -> int:
        value = payload.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ReceiptError(
                f"verification receipt is missing {name}", code="bad_receipt"
            )
        return value

    async def _pay_verification_node(
        self,
        record: VerificationRecord,
        node: NodeRecord,
        *,
        verification_job_id: str,
        input_tokens: int,
        output_tokens: int,
    ) -> int:
        """Pay the operator that ran the shadow execution, out of platform revenue.

        The verification run is a real inference on a real machine, so paying
        nobody would make honesty a loss for the operator being checked. It is
        funded by ``platform:revenue`` — never by the customer, who paid once, and
        never out of another node's earnings — using the shadow receipt's own
        token counts at the primary job's locked rates, capped per run by
        ``verification_payout_cap_micro`` so a self-reported token count cannot
        turn into an unbounded transfer. One idempotency key per shadow job, so a
        retried receipt pays once.
        """
        job = await self.store.get_job(record.job_id)
        if job is None:
            await self.store.audit(
                "job.verification_pay_skipped",
                subject=record.job_id,
                detail={"reason": "primary_job_missing"},
            )
            return 0
        cost = self._cost(job, input_tokens, output_tokens)
        earned = split_amounts(cost, job.split).compute_micro
        amount = min(earned, self.settings.verification_payout_cap_micro)
        if amount <= 0:
            await self.store.audit(
                "job.verification_pay_skipped",
                subject=record.job_id,
                detail={"reason": "nothing_to_pay", "shadow_cost_micro": cost},
            )
            return 0
        await self.store.post_ledger(
            debit=PLATFORM_REVENUE,
            credit=compute_earnings(node.node_id),
            amount_micro=amount,
            idempotency_key=f"verification:{verification_job_id}:compute",
            kind="verification_compute",
            job_id=record.job_id,
        )
        await self.store.audit(
            "job.verification_paid",
            subject=record.job_id,
            detail={
                "verification_job_id": verification_job_id,
                "verification_node_id": node.node_id,
                "amount_micro": amount,
                "shadow_cost_micro": cost,
                "funded_from": PLATFORM_REVENUE,
                "capped": amount != earned,
            },
        )
        return amount

    async def _reconcile_verification(self, job_id: str) -> dict:
        """Compare the two outputs once both receipts are known."""
        record = await self.store.get_verification(job_id)
        if record is None:
            return {"status": "unknown"}
        if record.status == "completed":
            return {
                "status": "completed",
                "outcome": record.outcome,
                "faulty_nodes": [record.faulty_node_id]
                if record.faulty_node_id
                else [],
            }
        if record.status in {
            # The sample was never run (or could not be). A primary receipt
            # arriving later must not rewrite that decision into "waiting for a
            # verifier that was never dispatched".
            "skipped_nondeterministic",
            "daily_cap_reached",
            "no_alternate_node",
            "no_alternate_endpoint",
            "dispatch_failed",
            "lost_sample",
        }:
            return {"status": record.status, "outcome": record.outcome}
        primary_receipt = await self.store.get_receipt(record.job_id)
        primary_hash = ""
        if primary_receipt:
            primary_hash = str(
                primary_receipt.get("payload", {}).get("output_sha256", "")
            )
        if not primary_hash or not record.shadow_output_sha256:
            # Only one side is in. The return value says which side is missing
            # rather than guessing an outcome; the *stored status is left alone*
            # because it records where the dispatch is, and a verifier that has
            # already been handed its run must stay claimable
            # (``dispatched``/``third_scheduled``) until it reports.
            return {
                "status": "awaiting_primary"
                if not primary_hash
                else "awaiting_verification"
            }

        # A disagreement between the primary and the verifier is not a verdict:
        # exact-hash comparison cannot tell which of the two is wrong, and
        # penalising both would punish an honest node half the time. Escalate to
        # another execution on a node distinct by node id AND owner. C8/V2a:
        # a majority now needs three agreeing owners, so escalation may continue
        # past the third run up to ``verification_max_executions`` (default 5).
        mismatched = not crypto.constant_time_eq(
            primary_hash, record.shadow_output_sha256
        )
        if mismatched and record.tertiary_output_sha256 is None:
            if record.tertiary_job_id and record.status in (
                "third_scheduled",
                "third_dispatched",
            ):
                # A tie-breaker is already out; a second receipt must not
                # schedule another one.
                return {"status": "awaiting_tertiary"}
            if await self._schedule_third(record):
                # The gateway task that still holds this request's plaintext
                # picks the stored ticket up with ``take_next_assignment``;
                # whichever side settled the pair does not matter.
                return {"status": "awaiting_tertiary"}
            current = await self.store.get_verification(record.job_id)
            return {
                "status": "completed",
                "outcome": "inconclusive",
                "reason": (current.reason if current else None),
                "faulty_nodes": [],
            }

        outputs = {
            record.primary_node_id: primary_hash,
            record.verification_node_id: record.shadow_output_sha256,
        }
        if record.tertiary_output_sha256 is not None and record.tertiary_node_id:
            outputs[record.tertiary_node_id] = record.tertiary_output_sha256
        for run in record.extra_runs:
            run_job_id = run.get("job_id")
            run_node_id = run.get("node_id")
            run_digest = run.get("output_sha256")
            if run_job_id and run_node_id and run_digest:
                outputs[run_node_id] = run_digest
        if any(not run.get("output_sha256") for run in record.extra_runs):
            # An extra execution is still in flight; its receipt is what this
            # comparison is waiting for.
            return {"status": "awaiting_extra", "executions": len(outputs)}

        owners, trusted = await self._output_owners(outputs)
        verdict = resolve_executions(
            job_id=record.job_id,
            outputs=outputs,
            owners=owners,
            majority_owners=self.settings.verification_majority_owners,
            eligible_owners=trusted,
        )
        if (
            verdict.status == "inconclusive"
            and len(outputs) < self.settings.verification_max_executions
        ):
            if await self._schedule_extra_execution(record, excluded=outputs):
                return {
                    "status": "awaiting_extra",
                    "executions": len(outputs),
                    "detail": verdict.detail,
                }
            record = await self.store.get_verification(record.job_id) or record

        outcome = await self.record_verification(
            record.job_id, outputs, model_id=self._verification_model(record)
        )
        reason = None
        if outcome.status == "inconclusive":
            reason = "owner_majority_not_reached"
        await self.store.update_verification(
            record.job_id,
            status="completed",
            outcome=outcome.status,
            faulty_node_id=(outcome.faulty_nodes[0] if outcome.faulty_nodes else None),
            completed_at=int(self.clock()),
            reason=reason,
        )
        await self.store.audit(
            "job.verification_completed",
            subject=record.job_id,
            detail={
                "outcome": outcome.status,
                "detail": outcome.detail,
                "faulty_nodes": list(outcome.faulty_nodes),
                "primary_node_id": record.primary_node_id,
                "verification_node_id": record.verification_node_id,
                "tertiary_node_id": record.tertiary_node_id,
                "extra_executions": len(record.extra_runs),
                "executions": len(outputs),
            },
        )
        return {
            "status": "completed",
            "outcome": outcome.status,
            "faulty_nodes": list(outcome.faulty_nodes),
            "detail": outcome.detail,
        }

    async def _output_owners(
        self, outputs: dict[str, str]
    ) -> tuple[dict[str, str], set[str]]:
        """Map nodes to owners and decide which owners may vote (C8/V4).

        An owner that cannot vote is still mapped (so its nodes are never
        attributed to someone else), but every one of its votes is dropped by
        the resolver -- including a disagreement, so it cannot be penalised by
        a majority either. The gate is enforced here, once per owner.
        """
        owners: dict[str, str] = {}
        trusted: set[str] = set()
        cache: dict[str, bool] = {}
        for node_id in outputs:
            node = await self.store.get_node(node_id)
            owner = (
                str(node.owner_id) if node is not None and node.owner_id else node_id
            )
            owners[node_id] = owner
            if owner not in cache:
                cache[owner] = await self._owner_may_vote(owner)
            if cache[owner]:
                trusted.add(owner)
        return owners, trusted

    async def _owner_may_vote(self, owner_id: str) -> bool:
        if not self.settings.verification_owner_gate_enabled:
            return True
        try:
            allowed, reason = await self.store.owner_verification_eligible(
                owner_id,
                min_age_seconds=self.settings.verification_owner_min_age_seconds,
                at=int(self.clock()),
            )
        except Exception:
            # An unreadable account is not a vote. Failing closed here can only
            # make a verdict inconclusive, never penalise an honest node.
            return False
        if not allowed:
            await self.store.audit(
                "verification.owner_ineligible",
                subject=owner_id,
                detail={"reason": reason},
            )
        return allowed

    def _verification_model(self, record: VerificationRecord) -> str | None:
        ticket = record.ticket or {}
        payload = ticket.get("payload", {}) if isinstance(ticket, dict) else {}
        model = payload.get("model")
        return str(model) if model else None

    async def take_next_assignment(self, job_id: str) -> dict[str, Any] | None:
        """Hand out the next scheduled execution once, push or pull.

        Covers the third tie-breaker and every extra execution C8/V2a adds. The
        status moves under the same call, so two callers cannot both dispatch
        the same run.
        """
        record = await self.store.get_verification(job_id)
        if record is None:
            return None
        if record.status == "third_scheduled":
            return await self._take_third(record)
        if record.status != "extra_scheduled":
            return None
        for index, run in enumerate(record.extra_runs):
            if run.get("dispatched"):
                continue
            node = await self.store.get_node(run.get("node_id", ""))
            if node is None or not run.get("ticket") or not run.get("job_id"):
                await self.store.update_verification(
                    job_id, status="dispatch_failed", reason="extra_node_gone"
                )
                return None
            lost = await self._dispatch_slot(node, str(run["job_id"]))
            if lost:
                await self._lose_verification_sample(job_id, lost)
                return None
            extra_runs = [dict(item) for item in record.extra_runs]
            extra_runs[index] = {**extra_runs[index], "dispatched": True}
            await self.store.update_verification(
                job_id, status="extra_dispatched", extra_runs=extra_runs
            )
            await self.store.audit(
                "job.verification_extra_dispatched",
                subject=job_id,
                detail={
                    "verification_job_id": run["job_id"],
                    "node_id": node.node_id,
                    "transport": node.transport,
                    "execution": index + 4,
                },
            )
            return self._assignment(
                record,
                node=node,
                verification_job_id=run["job_id"],
                ticket=run["ticket"],
            )
        return None

    async def take_tertiary_assignment(self, job_id: str) -> dict[str, Any] | None:
        """Backwards-compatible name for :meth:`take_next_assignment`."""
        return await self.take_next_assignment(job_id)

    async def _take_third(self, record: VerificationRecord) -> dict[str, Any] | None:
        if not record.tertiary_ticket or not record.tertiary_job_id:
            return None
        node = await self.store.get_node(record.tertiary_node_id or "")
        if node is None:
            await self.store.update_verification(
                record.job_id, status="dispatch_failed", reason="tertiary_node_gone"
            )
            return None
        lost = await self._dispatch_slot(node, record.tertiary_job_id)
        if lost:
            await self._lose_verification_sample(record.job_id, lost)
            return None
        await self.store.update_verification(record.job_id, status="third_dispatched")
        await self.store.audit(
            "job.verification_third_dispatched",
            subject=record.job_id,
            detail={
                "tertiary_job_id": record.tertiary_job_id,
                "tertiary_node_id": node.node_id,
                "transport": node.transport,
            },
        )
        return self._assignment(
            record,
            node=node,
            verification_job_id=record.tertiary_job_id,
            ticket=record.tertiary_ticket,
        )

    async def _schedule_third(self, record: VerificationRecord) -> bool:
        """Schedule the tie-breaking execution, or record why it could not run.

        The third run counts against the same daily dispatch cap and the same
        per-run payout cap as the second, and is paid by the platform like it.
        Nothing here may raise: the caller is a gateway background task holding
        a customer's completed request, so a store outage becomes an
        inconclusive record (nobody penalised) rather than an exception.
        """
        now = int(self.clock())
        try:
            if not await self._claim_verification_slot(now):
                await self.store.update_verification(
                    record.job_id,
                    status="completed",
                    outcome="inconclusive",
                    reason="daily_cap_reached",
                    completed_at=now,
                )
                await self.store.audit(
                    "job.verification_inconclusive",
                    subject=record.job_id,
                    detail={"reason": "daily_cap_reached"},
                )
                return False

            job = await self.store.get_job(record.job_id)
            if job is None:  # pragma: no cover - the caller has the job
                return False
            model = await self.store.get_model(job.model)
            candidates = [
                self._candidate(node, now=now)
                for node in await self.store.list_nodes()
                if node.last_heartbeat is not None
                and now - int(node.last_heartbeat) <= HEARTBEAT_TIMEOUT_SECONDS
            ]
            if self.pull is not None:
                enriched: list[WorkerCandidate] = []
                for candidate in candidates:
                    if candidate.transport == "pull":
                        ready = await self.pull.is_ready(candidate.node_id)
                        p95, _measured = self.pull.metrics.dispatch_p95(
                            candidate.node_id
                        )
                        candidate = replace(
                            candidate, parked=ready, dispatch_ms_p95=p95
                        )
                    enriched.append(candidate)
                candidates = enriched

            primary = await self.store.get_node(record.primary_node_id)
            second = await self.store.get_node(record.verification_node_id)
            owners = {
                node.owner_id
                for node in (primary, second)
                if node is not None and node.owner_id
            }
            # C9/L1: the tie-breaker holds its chosen pull node's park slot too,
            # or it would be handed to a queue another job already took.
            candidates = await self._verification_candidates(candidates)
            tried: set[str] = set()
            tertiary_job_id = uuid.uuid4().hex
            while True:
                selection = select_worker(
                    candidates,
                    Requirements(
                        model=job.model,
                        vram_gb=model.required_vram_gb if model is not None else None,
                        via_gateway=True,
                        verification=True,
                    ),
                    now=now,
                    exclude=frozenset(
                        {record.primary_node_id, record.verification_node_id}
                    )
                    | tried,
                    exclude_owners=frozenset(owners),
                )
                third = await self.store.get_node(selection.worker.node_id)
                if (
                    third is None
                ):  # pragma: no cover - the candidate came from the store
                    return False
                blocked = await self._hold_verification_slot(third, tertiary_job_id)
                if not blocked:
                    break
                tried.add(third.node_id)
            ticket_document, _ticket = self.tickets.issue(
                job_id=tertiary_job_id,
                account_id=record.account_id,
                node_id=third.node_id,
                model=job.model,
                worker_public_key=third.session_public_key,
                confidentiality=Confidentiality(third.confidentiality),
                max_tokens=job.max_tokens,
                max_price_micro=job.max_price_micro or 0,
                now=now,
                ttl_seconds=int(self.settings.ticket_ttl_seconds),
            )
            await self.store.update_verification(
                record.job_id,
                status="third_scheduled",
                tertiary_job_id=tertiary_job_id,
                tertiary_node_id=third.node_id,
                tertiary_ticket=ticket_document,
                reason="primary_verifier_mismatch",
            )
            await self.store.audit(
                "job.verification_third_scheduled",
                subject=record.job_id,
                detail={
                    "tertiary_job_id": tertiary_job_id,
                    "tertiary_node_id": third.node_id,
                    "owner_unknown": selection.owner_unknown,
                },
            )
            return True
        except NoEligibleWorker as exc:
            reason = (
                "no_eligible_third_node"
                if exc.code == "no_eligible_worker"
                else "no_attested_third_node"
            )
            await self.store.update_verification(
                record.job_id,
                status="completed",
                outcome="inconclusive",
                reason=reason,
                completed_at=now,
            )
            await self.store.audit(
                "job.verification_inconclusive",
                subject=record.job_id,
                detail={"reason": reason, "rejected": exc.details},
            )
            return False
        except Exception as exc:
            # Redis or the store is down. Fail closed: no third execution, no
            # penalty, and a reason on the record instead of an exception out of
            # the gateway's background task.
            await self.store.audit(
                "job.verification_inconclusive",
                subject=record.job_id,
                detail={
                    "reason": "verification_store_unavailable",
                    "error": type(exc).__name__,
                },
            )
            await self.store.update_verification(
                record.job_id,
                status="completed",
                outcome="inconclusive",
                reason="verification_store_unavailable",
                completed_at=now,
            )
            return False

    async def _schedule_extra_execution(
        self, record: VerificationRecord, *, excluded: dict[str, str]
    ) -> bool:
        """Schedule one more execution while an owner majority is still missing.

        C8/V2a: the first three executions can split 2-1 without the agreeing
        side owning three distinct owners. Rather than call that inconclusive
        immediately, ask a node owned by someone new to run the same request,
        up to ``verification_max_executions`` (5). The extra run is platform
        paid, counted against ``verification_daily_cap``, and never billed to
        the customer. Any refusal is inconclusive, never a penalty.
        """
        now = int(self.clock())
        try:
            job = await self.store.get_job(record.job_id)
            if job is None:  # pragma: no cover - the caller has the job
                return False
            if not await self._claim_verification_slot(now):
                await self.store.audit(
                    "job.verification_extra_refused",
                    subject=record.job_id,
                    detail={"reason": "daily_cap_reached"},
                )
                return False
            model = await self.store.get_model(job.model)
            candidates = [
                self._candidate(node, now=now)
                for node in await self.store.list_nodes()
                if node.last_heartbeat is not None
                and now - int(node.last_heartbeat) <= HEARTBEAT_TIMEOUT_SECONDS
            ]
            if self.pull is not None:
                enriched: list[WorkerCandidate] = []
                for candidate in candidates:
                    if candidate.transport == "pull":
                        ready = await self.pull.is_ready(candidate.node_id)
                        p95, _measured = self.pull.metrics.dispatch_p95(
                            candidate.node_id
                        )
                        candidate = replace(
                            candidate, parked=ready, dispatch_ms_p95=p95
                        )
                    enriched.append(candidate)
                candidates = enriched
            used = {
                record.primary_node_id,
                record.verification_node_id,
                record.tertiary_node_id or "",
                *excluded.keys(),
            }
            used_owners: set[str] = set()
            for node_id in used:
                node = await self.store.get_node(node_id) if node_id else None
                if node is not None and node.owner_id:
                    used_owners.add(str(node.owner_id))
            # C9/L1: each extra execution holds its pull node's slot as well.
            candidates = await self._verification_candidates(candidates)
            tried: set[str] = set()
            extra_job_id = uuid.uuid4().hex
            while True:
                selection = select_worker(
                    candidates,
                    Requirements(
                        model=job.model,
                        vram_gb=model.required_vram_gb if model is not None else None,
                        via_gateway=True,
                        verification=True,
                    ),
                    now=now,
                    exclude=frozenset(used) | tried,
                    exclude_owners=frozenset(used_owners),
                )
                extra = await self.store.get_node(selection.worker.node_id)
                if (
                    extra is None
                ):  # pragma: no cover - the candidate came from the store
                    return False
                blocked = await self._hold_verification_slot(extra, extra_job_id)
                if not blocked:
                    break
                tried.add(extra.node_id)
            ticket_document, _ticket = self.tickets.issue(
                job_id=extra_job_id,
                account_id=record.account_id,
                node_id=extra.node_id,
                model=job.model,
                worker_public_key=extra.session_public_key,
                confidentiality=Confidentiality(extra.confidentiality),
                max_tokens=job.max_tokens,
                max_price_micro=job.max_price_micro or 0,
                now=now,
                ttl_seconds=int(self.settings.ticket_ttl_seconds),
            )
            runs = [dict(run) for run in record.extra_runs]
            runs.append(
                {
                    "job_id": extra_job_id,
                    "node_id": extra.node_id,
                    "ticket": ticket_document,
                    "output_sha256": None,
                    "dispatched": False,
                }
            )
            await self.store.update_verification(
                record.job_id,
                status="extra_scheduled",
                extra_runs=runs,
                reason="owner_majority_needs_more_executions",
            )
            await self.store.audit(
                "job.verification_extra_scheduled",
                subject=record.job_id,
                detail={
                    "verification_job_id": extra_job_id,
                    "node_id": extra.node_id,
                    "execution": len(runs) + 3,
                    "owner_unknown": selection.owner_unknown,
                },
            )
            return True
        except NoEligibleWorker as exc:
            await self.store.audit(
                "job.verification_extra_refused",
                subject=record.job_id,
                detail={"reason": "no_eligible_extra_node", "rejected": exc.details},
            )
            return False
        except Exception as exc:
            await self.store.audit(
                "job.verification_extra_refused",
                subject=record.job_id,
                detail={
                    "reason": "verification_store_unavailable",
                    "error": type(exc).__name__,
                },
            )
            return False

    # ── known-answer canaries (C8/V2b) ──────────────────────────────────

    async def register_canary_probe(
        self,
        *,
        model_id: str,
        probe_id: str,
        messages: list[dict[str, str]],
        max_tokens: int | None = None,
    ) -> CanaryProbeRecord:
        """Record a probe's prompt. Accepted hashes arrive as observations."""
        probe = CanaryProbeRecord(
            model_id=model_id,
            probe_id=probe_id,
            messages=messages,
            max_tokens=max_tokens or self.settings.canary_max_tokens,
            created_at=int(self.clock()),
        )
        await self.store.save_canary_probe(probe)
        return probe

    async def record_canary_observation(
        self,
        *,
        model_id: str,
        probe_id: str,
        output_sha256: str,
        source: str,
    ) -> dict[str, Any]:
        """Record one trusted engine's output for a probe (registry ground truth).

        Two *distinct* sources on the same hash confirm the probe. One source
        leaves it marked ``single_source``: it can still be sent, but a failure
        is logged and never penalised until a second engine confirms it.
        """
        if len(output_sha256) != 64:
            raise ValidationError(
                "canary output hash must be sha256", code="bad_canary"
            )
        sources = await self.store.add_canary_observation(
            model_id, probe_id, output_sha256, source
        )
        probe = await self.store.get_canary_probe(model_id, probe_id)
        confirmed = bool(probe and probe.confirmed)
        await self.store.audit(
            "canary.observed",
            subject=f"{model_id}:{probe_id}",
            detail={
                "source": source,
                "sources": sources,
                "confirmed": confirmed,
            },
        )
        return {
            "model_id": model_id,
            "probe_id": probe_id,
            "output_sha256": output_sha256,
            "sources": sources,
            "confirmed": confirmed,
        }

    async def list_canary_probes(self, model_id: str) -> list[CanaryProbeRecord]:
        return await self.store.list_canary_probes(model_id)

    async def schedule_canary(
        self,
        node_id: str,
        *,
        model_id: str | None = None,
        reason: str = "random",
    ) -> dict[str, Any] | None:
        """Queue a canary for a registered node, return its dispatch assignment.

        At registration the first model with a registered probe is used; the
        background loop covers the rest at random. No probe known for any of the
        node's models means no canary -- an empty registry must not invent
        ground truth.
        """
        node = await self.store.get_node(node_id)
        if node is None or node.suspended:
            return None
        models = [model_id] if model_id else list(node.models)
        random.shuffle(models)
        for candidate in models:
            chosen, relaxed = await self._select_canary_probe(
                candidate, node.node_id, confirmed_only=False
            )
            if chosen is None:
                continue
            if relaxed:
                await self.store.audit(
                    "canary.cooldown_relaxed",
                    subject=node.node_id,
                    detail={"probe_id": chosen.probe_id, "model": candidate},
                )
            return await self._issue_canary_run(
                node, chosen, attempt=1, parent_job_id=None, reason=reason
            )
        return None

    async def _select_canary_probe(
        self, model_id: str, node_id: str, *, confirmed_only: bool
    ) -> tuple[CanaryProbeRecord | None, bool]:
        """Pick a live probe, preferring one not used on this node recently.

        C10/C-PRIV rotation: retired probes are never selected. Within the
        cooldown window one node is not asked the same probe twice, so a cheater
        cannot cache one answer (or fingerprint one prompt) and ride it. If the
        bank is too small to honour the cooldown, the least dishonest option is
        still to probe: a candidate is reused and the relaxation is audited,
        because silently skipping the probe would weaken D1's detection bound.
        """
        probes = await self.store.list_canary_probes(model_id)
        pool = [
            probe
            for probe in probes
            if not probe.retired and (probe.confirmed or not confirmed_only)
        ]
        if not pool:
            return None, False
        cooldown = int(self.settings.canary_probe_cooldown_seconds)
        if cooldown > 0:
            since = int(self.clock()) - cooldown
            recent = await self.store.canary_probe_uses_since(model_id, node_id, since)
            fresh = [probe for probe in pool if probe.probe_id not in recent]
            if fresh:
                return random.choice(fresh), False
            return random.choice(pool), True
        return random.choice(pool), False

    async def schedule_conviction_canary(
        self, node_id: str, *, model_id: str | None, job_id: str
    ) -> bool:
        """Queue a known-answer probe because a majority disagreed (C9/L2).

        The conviction rule: three agreeing owners are evidence that a fourth
        output is wrong, but they can also be three colluding accounts. The
        strike is therefore withheld until a canary -- accepted by two
        independent trusted engines -- confirms this node cannot reproduce a
        known answer. False means no confirmed probe exists for the model, and
        the caller falls back to the lower-confidence majority strike.
        """
        if not model_id:
            return False
        node = await self.store.get_node(node_id)
        if node is None or node.suspended:
            return False
        chosen, _relaxed = await self._select_canary_probe(
            model_id, node.node_id, confirmed_only=True
        )
        if chosen is None:
            return False
        run = await self._issue_canary_run(
            node,
            chosen,
            attempt=1,
            parent_job_id=job_id,
            reason="conviction",
            require_park=False,
        )
        await self.store.audit(
            "canary.conviction_queued",
            subject=node_id,
            detail={
                "job_id": job_id,
                "model": model_id,
                "queued": run is not None,
            },
        )
        return True

    async def _canary_ticket(
        self, node: NodeRecord, probe: CanaryProbeRecord, job_id: str, now: int
    ) -> dict[str, Any]:
        """Build a ticket the worker cannot tell apart from a customer's.

        The account id is a real account (the node's owner) and every other
        field matches a customer/verification ticket: no field says "canary".
        """
        account_id = str(node.owner_id or "00000000-0000-4000-8000-000000000000")
        ticket_document, _ticket = self.tickets.issue(
            job_id=job_id,
            account_id=account_id,
            node_id=node.node_id,
            model=probe.model_id,
            worker_public_key=node.session_public_key,
            confidentiality=Confidentiality(node.confidentiality),
            max_tokens=probe.max_tokens,
            max_price_micro=0,
            now=now,
        )
        return ticket_document

    async def _issue_canary_run(
        self,
        node: NodeRecord,
        probe: CanaryProbeRecord,
        *,
        attempt: int,
        parent_job_id: str | None,
        reason: str,
        require_park: bool = True,
        expires_at: int | None = None,
    ) -> dict[str, Any] | None:
        """Save one canary run, reserving its slot when the node is parked.

        ``require_park=False`` (C9/L2) is for a conviction probe: the verdict
        that queued it is already in, so the run is saved as ``scheduled`` and
        the periodic dispatch hands it over as soon as the node has a slot.

        ``expires_at`` (C10) makes the row a *confirmation obligation*: a
        re-probe that could not take a park right now is persisted anyway, with
        ``due_at``/``expires_at`` and no ticket. The periodic dispatch issues a
        fresh ticket when the node next parks, so the handoff is never silently
        dropped and the ticket never goes stale while it waits.
        """
        now = int(self.clock())
        obligation = expires_at is not None
        # K1: a canary takes the same atomic park reservation as a customer
        # job. Without it the window between "this node is parked" and "push
        # the handoff" is open, and a worker cycling its park (the normal case
        # under load, and always at registration) leaves nothing to push into.
        reserved_park_id: str | None = None
        if self.pull is not None and node.transport == "pull":
            park = await self.pull.current_park(node.node_id, raise_on_error=True)
            if park is None:
                if not obligation:
                    await self.store.audit(
                        "canary.deferred",
                        subject=node.node_id,
                        detail={
                            "reason": "not_parked",
                            "probe_id": probe.probe_id,
                        },
                    )
                    if require_park:
                        return None
            else:
                reserved_park_id = str(park["park_id"])
        job_id = uuid.uuid4().hex
        if self.pull is not None and reserved_park_id is not None:
            ttl = (
                max(
                    int(self.settings.ticket_ttl_seconds),
                    int(self.settings.pull_start_timeout_seconds),
                )
                + 30
            )
            reserved = await self.pull.reserve_park(
                node.node_id, reserved_park_id, job_id, ttl
            )
            if not reserved:
                await self.store.audit(
                    "canary.deferred",
                    subject=node.node_id,
                    detail={
                        "reason": "reservation_miss",
                        "probe_id": probe.probe_id,
                    },
                )
                if not obligation:
                    return None
                reserved_park_id = None
        # An obligation that could not take a park is saved without a ticket:
        # issuing one now would hand the worker a ticket that expires while it
        # is not parked, and the retry at the next park issues a fresh one.
        deferred = (
            obligation
            and self.pull is not None
            and node.transport == "pull"
            and reserved_park_id is None
        )
        ticket_document = (
            None if deferred else await self._canary_ticket(node, probe, job_id, now)
        )
        run = CanaryRunRecord(
            job_id=job_id,
            node_id=node.node_id,
            model_id=probe.model_id,
            probe_id=probe.probe_id,
            attempt=attempt,
            parent_job_id=parent_job_id,
            status="scheduled",
            ticket=ticket_document,
            created_at=now,
            due_at=now if obligation else 0,
            expires_at=expires_at,
        )
        try:
            await self.store.save_canary_run(run)
        except BaseException:
            if self.pull is not None:
                await self.pull.release_park_reservation(job_id)
            raise
        await self.store.audit(
            "canary.scheduled",
            subject=node.node_id,
            detail={
                "model": probe.model_id,
                "probe_id": probe.probe_id,
                "attempt": attempt,
                "reason": reason,
                "deferred": deferred,
            },
        )
        if deferred:
            await self.store.audit(
                "canary.confirmation_pending",
                subject=node.node_id,
                detail={
                    "job_id": job_id,
                    "probe_id": probe.probe_id,
                    "attempt": attempt,
                    "reason": "not_parked",
                    "due_at": run.due_at,
                    "expires_at": run.expires_at,
                },
            )
        return self._canary_assignment(run, node, probe)

    def _canary_assignment(
        self, run: CanaryRunRecord, node: NodeRecord, probe: CanaryProbeRecord
    ) -> dict[str, Any]:
        """The dispatcher's view. ``plaintext`` never leaves the coordinator."""
        return {
            "job_id": run.job_id,
            "verification_job_id": run.job_id,
            "node_id": node.node_id,
            "endpoint": node.endpoint,
            "transport": node.transport,
            "worker_public_key": node.session_public_key,
            "ticket": run.ticket,
            "plaintext": self._canary_plaintext(probe),
            "probe_id": probe.probe_id,
            "model_id": probe.model_id,
        }

    @staticmethod
    def _canary_plaintext(probe: CanaryProbeRecord) -> bytes:
        return crypto.canonical_json(
            {
                "model": probe.model_id,
                "messages": probe.messages,
                "max_tokens": probe.max_tokens,
                "temperature": 0.0,
                "top_p": 1.0,
                "stop": [],
                "stream": False,
            }
        )

    async def take_canary_assignment(self, job_id: str) -> dict[str, Any] | None:
        """Hand a scheduled canary to the dispatcher exactly once."""
        run = await self.store.get_canary_run(job_id)
        if run is None or run.status != "scheduled":
            return None
        now = int(self.clock())
        # C10: exactly one dispatcher may hand a run over. Two coordinator
        # processes running the sweep both used to read this ``scheduled`` row
        # and push the same handoff into the park: the loser's gateway idled
        # out and failed the run as ``canary_transport_failed``, after which
        # the worker's pull-start 404'd. The transition, not the read, decides.
        if not await self.store.mark_canary_dispatched(job_id):
            return None
        if run.expires_at is not None and int(run.expires_at) <= now:
            # The window closed before the node parked: record it as
            # unverifiable and give the slot back. Never a penalty.
            await self._expire_canary_obligation(run, now)
            return None
        node = await self.store.get_node(run.node_id)
        probe = await self.store.get_canary_probe(run.model_id, run.probe_id)
        if node is None or probe is None:
            await self.store.update_canary_run(
                job_id,
                status="dispatch_failed",
                reason="canary_node_or_probe_gone",
                completed_at=int(self.clock()),
            )
            return None
        if self.pull is not None and node.transport == "pull":
            # A conviction canary may have been queued while the node had no
            # park; take its slot now, or leave the run scheduled for the next
            # sweep. Never dispatch into a queue nobody reads (C9/L1).
            lost = await self._ensure_verification_slot(node, job_id)
            if lost:
                # Nothing was handed over, so the run is not dispatched: put
                # it back for the next sweep (and its obligation can expire).
                await self.store.update_canary_run(job_id, status="scheduled")
                await self.store.audit(
                    "canary.deferred",
                    subject=node.node_id,
                    detail={"reason": lost, "job_id": job_id},
                )
                return None
        if run.ticket is None:
            # A confirmation obligation persisted while the node was between
            # parks: the node is parked now, so issue its ticket at dispatch
            # time rather than leaving a stale one on the row.
            ticket_document = await self._canary_ticket(node, probe, job_id, now)
            await self.store.update_canary_run(job_id, ticket=ticket_document)
            run.ticket = ticket_document
        await self.store.update_canary_run(job_id, status="dispatched")
        await self.store.audit(
            "canary.dispatched",
            subject=node.node_id,
            detail={
                "job_id": job_id,
                "model": run.model_id,
                "probe_id": run.probe_id,
                "attempt": run.attempt,
                "transport": node.transport,
            },
        )
        return self._canary_assignment(run, node, probe)

    async def reschedule_canary(self, job_id: str, reason: str) -> None:
        """Put a canary back in the queue when it never reached a worker.

        Losing the park slot between take and claim is a lifetime race, not a
        transport failure: nobody was handed the run, so failing it would
        report a lost probe that never happened. The next sweep tries again
        (bounded for an obligation by its ``expires_at``).
        """
        run = await self.store.get_canary_run(job_id)
        if run is None or run.status != "dispatched":
            return
        await self.store.update_canary_run(job_id, status="scheduled")
        await self.store.audit(
            "canary.deferred",
            subject=run.node_id,
            detail={"reason": reason, "job_id": job_id},
        )

    async def expire_canary_obligations(self) -> int:
        """Close confirmation re-probes whose window elapsed without a park.

        C10: an obligation that cannot be handed over is never silently
        dropped and never becomes evidence. It is recorded as
        ``unverifiable_for_confirmation`` (no penalty, no credit toward trust)
        so the detection gap is visible instead of hidden behind a cheater that
        happens to stay between parks.
        """
        now = int(self.clock())
        expired = await self.store.list_expired_canary_obligations(now)
        for run in expired:
            await self._expire_canary_obligation(run, now)
        return len(expired)

    async def _expire_canary_obligation(self, run: CanaryRunRecord, now: int) -> None:
        await self.store.update_canary_run(
            run.job_id,
            status="expired",
            reason="confirmation_window_elapsed",
            completed_at=now,
        )
        if self.pull is not None:
            await self.pull.release_park_reservation(run.job_id)
        await self.store.audit(
            "canary.unverifiable_for_confirmation",
            subject=run.node_id,
            detail={
                "job_id": run.job_id,
                "probe_id": run.probe_id,
                "attempt": run.attempt,
                "due_at": run.due_at,
                "expires_at": run.expires_at,
            },
        )

    async def submit_canary_receipt(self, envelope: SignedEnvelope) -> dict[str, Any]:
        """Compare a canary receipt with the registry's accepted hash.

        A mismatch is *not* a penalty: it schedules a re-probe with a different
        canary on the same node. Only a repeated mismatch on a probe confirmed
        by two independent engines becomes a strike, because there is no majority
        here that could be gamed. Single-source probes never penalise.
        """
        job_id = str(envelope.payload.get("job_id", ""))
        run = await self.store.get_canary_run(job_id)
        if run is None:
            raise NotFoundError("unknown canary job")
        node = await self.store.get_node(run.node_id)
        if node is None:
            raise NotFoundError("the canary node is no longer registered")
        self._verify_self_signed(envelope, RECEIPT_DOMAIN, node.identity_public_key)
        digest = envelope.payload.get("output_sha256")
        if not isinstance(digest, str) or len(digest) != 64:
            raise ReceiptError(
                "canary receipt is missing output_sha256", code="bad_receipt"
            )
        if run.output_sha256 is not None:
            if not crypto.constant_time_eq(run.output_sha256, digest):
                raise ConflictError(
                    "a different canary receipt already exists for this job",
                    code="duplicate_receipt",
                )
            # The same receipt arrives twice: the worker posts it over HTTP and
            # the gateway also reads it from the frame stream. The verdict is
            # already recorded; re-running it would schedule a second re-probe
            # and add strike weight twice, so answer with what is on record.
            return {
                "status": "replay",
                "recorded": run.status,
                "node_id": node.node_id,
            }
        probe = await self.store.get_canary_probe(run.model_id, run.probe_id)
        now = int(self.clock())
        if probe is None:  # pragma: no cover - the run was issued from a probe
            await self.store.update_canary_run(
                job_id,
                status="failed",
                output_sha256=digest,
                reason="canary_probe_missing",
                completed_at=now,
            )
            return {"status": "failed", "reason": "canary_probe_missing"}
        if digest in probe.hashes:
            await self.store.update_canary_run(
                job_id,
                status="passed",
                output_sha256=digest,
                completed_at=now,
            )
            await self.store.audit(
                "canary.passed",
                subject=node.node_id,
                detail={
                    "job_id": job_id,
                    "model": run.model_id,
                    "probe_id": run.probe_id,
                    "attempt": run.attempt,
                },
            )
            return {"status": "passed", "node_id": node.node_id}

        await self.store.update_canary_run(
            job_id,
            status="failed",
            output_sha256=digest,
            reason="canary_mismatch",
            completed_at=now,
        )
        await self.store.audit(
            "canary.failed",
            subject=node.node_id,
            detail={
                "job_id": job_id,
                "model": run.model_id,
                "probe_id": run.probe_id,
                "attempt": run.attempt,
                "probe_confirmed": probe.confirmed,
                "probe_sources": probe.sources,
            },
        )
        if not probe.confirmed:
            await self.store.update_canary_run(job_id, reason="canary_single_source")
            await self.store.audit(
                "canary.single_source_unconfirmed",
                subject=node.node_id,
                detail={"job_id": job_id, "probe_id": run.probe_id},
            )
            return {"status": "single_source", "node_id": node.node_id}
        if run.attempt < self.settings.canary_reprobe_attempts:
            replays = [
                candidate
                for candidate in await self.store.list_canary_probes(run.model_id)
                if candidate.confirmed and candidate.probe_id != run.probe_id
            ]
            if replays:
                window = max(1, int(self.settings.canary_confirmation_window_seconds))
                assignment = await self._issue_canary_run(
                    node,
                    random.choice(replays),
                    attempt=run.attempt + 1,
                    parent_job_id=run.job_id,
                    reason="reprobe",
                    expires_at=now + window,
                )
                if assignment is None:  # pragma: no cover - obligations persist
                    return {"status": "deferred", "node_id": node.node_id}
                if assignment.get("ticket") is None:
                    # Persisted as an obligation: handed over at the next park.
                    return {
                        "status": "deferred",
                        "node_id": node.node_id,
                        "job_id": assignment["job_id"],
                        "due_at": now,
                        "expires_at": now + window,
                    }
                return {
                    "status": "reprobe",
                    "node_id": node.node_id,
                    "assignment": assignment,
                    "plaintext": assignment["plaintext"],
                }
            await self.store.audit(
                "canary.no_alternate_probe",
                subject=node.node_id,
                detail={"job_id": job_id, "model": run.model_id},
            )
            return {"status": "no_alternate_probe", "node_id": node.node_id}

        weight = await self._record_verification_failure(
            node.node_id,
            kind="canary",
            reason="canary_mismatch",
            job_id=run.job_id,
            model_id=run.model_id,
        )
        await self.store.update_canary_run(
            job_id, status="confirmed", reason="repeated_canary_failure"
        )
        await self.store.audit(
            "canary.confirmed_failure",
            subject=node.node_id,
            detail={
                "job_id": job_id,
                "model": run.model_id,
                "probe_id": run.probe_id,
                "attempts": run.attempt,
                "strike_weight": round(weight, 3),
            },
        )
        return {
            "status": "confirmed",
            "node_id": node.node_id,
            "model": run.model_id,
            "strike_weight": round(weight, 3),
        }

    async def fail_canary(self, job_id: str, reason: str) -> None:
        """Record a canary that could not be run. Never a penalty for the node."""
        run = await self.store.get_canary_run(job_id)
        if run is None or run.status in (
            "passed",
            "failed",
            "confirmed",
            "dispatch_failed",
        ):
            return
        await self.store.update_canary_run(
            job_id,
            status="dispatch_failed",
            reason=reason,
            completed_at=int(self.clock()),
        )
        if self.pull is not None:
            await self.pull.release_park_reservation(job_id)
        await self.store.audit(
            "canary.dispatch_failed",
            subject=run.node_id,
            detail={"job_id": job_id, "reason": reason},
        )

    async def _note_undispatched_verification(self, job_id: str) -> None:
        """Mark a sampled job that finished without a verification run.

        A receipt arriving over the SDK path means the client did the work and
        the coordinator never held the plaintext, so it cannot re-run the job.
        Recording that honestly is the difference between "unsampled" and
        "sampled but unverifiable" — the latter is the coverage gap 6.1 names.
        """
        record = await self.store.get_verification(job_id)
        if record is None or record.status != "scheduled":
            return
        await self.store.update_verification(job_id, status="not_dispatched_sdk_mode")
        await self.store.audit(
            "job.verification_skipped",
            subject=job_id,
            detail={"reason": "not_dispatched_sdk_mode"},
        )

    async def fail_verification(self, job_id: str, reason: str) -> None:
        """Record that a scheduled verification could not be dispatched."""
        record = await self.store.get_verification(job_id)
        if record is None or record.status == "completed":
            return
        # C6b/Part 3: a sample that never completes is a lost sample, recorded
        # with why. It is terminal (the coverage report counts it, the sweep
        # does not retry it) and it penalizes neither node.
        await self.store.update_verification(
            job_id, status="dispatch_failed", reason=reason[:48]
        )
        await self.store.audit(
            "job.verification_failed",
            subject=job_id,
            detail={"reason": reason[:300]},
        )
        # C9/L1: the sample is over, so its hold on the verifier's slot is too.
        await self._release_verification_slots(record)

    # ── Redis failure signalling (the paths fail closed; say so) ───────────

    def _note_redis_failure(self, event: dict[str, Any]) -> None:
        """Alert seam for the Redis-backed security paths.

        ``note_redis_failure`` already logged at ERROR and incremented a
        counter; a log line alone is not enough when the failure is *why* every
        ticket suddenly looks like a replay. This queues the event and, when a
        loop is running here, writes the ``ai.redis_unavailable`` audit row
        immediately; otherwise the queue is drained by ``flush_redis_failures``.
        """
        self.redis_failures.append(dict(event))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Helper thread / plain sync context: the background sweep drains.
            return
        task = loop.create_task(self.flush_redis_failures())
        self._redis_audit_tasks.add(task)
        task.add_done_callback(self._redis_audit_tasks.discard)

    async def flush_redis_failures(self) -> int:
        """Write one audit row per queued Redis failure; return how many.

        Safe to call from anywhere and to call concurrently: events are removed
        from the queue before the write, so nothing is audited twice.
        """
        written = 0
        while self.redis_failures:
            event = self.redis_failures.popleft()
            detail = {
                "operation": event.get("operation", "unknown"),
                "key_fingerprint": event.get("key_fingerprint", ""),
                "error": event.get("error", "unavailable"),
                "fail_closed": True,
            }
            try:
                await self.store.audit(
                    "ai.redis_unavailable",
                    actor="coordinator",
                    subject=str(detail["operation"]),
                    detail=detail,
                )
            except Exception:
                logger.exception("ai.redis_unavailable audit write failed")
                continue
            written += 1
        return written

    async def mark_dispatched(self, job_id: str) -> bool:
        """Record that the job left the coordinator. Exactly once.

        Called at the two points that actually dispatch: the gateway just before
        the first encrypted byte goes to a worker, and the direct route just
        before the ticket is returned to the SDK client. After this returns
        True the job may never be abandoned — a crash this side of settlement
        is the sweep's business, because the worker may already be running it.
        """
        return await self.store.mark_dispatched(job_id, int(self.clock()))

    async def abandon_placement(self, job_id: str, reason: str) -> bool:
        """Fail a job that never left the coordinator, and release its hold.

        Placement creates the hold and the job before the gateway verifies the
        ticket and the worker endpoint. If any of that fails (a ticket-store
        outage, a mismatched worker key, a missing endpoint) the request is
        answered with an error, so the job must not sit `placed` with a hold
        until the 900 s sweep: the customer's available balance would be
        reduced for a request that never ran.

        Idempotent, and **only** reachable before dispatch. ``dispatched_at`` is
        the authority (K2), not the caller's position in the code: it is set
        atomically before the first byte leaves the coordinator, so a job that
        the worker may already be running can never have its hold released and
        be marked failed here. Such a job is left for the TTL sweep, which
        expires it and frees the hold once the worker has provably not reported.
        """
        job = await self.store.get_job(job_id)
        if job is None or job.status != JobStatus.PLACED.value:
            return False
        if job.dispatched_at is not None:
            return False
        if self.pull is not None and job.node_id:
            # The placement reserved this worker's slot (C7/B3); a request that
            # never left the coordinator must give it back at once.
            await self.pull.release_park_reservation(job_id)
        await self.store.release_hold(job_id)
        await self.store.mark_job(job_id, status=JobStatus.FAILED.value)
        await self.store.audit(
            "job.abandoned",
            actor="coordinator",
            subject=job_id,
            detail={"reason": reason},
        )
        logger.warning("abandoned placement %s before dispatch (%s)", job_id, reason)
        return True

    async def expire_stale_jobs(self) -> list[str]:
        """Fail jobs whose worker never reported and release their holds."""
        await self.flush_redis_failures()
        expired = await self.store.expire_stale_jobs(JOB_TTL_SECONDS)
        if self.pull is not None:
            # An expired job can no longer be claimed; give its park slot back
            # instead of waiting for the reservation TTL (C7/B3).
            for job_id in expired:
                await self.pull.release_park_reservation(job_id)
            # Durable backstop for the per-claim watch task: a claimed pull job
            # that never started fails early on whichever replica sweeps.
            for job_id in await self.pull.stale_unstarted(
                self.settings.pull_start_timeout_seconds
            ):
                if await self.fail_pull_job(job_id, "pull_start_timeout"):
                    expired.append(job_id)
        if expired:
            await self.store.audit(
                "job.expired",
                actor="coordinator",
                subject=",".join(expired[:20]),
                detail={"count": len(expired), "ttl_seconds": JOB_TTL_SECONDS},
            )
        return expired

    def _split(self) -> Split:
        return Split(
            compute_pct=self.settings.compute_share_pct,
            seeder_pct=self.settings.seeder_share_pct,
            platform_pct=self.settings.platform_share_pct,
        )

    @staticmethod
    def _candidate(node: NodeRecord, *, now: int) -> WorkerCandidate:
        """Map a stored node to a placement candidate.

        Health is **server-derived** (C2/P2): a heartbeat the coordinator
        received within the timeout, not the ``relay_reachable`` value the
        worker put in that heartbeat. A worker cannot make itself schedulable
        or unschedulable by claiming a relay fact the coordinator never
        verified; ``Nodes.healthy`` remains in the table for operators and old
        rows, but it is not an input here. Pull nodes add a separate readiness
        bit (the current park key), checked at selection and again at claim.
        """
        healthy = (
            node.last_heartbeat is not None
            and now - int(node.last_heartbeat) <= HEARTBEAT_TIMEOUT_SECONDS
        )
        return WorkerCandidate(
            node_id=node.node_id,
            owner_id=node.owner_id or "",
            node_type=NodeType(node.node_type),
            models=frozenset(node.models),
            vram_gb=node.vram_gb,
            region=node.region,
            price_micro_per_mtok=node.price_micro_per_mtok,
            reputation=node.reputation,
            load=node.load,
            latency_ms_p95=node.latency_ms_p95,
            healthy=healthy,
            suspended=node.suspended,
            confidentiality=Confidentiality(node.confidentiality),
            attestation_expires_at=node.attestation_expires_at,
            attestation_verdict=node.attestation_verdict,
            endpoint=node.endpoint,
            transport=node.transport,
            dispatch_ms_p95=None,
        )

    # ── node registry ──────────────────────────────────────────────────────

    async def register_node(
        self, auth: AuthContext, envelope: SignedEnvelope
    ) -> NodeRegistrationResponse:
        self.require_scope(auth, "worker")
        # Typed, bounded and strict, before the signature check and before any
        # store access: a hostile payload must be a 422, never a 500 and never a
        # side effect. See docs/tcdn-ai/SECURITY.md §"signed payloads".
        payload = parse_signed_payload(WorkerRegistrationPayload, envelope)
        self._verify_self_signed(
            envelope, NODE_REGISTER_DOMAIN, payload.identity_public_key
        )
        node_id = (
            "node_"
            + hashlib.sha256(payload.identity_public_key.encode("utf-8")).hexdigest()[
                :24
            ]
        )
        # Read the previous registration first: the node id is derived from the
        # identity key, so a re-registration updates the same row, and a
        # transport change is exactly the event an operator must be able to see
        # afterwards. The signature covers this field like every other.
        existing = await self.store.get_node(node_id)
        node = NodeRecord(
            node_id=node_id,
            owner_id=auth.account_id,
            identity_public_key=payload.identity_public_key,
            identity_key_id=crypto.key_id_for(payload.identity_public_key),
            session_public_key=payload.session_public_key,
            node_type=payload.node_type.value,
            models=payload.models,
            gpu_model=payload.gpu_model,
            vram_gb=payload.vram_gb,
            region=payload.region,
            price_micro_per_mtok=payload.price_micro_per_mtok,
            confidentiality=payload.confidentiality.value,
            software_version=payload.software_version,
            endpoint=payload.endpoint,
            transport=payload.transport,
        )
        await self.store.register_node(node)
        if existing is not None and existing.transport != node.transport:
            await self.store.audit(
                "node.transport_changed",
                actor=auth.account_id,
                subject=node_id,
                detail={"from": existing.transport, "to": node.transport},
            )
        await self.store.audit(
            "node.registered",
            actor=auth.account_id,
            subject=node_id,
            detail={
                "confidentiality": node.confidentiality,
                "models": payload.models,
                "transport": node.transport,
            },
        )
        # C8/V2b: a newly registered node is canaried at registration, before
        # its first customer job, when ground truth exists for one of its
        # models. Best effort: an empty registry (the normal case until the
        # operator runs scripts/canary_register.py) schedules nothing, and a
        # failure here must never fail a registration.
        try:
            await self.schedule_canary(node_id, reason="registration")
        except Exception:
            logger.warning("registration canary for %s could not be scheduled", node_id)
        return NodeRegistrationResponse(
            node_id=node_id,
            identity_key_id=node.identity_key_id,
            session_key_id=crypto.key_id_for(payload.session_public_key),
            confidentiality=payload.confidentiality,
            confidentiality_notice=CONFIDENTIALITY_NOTICES[
                payload.confidentiality.value
            ],
            attestation_required=payload.confidentiality
            is Confidentiality.ATTESTED_TEE,
            registered_at=int(self.clock()),
        )

    async def heartbeat(self, envelope: SignedEnvelope) -> dict:
        # First statement on purpose. `HeartbeatPayload(**envelope.payload)` used
        # to raise pydantic's ValidationError (not an AIError) straight out of the
        # handler: a 500 on a signature-only route, 156 of them in the ZAP run.
        payload = parse_signed_payload(HeartbeatPayload, envelope)
        node = await self.store.get_node(payload.node_id)
        if node is None:
            raise NotFoundError("unknown node")
        self._verify_self_signed(envelope, HEARTBEAT_DOMAIN, node.identity_public_key)
        load = min(
            1.0, payload.queue_depth / max(1, self.settings.max_worker_concurrency)
        )
        # ``relay_reachable`` is accepted for compatibility and deliberately
        # ignored: it is a client claim, and health is derived by the
        # coordinator from heartbeat age (see _candidate). The stored column is
        # kept true so old readers see a stable value rather than a worker's
        # self-report.
        await self.store.update_node_heartbeat(
            node.node_id,
            load=load,
            healthy=True,
            at=int(self.clock()),
            endpoint="",
        )
        return {"node_id": node.node_id, "acknowledged_at": int(self.clock())}

    # ── pull transport (C3) ──────────────────────────────────────────────

    async def authorize_pull(
        self, auth: AuthContext, envelope: SignedEnvelope
    ) -> tuple[PullRequestPayload, NodeRecord]:
        """Worker key **and** signature over tcdn-ai/pull/v1, then spend a nonce.

        Order is deliberate: a leaked API key alone reaches the node lookup and
        the owner check, never a park; a signature from another node's key is
        refused by the key id; the nonce is spent only after both, so an
        unauthenticated caller cannot burn a legitimate nonce.
        """
        self.require_scope(auth, "worker")
        payload = parse_signed_payload(PullRequestPayload, envelope)
        node = await self.store.get_node(payload.node_id)
        if node is None:
            raise NotFoundError("unknown node")
        if not node.owner_id or node.owner_id != auth.account_id:
            raise AuthorizationError("node belongs to a different account")
        self._verify_self_signed(envelope, PULL_DOMAIN, node.identity_public_key)
        now = int(self.clock())
        if abs(now - int(payload.sent_at)) > self.settings.pull_clock_skew_seconds:
            raise ValidationError(
                "pull request is outside the allowed clock skew",
                code="stale_pull_request",
            )
        if payload.wait_seconds > self.settings.pull_wait_max_seconds:
            raise ValidationError(
                "wait_seconds exceeds this deployment's maximum",
                code="invalid_wait",
                details={"limit": self.settings.pull_wait_max_seconds},
            )
        if self.pull is None:
            raise UnavailableError(
                "pull transport is not configured on this coordinator",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            )
        if not await self.pull.consume_nonce(payload.node_id, payload.park_nonce):
            raise ConflictError(
                "this park nonce was already used", code="pull_nonce_replayed"
            )
        return payload, node

    @staticmethod
    def _verification_claim_node(record: VerificationRecord, job_id: str) -> str:
        """The node a verification id was handed to, whichever run it is."""
        if job_id == record.tertiary_job_id:
            return str(record.tertiary_node_id or "")
        return str(record.verification_node_id or "")

    @staticmethod
    def _claim_is_live(target: ClaimTarget, node_id: str) -> bool:
        """Is this a live verification run or canary handed to ``node_id``?

        A verification run has no job row (never billed, never settles), so the
        start-ack and frame upload cannot lean on ``ai_jobs``. The verification
        record plus the node it was assigned to is the authority; requiring a
        job row made every pull-transport sample 404 at pull-start, which the
        S-c soak measured as zero completed comparisons.
        """
        if target.node_id != node_id:
            return False
        if target.kind == "verification":
            return target.status in {"dispatched", "third_dispatched"}
        if target.kind == "canary":
            # K1: a canary has no verification row either. Its start-ack must
            # pass the same proof as any other handoff, or the worker's frames
            # are refused and the canary can never produce evidence.
            return target.status in {"scheduled", "dispatched"}
        return False

    async def claim_pull_job(
        self,
        node_id: str,
        job_id: str,
        sealed: dict[str, Any],
        *,
        verification: bool = False,
    ) -> bool:
        """DB claim first, then enqueue on the queue the current park reads.

        The dispatch marker is set before the sealed envelope can reach Redis,
        so the existing abandon path already refuses this job (K2). If the
        enqueue fails the job fails **early**: the hold is released, the job is
        terminal, and no second worker is ever offered it.

        A verification run has no job row — no hold, never billed, never
        settles — so it is claimed against its verification record instead, and
        never sets a dispatch marker or starts a start-watch task. What the
        worker receives is the same sealed envelope either way.
        """
        if self.pull is None:
            raise UnavailableError(
                "pull transport is not configured on this coordinator",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            )
        job: JobRecord | None = None
        reservation: tuple[str, str] | None = None
        canary_run: CanaryRunRecord | None = None
        if verification:
            record = await self.store.get_verification_by_shadow(job_id)
            if record is None:
                # C8/V2b: a canary rides the verification transport but has no
                # verification row, so the claim must accept the canary run it
                # was issued from. Without this branch every canary dispatch
                # failed as ``canary_transport_failed`` and no canary could
                # ever produce evidence.
                canary_run = await self.store.get_canary_run(job_id)
                if (
                    canary_run is None
                    or canary_run.status not in {"scheduled", "dispatched"}
                    or canary_run.node_id != node_id
                ):
                    return False
                # K1: the schedule took the park slot; the claim must be for
                # that reservation, exactly as a customer claim is.
                reservation = await self.pull.park_reservation(node_id)
                if reservation is None or reservation[0] != job_id:
                    return False
            elif (
                record.status not in {"dispatched", "third_dispatched"}
                or self._verification_claim_node(record, job_id) != node_id
            ):
                return False
        else:
            job = await self.store.get_job(job_id)
            if job is None or job.status != JobStatus.PLACED.value:
                return False
            if job.node_id != node_id:
                return False
            if job.dispatched_at is not None:
                return False
            # The placement took this worker's slot for this job; without the
            # reservation the job was never placed on it (C7/B3). Two jobs can
            # therefore never be handed to one parked worker.
            reservation = await self.pull.park_reservation(node_id)
            if reservation is None:
                reason = "reservation_missing"
            elif reservation[0] != job_id:
                reason = "reserved_by_other"
            else:
                reason = ""
            if reason:
                await self.store.audit(
                    "pull.claim_miss",
                    actor="coordinator",
                    subject=job_id,
                    detail={"reason": reason, "node_id": node_id},
                )
                # This job will never be delivered to that worker, so fail it
                # here instead of leaving it placed for the start watchdog: the
                # watchdog would fire 30 s later and strike a node that never
                # received it (C7/B3, measured at 50 clients).
                await self.fail_pull_job(job_id, f"pull_claim_miss_{reason}")
                return False
        node = await self.store.get_node(node_id)
        if node is None or node.transport != "pull":
            return False
        try:
            park = await self.pull.current_park(node_id, raise_on_error=True)
        except UnavailableError:
            # The store died before the DB claim, so nothing was dispatched.
            # Fail the job now rather than leaving its hold to the 900 s sweep.
            await self.fail_pull_job(job_id, "pull_store_unavailable")
            raise
        if park is None:
            # The park expired or was replaced between selection and claim.
            # Re-read once, then give up: never dispatch into a dead queue.
            self.pull.metrics.record_claim_miss()
            await self.store.audit(
                "pull.claim_miss",
                actor="coordinator",
                subject=job_id,
                detail={"reason": "park_ended", "node_id": node_id},
            )
            # The park ended before the worker claimed it: a lifetime race, not
            # a worker fault, so no start-window strike (C7/B3).
            await self.fail_pull_job(job_id, "pull_claim_miss_park_ended")
            return False
        if verification and canary_run is None and node.transport == "pull":
            # C9/L1: a sample is handed over only against the slot its own
            # scheduling held. Without that check a verification could be
            # pushed into a park another job reserved.
            held = await self.pull.park_reservation(node_id)
            if held is None or held[0] != job_id:
                self.pull.metrics.record_claim_miss()
                await self.store.audit(
                    "pull.claim_miss",
                    actor="coordinator",
                    subject=job_id,
                    detail={
                        "reason": "verification_reservation_missing",
                        "node_id": node_id,
                    },
                )
                return False
            reservation = held
        if reservation is not None and str(park.get("park_id") or "") != reservation[1]:
            # The node re-parked after this job reserved its previous park, so
            # the queue this job would push to no longer exists.
            self.pull.metrics.record_claim_miss()
            await self.store.audit(
                "pull.claim_miss",
                actor="coordinator",
                subject=job_id,
                detail={"reason": "park_replaced", "node_id": node_id},
            )
            await self.fail_pull_job(job_id, "pull_claim_miss_park_replaced")
            return False
        if not verification and not await self.store.mark_dispatched(
            job_id, int(self.clock())
        ):
            return False
        # The proof the worker presents in its start-ack and frame upload. It is
        # random per handoff, so a stale id from an earlier job is useless.
        claim_id = secrets.token_hex(16)
        try:
            pushed = await self.pull.push(park, job_id, sealed, claim_id)
        except Exception:
            if not verification:
                await self.fail_pull_job(job_id, "pull_handoff_failed")
            raise
        if not pushed:
            # The park ended between the key read and the enqueue: the job was
            # never offered to anyone, so it fails early and its hold is free.
            if canary_run is not None:
                await self.pull.release_park_reservation(job_id)
            elif not verification:
                await self.fail_pull_job(job_id, "pull_park_ended")
            return False
        if canary_run is not None:
            # The handoff is on the wire; the run is no longer claimable and a
            # missing receipt is a transport failure, not a pass. Give the
            # slot back now: a canary is one execution, like a job.
            await self.store.update_canary_run(job_id, status="dispatched")
            await self.pull.release_park_reservation(job_id)
            return True
        if verification:
            # Nothing to watch: a verification id has no job row to fail. The
            # worker holds the handoff, so the slot is no longer ours (C9/L1).
            if canary_run is None:
                await self.pull.release_park_reservation(job_id)
            return True
        # The handoff is delivered: the park the reservation named has been
        # consumed by this worker, so the slot is no longer "held for this
        # job". Releasing here (rather than only at the job's end) removes
        # every way a settled, failed or abandoned job could strand a worker
        # for the reservation TTL (C7/B3).
        await self.pull.release_park_reservation(job_id)
        task = spawn_background(self._watch_pull_start(job_id))
        self._pull_watch_tasks.add(task)
        task.add_done_callback(self._pull_watch_tasks.discard)
        return True

    async def mark_pull_started(self, job_id: str, claim_id: str) -> bool:
        """Record start for a handoff the caller proved it owns (G3)."""
        if self.pull is None:
            return False
        return await self.pull.mark_started(job_id, claim_id=claim_id) is not None

    async def _verified_pull_claim(
        self, auth: AuthContext, envelope: SignedEnvelope, job_id: str
    ) -> tuple[PullStartPayload, Any]:
        """Verify worker key, node signature over the claim, and the claim id.

        Order: scope, payload shape, node/owner, signature, then the claim
        record. A leaked API key alone never reaches the claim; a signature from
        another node is refused on the key id; only the node that received this
        exact handoff can present its random ``claim_id``.
        """
        self.require_scope(auth, "worker")
        payload = parse_signed_payload(PullStartPayload, envelope)
        if payload.job_id != job_id:
            raise ValidationError(
                "pull proof does not match the path job", code="job_mismatch"
            )
        node = await self.store.get_node(payload.node_id)
        if node is None:
            raise NotFoundError("unknown node")
        if not node.owner_id or node.owner_id != auth.account_id:
            raise AuthorizationError("node belongs to a different account")
        self._verify_self_signed(envelope, PULL_START_DOMAIN, node.identity_public_key)
        if self.pull is None:
            raise UnavailableError(
                "pull transport is not configured on this coordinator",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            )
        target = await self.store.resolve_claim_target(job_id)
        if target is None or (
            target.kind != "job" and not self._claim_is_live(target, payload.node_id)
        ):
            raise NotFoundError("unknown job")
        if target.kind == "job" and target.node_id != payload.node_id:
            raise AuthorizationError(
                "this job was not assigned to that node", code="claim_node_mismatch"
            )
        claim = await self.pull.claim_record(job_id)
        if claim is None:
            # An early failure forgets the claim, so a proof presented after it
            # must read as "this job is over", not "try again with a new id".
            if target.kind == "job" and target.status in {
                JobStatus.FAILED.value,
                JobStatus.EXPIRED.value,
                JobStatus.SETTLED.value,
            }:
                raise ReceiptError("job is no longer startable", code="job_failed")
            raise ConflictError("the pull claim has expired", code="pull_claim_expired")
        if (
            str(claim.get("node_id") or "") != payload.node_id
            or str(claim.get("claim_id") or "") != payload.claim_id
        ):
            raise AuthorizationError(
                "claim proof does not match this handoff", code="bad_claim_proof"
            )
        return payload, target

    async def ack_pull_started(
        self, auth: AuthContext, job_id: str, envelope: SignedEnvelope
    ) -> dict[str, Any]:
        """The worker has the job and is about to execute it (G3).

        Idempotent for the same proof (a retried ack is a no-op), refused for a
        terminal job: an ack after an early failure cannot resurrect it.
        """
        payload, target = await self._verified_pull_claim(auth, envelope, job_id)
        if target.kind == "job" and target.status in {
            JobStatus.FAILED.value,
            JobStatus.EXPIRED.value,
            JobStatus.SETTLED.value,
        }:
            raise ReceiptError("job is no longer startable", code="job_failed")
        already_started = await self.pull.started(job_id)
        accepted = await self.mark_pull_started(job_id, payload.claim_id)
        if not accepted:
            raise ConflictError(
                "the pull claim changed before the start could be recorded",
                code="pull_claim_expired",
            )
        return {
            "job_id": job_id,
            "acknowledged_at": int(self.clock()),
            "claim_id": payload.claim_id,
            "already_started": already_started,
        }

    async def authorize_pull_upload(
        self,
        auth: AuthContext,
        job_id: str,
        *,
        node_id: str,
        claim_id: str,
        sent_at: int,
        signature: str,
    ) -> JobRecord | None:
        """Header-based claim proof for a streaming frame upload (F1).

        The body is the frame stream, so the proof travels in headers and signs
        the same ``{node_id, job_id, claim_id, sent_at}`` document as the
        start-ack. The job must be dispatched and already started by this node.
        """
        self.require_scope(auth, "worker")
        now = int(self.clock())
        if abs(now - int(sent_at)) > self.settings.pull_clock_skew_seconds:
            raise ValidationError(
                "pull upload proof is outside the allowed clock skew",
                code="stale_pull_request",
            )
        node = await self.store.get_node(node_id)
        if node is None:
            raise NotFoundError("unknown node")
        if not node.owner_id or node.owner_id != auth.account_id:
            raise AuthorizationError("node belongs to a different account")
        payload = {
            "node_id": node_id,
            "job_id": job_id,
            "claim_id": claim_id,
            "sent_at": int(sent_at),
        }
        if not crypto.verify(
            PULL_START_DOMAIN, payload, signature, node.identity_public_key
        ):
            raise AuthorizationError(
                "upload proof signature verification failed", code="bad_signature"
            )
        if self.pull is None or self.pull_frames is None:
            raise UnavailableError(
                "pull transport is not configured on this coordinator",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            )
        target = await self.store.resolve_claim_target(job_id)
        if target is None or (
            target.kind != "job" and not self._claim_is_live(target, node_id)
        ):
            raise NotFoundError("unknown job")
        if target.kind == "job" and target.node_id != node_id:
            raise AuthorizationError(
                "this job was not assigned to that node", code="claim_node_mismatch"
            )
        if target.kind == "job" and target.status in {
            JobStatus.FAILED.value,
            JobStatus.EXPIRED.value,
            JobStatus.SETTLED.value,
        }:
            raise ReceiptError("job is no longer uploadable", code="job_failed")
        claim = await self.pull.claim_record(job_id)
        if claim is None:
            raise ConflictError("the pull claim has expired", code="pull_claim_expired")
        if (
            str(claim.get("node_id") or "") != node_id
            or str(claim.get("claim_id") or "") != claim_id
        ):
            raise AuthorizationError(
                "claim proof does not match this handoff", code="bad_claim_proof"
            )
        if not await self.pull.started(job_id):
            # F1: an upload before the start-ack is indistinguishable from an
            # upload for a handoff the node never received.
            raise ConflictError(
                "pull job has not been started", code="pull_not_started"
            )
        # Nothing reads the record: the proof only authorizes the stream, and
        # re-reading the job here would make a customer upload cost one round
        # trip more than a verification's -- the same tell, one route over.
        return None

    async def fail_pull_from_node(
        self, auth: AuthContext, job_id: str, envelope: SignedEnvelope
    ) -> dict[str, Any]:
        """The node that owns the claim reports it cannot run the job.

        Same proof as the start-ack, so one operator cannot fail another's job.
        """
        _payload, job = await self._verified_pull_claim(auth, envelope, job_id)
        if job.status in {
            JobStatus.FAILED.value,
            JobStatus.EXPIRED.value,
            JobStatus.SETTLED.value,
        }:
            raise ReceiptError("job is no longer fail-able", code="job_failed")
        failed = await self.fail_pull_job(job_id, "pull_worker_failed")
        if not failed:
            # A dispatched job is not "placed" any more, so the early-fail path
            # refuses it; the worker still says it will not run it, so its slot
            # must be free now (C7/B3). The job itself is left to the watchdog
            # and the sweep, which is what billing already does.
            if self.pull is not None:
                await self.pull.release_park_reservation(job_id)
            raise ConflictError(
                "the job could not be failed from its current state",
                code="job_not_failable",
            )
        return {"job_id": job_id, "failed": True}

    async def _watch_pull_start(self, job_id: str) -> None:
        await asyncio.sleep(self.settings.pull_start_timeout_seconds)
        if self.pull is None:
            return
        if await self.pull.started(job_id):
            return
        await self.fail_pull_job(job_id, "pull_start_timeout")

    async def fail_pull_job(self, job_id: str, reason: str) -> bool:
        """Terminal early failure for a claimed pull job that never started.

        Mirrors the push path's billing rule: a completion that never arrived is
        never billed. Unlike the push path, the hold is released immediately
        instead of at the 900 s sweep, because a pull handoff has a short,
        explicit start window.
        """
        job = await self.store.get_job(job_id)
        if job is None or job.status != JobStatus.PLACED.value:
            if self.pull is not None:
                # It is already terminal somewhere else; the slot is still
                # this job's until it is given back, and the call is idempotent.
                await self.pull.release_park_reservation(job_id)
            return False
        if self.pull is not None:
            await self.pull.release_park_reservation(job_id)
        await self.store.release_hold(job_id)
        await self.store.mark_job(job_id, status=JobStatus.FAILED.value)
        await self.store.audit(
            "pull.early_fail",
            actor="coordinator",
            subject=job_id,
            detail={"reason": reason, "node_id": job.node_id},
        )
        if reason == "pull_start_timeout" and job.node_id:
            # Before forget(): the proof (delivery marker + claim record) is
            # what decides the strike, and forget() deletes the claim record.
            await self._strike_delivered_start_timeout(job)
        if self.pull is not None:
            self.pull.metrics.record_early_fail()
            await self.pull.forget(job_id)
        logger.warning("pull job %s failed early (%s)", job_id, reason)
        return True

    async def _strike_delivered_start_timeout(self, job: JobRecord) -> int:
        """Strike a start-window miss only when the worker proved it took the job.

        C8/W2: a start timeout has several causes that are not the worker's --
        a park that expired between selection and handoff, a reservation race, a
        coordinator restart. A strike now requires *delivery* (the worker's park
        popped this exact handoff) and the claim record agreeing on node and
        claim id. Anything weaker is audited and never counts, so a coordinator
        race cannot back a node off, let alone suspend it.
        """
        if self.pull is None:
            return 0
        delivery = await self.pull.delivery(job.job_id)
        claim = await self.pull.claim_record(job.job_id)
        proven = bool(
            delivery
            and claim
            and delivery.get("node_id") == job.node_id
            and claim.get("node_id") == job.node_id
            and delivery.get("claim_id") == claim.get("claim_id")
        )
        await self.store.audit(
            "pull.start_timeout_strike" if proven else "pull.start_timeout_no_strike",
            actor="coordinator",
            subject=job.job_id,
            detail={
                "node_id": job.node_id,
                "delivered": delivery is not None,
                "claim_known": claim is not None,
            },
        )
        if not proven:
            return 0
        return await self._record_pull_strike(job.node_id)

    async def _record_pull_strike(self, node_id: str) -> int:
        """Back off a pull node that keeps missing the start window (G4).

        Reuses the existing suspension machinery: ``store.penalize_node(...
        suspend=True)`` sets the persisted ``suspended`` flag that placement
        and the admin health counts already honour, so a suspended pull node is
        reported exactly like a suspended push node and needs an operator to
        clear. Below the threshold the suppression is a Redis backoff key, so
        it applies across replicas and expires without a restart.
        """
        if self.pull is None:
            return 0
        strikes = await self.pull.register_strike(node_id)
        if strikes <= 0:
            return 0
        threshold = self.settings.pull_strike_suspend_threshold
        if strikes >= threshold:
            await self.store.penalize_node(node_id, reputation_delta=-10, suspend=True)
            await self.store.audit(
                "pull.node_suspended",
                actor="coordinator",
                subject=node_id,
                detail={"strikes": strikes},
            )
            logger.warning(
                "pull node %s suspended after %d start-window failures",
                node_id,
                strikes,
            )
            return strikes
        delay = min(
            self.settings.pull_strike_backoff_base_seconds * (2 ** (strikes - 1)),
            self.settings.pull_strike_backoff_max_seconds,
        )
        await self.pull.begin_backoff(node_id, delay)
        await self.store.audit(
            "pull.backoff",
            actor="coordinator",
            subject=node_id,
            detail={"strikes": strikes, "backoff_seconds": int(delay)},
        )
        return strikes

    async def attest(self, auth: AuthContext, envelope: SignedEnvelope) -> dict:
        self.require_scope(auth, "worker")
        evidence = parse_signed_payload(AttestationEvidencePayload, envelope)
        node = await self.store.get_node(evidence.node_id)
        if node is None:
            raise NotFoundError("unknown node")
        if node.owner_id and node.owner_id != auth.account_id:
            raise AuthorizationError("node belongs to a different account")
        self._verify_self_signed(
            envelope, ATTESTATION_EVIDENCE_DOMAIN, node.identity_public_key
        )
        expected_hash = crypto.sha256_hex(crypto.b64d(node.session_public_key))
        if not crypto.constant_time_eq(expected_hash, evidence.session_key_sha256):
            raise AuthorizationError(
                "attestation is not bound to this node's current session key",
                code="key_binding_mismatch",
            )
        verdict, document = self.attestation.attest(evidence)
        await self.store.save_attestation(
            node.node_id,
            platform=verdict.platform.value,
            status=verdict.status,
            verifier=verdict.verifier,
            session_key_sha256=verdict.session_key_sha256,
            evidence_hash=crypto.sha256_hex(evidence.report_b64.encode("utf-8")),
            verdict_hash=hashlib.sha256(crypto.canonical_json(document)).hexdigest(),
            issued_at=verdict.issued_at,
            expires_at=verdict.expires_at,
        )
        await self.store.audit(
            "node.attested",
            actor=auth.account_id,
            subject=node.node_id,
            detail={"status": verdict.status, "verifier": verdict.verifier},
        )
        return document

    def _verify_self_signed(
        self, envelope: SignedEnvelope, domain: str, public_key: str
    ) -> None:
        expected_key_id = crypto.key_id_for(public_key)
        if not crypto.constant_time_eq(envelope.key_id, expected_key_id):
            raise AuthorizationError("signing key id does not match the node key")
        if not crypto.verify(domain, envelope.payload, envelope.sig, public_key):
            raise AuthorizationError(
                "request signature verification failed", code="bad_signature"
            )

    # ── receipts and settlement ────────────────────────────────────────────

    async def submit_receipt(
        self, envelope: SignedEnvelope
    ) -> SettlementResponse | VerificationReceiptResponse | dict[str, Any]:
        payload = envelope.payload
        node_id = payload.get("node_id")
        if not isinstance(node_id, str):
            raise ReceiptError("receipt is missing node_id")
        node = await self.store.get_node(node_id)
        if node is None:
            raise ReceiptError("receipt is from an unknown node", code="unknown_node")
        if not crypto.constant_time_eq(envelope.key_id, node.identity_key_id):
            raise ReceiptError("receipt key id does not match the node identity key")
        # The domain is fixed by the wire format, never taken from the request.
        if not crypto.verify(
            RECEIPT_DOMAIN, payload, envelope.sig, node.identity_public_key
        ):
            raise ReceiptError(
                "receipt signature verification failed", code="bad_signature"
            )
        document = {
            "key_id": envelope.key_id,
            "alg": envelope.alg,
            "domain": RECEIPT_DOMAIN,
            "payload": payload,
            "sig": envelope.sig,
        }

        job_id = payload.get("job_id")
        if not isinstance(job_id, str):
            raise ReceiptError("receipt is missing job_id")
        job = await self.store.get_job(job_id)
        if job is None:
            # A verification run's receipt arrives on this route too: the wire
            # must not tell the run apart from a customer job (C9/X4), so the
            # coordinator, not the worker, decides which ledger it belongs to.
            # A shadow id has no ``ai_jobs`` row, only a verification record.
            if await self.store.get_verification_by_shadow(job_id) is not None:
                # Build the response from the model's own fields. The
                # reconciliation dict also carries diagnostics (``executions``,
                # ``detail``) for the audit log, and the model is strict: a
                # direct ``**result`` turned every comparison that needed more
                # owners into a 500 with no stable code (C10/S-a: 52 of 52
                # verification receipts). ``reason`` is the model's one
                # free-text field, so the diagnostic goes there instead.
                result = await self.submit_verification_receipt(envelope)
                return VerificationReceiptResponse(
                    status=str(result.get("status") or "unknown"),
                    outcome=result.get("outcome"),
                    faulty_nodes=list(result.get("faulty_nodes") or []),
                    payout_micro=int(result.get("payout_micro") or 0),
                    reason=result.get("reason") or result.get("detail"),
                )
            # A known-answer probe is a run on this transport too, with no
            # customer row either -- the source of the C10/Z2 soak's remaining
            # 7 `404 unknown_job` lines. It is acknowledged but *not* consumed
            # here: the canary's verdict can schedule a re-probe with the
            # plaintext, which only the gateway holding this run's stream can
            # dispatch. The frame path is authoritative for it, exactly as it
            # is for a verification run that arrives over the same wire.
            canary_run = await self.store.get_canary_run(job_id)
            if canary_run is not None:
                # A run id is not a capability. The signature check above only
                # proves *a* registered node sent this; the run belongs to the
                # node it was scheduled on, and a foreign acknowledgement would
                # mark it consumed so the real node's delivery is reported as a
                # replay and its answer never reaches the frame path.
                if canary_run.node_id != node.node_id:
                    raise ReceiptError(
                        "canary receipt is from a node that was not assigned this run",
                        code="receipt_node_mismatch",
                    )
                # Acknowledge the first delivery and mark the run so the same
                # receipt arriving a second time (worker HTTP post + gateway
                # frame read) is reported as a replay instead of being
                # processed twice. The run's output hash stays untouched here,
                # so the frame path remains authoritative for the verdict.
                if canary_run.reason == "http_acknowledged":
                    return {
                        "status": "replay",
                        "recorded": canary_run.status,
                        "node_id": canary_run.node_id,
                    }
                await self.store.update_canary_run(job_id, reason="http_acknowledged")
                return {"status": "accepted", "deferred": "frame_stream"}
            raise NotFoundError("unknown job")
        await self._note_undispatched_verification(job_id)
        if job.status == "settled":
            await self._reconcile_verification(job_id)
            return self._settlement_response(job, "already settled")
        if job.status in {"failed", "expired"}:
            # Terminal before any receipt: a pull handoff that failed early (or
            # a job the sweep expired) must never settle on a late receipt.
            raise ReceiptError("job is no longer settleable", code="job_failed")
        if job.node_id != node.node_id:
            raise ReceiptError(
                "receipt is from a node that was not assigned this job",
                code="receipt_node_mismatch",
            )
        if int(self.clock()) > job.created_at + JOB_TTL_SECONDS:
            # Terminal state must also free the reservation, or the customer's
            # credits stay locked with no job left that could ever settle.
            await self.store.mark_job(job_id, status="expired")
            await self.store.release_hold(job_id)
            raise ReceiptError("job has expired", code="job_expired")

        receipt = verify_receipt(
            document,
            worker_public_key=node.identity_public_key,
            job=JobContext(
                job_id=job.job_id,
                account_id=job.account_id,
                node_id=job.node_id,
                model=job.model,
                manifest_hash=job.manifest_hash,
                max_tokens=job.max_tokens,
            ),
        )
        existing = await self.store.get_receipt(job_id)
        if existing is not None:
            # Idempotent retry of the same signed receipt.
            if crypto.sha256_hex(crypto.canonical_json(existing)) != crypto.sha256_hex(
                crypto.canonical_json(document)
            ):
                raise ConflictError("a different receipt already exists for this job")
        else:
            await self.store.save_receipt(job_id, "worker", node.node_id, document)
        job.receipt = document
        return await self._reconcile_and_settle(job, receipt)

    async def submit_ack(
        self, auth: AuthContext, job_id: str, ack_payload: AckPayload
    ) -> SettlementResponse:
        job = await self.store.get_job(job_id)
        if job is None:
            raise NotFoundError("unknown job")
        if job.account_id != auth.account_id:
            # Object-level authorisation: another account's job is a 404, not a 403,
            # so job ids cannot be probed.
            raise NotFoundError("unknown job")
        if ack_payload.job_id != job_id:
            raise ValidationError("ack does not match the job", code="ack_mismatch")
        existing = await self.store.get_ack(job_id)
        if existing is None:
            await self.store.save_receipt(
                job_id, "client", job.node_id, ack_payload.model_dump(mode="json")
            )
        elif existing != ack_payload.model_dump(mode="json"):
            raise ConflictError("a different ack already exists for this job")
        receipt_doc = job.receipt or await self.store.get_receipt(job_id)
        receipt = (
            ReceiptPayload(**receipt_doc["payload"])
            if receipt_doc is not None
            else None
        )
        if job.status == "settled":
            # The normal order: the receipt already billed the job before the
            # ack arrived. The charge stands, but a contested ack is still
            # recorded — the operator reviewing the charge needs to know the
            # payer disputed the output, and the payer cannot retract the charge
            # by acking late (or not at all).
            review = await self._record_ack_mismatch(job, receipt, ack_payload)
            if review:
                return self._settlement_response(
                    job, f"already settled; ack flagged for review: {review}"
                )
            return self._settlement_response(job, "already settled")
        return await self._reconcile_and_settle(job, receipt)

    async def submit_gateway_measurement(
        self, job_id: str, measurement: GatewayMeasurement
    ) -> SettlementResponse:
        """Record the gateway's own measurement of a completion and settle it.

        Internal to the coordinator: there is **no route** for this, so the
        measurement is never client-supplied. It is written by ``Gateway.finalize``
        in gateway mode, at the moment the completion is handed to the customer,
        and it is what makes billing authoritative — the gateway counted the
        prompt it encrypted and the tokens it decrypted, so a receipt that bills
        above that count can be disproved rather than believed.
        """
        job = await self.store.get_job(job_id)
        if job is None:
            raise NotFoundError("unknown job")
        if measurement.job_id != job_id:
            raise ValidationError(
                "gateway measurement does not match the job",
                code="measurement_mismatch",
            )
        body = measurement.model_dump(mode="json")
        existing = await self.store.get_gateway_measurement(job_id)
        if existing is not None:
            if existing != body:
                raise ConflictError(
                    "a different gateway measurement already exists for this job"
                )
        else:
            await self.store.save_receipt(job_id, "gateway", job.node_id, body)
        await self.store.audit(
            "job.gateway_measured",
            subject=job_id,
            detail={
                "prompt_tokens": measurement.prompt_tokens,
                "completion_tokens": measurement.completion_tokens,
                "token_frames": measurement.token_frames,
            },
        )

        receipt_doc = job.receipt or await self.store.get_receipt(job_id)
        receipt = (
            ReceiptPayload(**receipt_doc["payload"])
            if receipt_doc is not None
            else None
        )
        if receipt is None:
            # The worker has not reported yet. The measurement is stored either
            # way, so the receipt path settles with it when it arrives — the
            # customer never has to wait for settlement.
            return self._settlement_response(
                job, "measured; awaiting the worker receipt"
            )
        if job.status == "settled":
            if job.via_gateway and measurement.completion_tokens != job.output_tokens:
                # The receipt settled before this count existed (the bounded
                # window closed, or a gateway held its measurement until the
                # handoff finished). The charge is not rewritten — money moves
                # only through a refund — but an operator must see that the
                # billed output and the measured output disagree.
                await self.store.flag_job_for_review(
                    job.job_id, "gateway_measured_after_settlement"
                )
                await self.store.audit(
                    "job.billing_review",
                    subject=job.job_id,
                    detail={
                        "reason": "gateway_measured_after_settlement",
                        "charged_output_tokens": job.output_tokens,
                        "gateway_measured_output_tokens": measurement.completion_tokens,
                    },
                )
            return self._settlement_response(job, "already settled")
        try:
            return await self._reconcile_and_settle(job, receipt)
        except TimeoutError:
            # C12/Z1: the measurement path runs inside the customer's request, so
            # it shares that request's single pool-wait budget. On a saturated
            # host the budget is spent before settlement (measured: 38 jobs in
            # C11 S-b): the measurement is durable, but the job stayed `placed`
            # until the start watchdog failed it as pull_start_timeout and
            # struck an honest worker into backoff and suspension. Hand the
            # settlement to a task with its own budget (spawn_background), so
            # the customer's response is still answered and the job settles on
            # the measurement that was just saved.
            window = float(self.settings.gateway_measurement_wait_seconds)
            logger.warning(
                "gateway measurement saved but settlement lost the pool budget for %s",
                job_id,
            )
            self._settle_unmeasured_after_window(job_id, 0.0)
            return self._deferred_settlement(job, window)

    async def _account_node_billing(
        self, node_id: str | None, *, overclaim: bool, mismatch: bool
    ) -> None:
        """Count a settled job against the node, and hold it for review if it is over.

        The decision is deliberately mechanical and per node (the counters live
        in the node row, shared by every instance): once a node has
        ``node_overclaim_min_samples`` settled jobs and its receipts billed above
        the gateway's own count in more than ``node_overclaim_rate_pct`` of them,
        it is suspended and its pending payouts are held. Suspending is
        reversible by an operator; paying an overclaiming node is not.
        """
        if not node_id:
            return
        try:
            node = await self.store.record_node_billing(
                node_id, overclaim=overclaim, mismatch=mismatch
            )
        except Exception:
            logger.exception("node billing counters failed for %s", node_id)
            return
        if node.payouts_held:
            return
        if node.settled_jobs < self.settings.node_overclaim_min_samples:
            return
        if node.overclaim_rate_pct < self.settings.node_overclaim_rate_pct:
            return
        reason = (
            f"receipts overclaimed the gateway measurement in "
            f"{node.overclaim_rate_pct}% of {node.settled_jobs} settled jobs"
        )
        held = await self.store.hold_node_for_review(node_id, reason)
        await self.store.audit(
            "node.held_for_review",
            subject=node_id,
            detail={
                "reason": reason,
                "settled_jobs": held.settled_jobs,
                "overclaim_events": held.overclaim_events,
                "mismatch_events": held.mismatch_events,
                "threshold_pct": self.settings.node_overclaim_rate_pct,
                "min_samples": self.settings.node_overclaim_min_samples,
                "payouts_held": True,
            },
        )

    async def _record_ack_mismatch(
        self, job: JobRecord, receipt: ReceiptPayload | None, ack: AckPayload
    ) -> str | None:
        """Flag an already-billed job whose ack does not match the receipt.

        Evidence only: nothing is charged again and nothing is refunded here.
        """
        if receipt is None:
            return None
        decision = reconcile(
            receipt, ack, tolerance_pct=self.settings.receipt_token_tolerance_pct
        )
        if decision.status != "disputed":
            return None
        reason = decision.reason or "ack_mismatch"
        if job.dispute_reason == reason:
            return reason
        await self.store.flag_job_for_review(job.job_id, reason)
        await self.store.audit(
            "job.billing_review",
            subject=job.job_id,
            detail={
                "reason": reason,
                "charged_micro": job.total_micro,
                "receipt_output_tokens": receipt.output_tokens,
                "ack_tokens_received": ack.tokens_received,
            },
        )
        job.dispute_reason = reason
        return reason

    def _cost(self, job: JobRecord, input_tokens: int, output_tokens: int) -> int:
        return ceil_div(
            input_tokens * job.input_micro_per_mtok, MICRO_PER_MTOK
        ) + ceil_div(output_tokens * job.output_micro_per_mtok, MICRO_PER_MTOK)

    @staticmethod
    def _deferred_settlement(job: JobRecord, window: float) -> SettlementResponse:
        """Receipt recorded; settlement waits, out of band, for the measurement."""
        return SettlementResponse(
            job_id=job.job_id,
            status=JobStatus.RUNNING,
            billable_input_tokens=0,
            billable_output_tokens=0,
            total_micro=0,
            compute_micro=0,
            seeder_micro=0,
            platform_micro=0,
            reason=(
                "receipt_recorded; awaiting the gateway measurement "
                f"(settles at zero output after {window:g}s without one)"
            ),
        )

    def track_background(self, task: asyncio.Task[None]) -> None:
        """Keep a fire-and-forget task referenced until it finishes.

        The abandoned-measurement write (F1-a) is scheduled from a task that is
        already being cancelled, so nothing awaits it on the normal path. Adding
        it here stops it from being garbage collected mid-await and gives a
        graceful shutdown something to drain.
        """
        self._background_settles.add(task)
        task.add_done_callback(self._background_settles.discard)

    def _settle_unmeasured_after_window(
        self, job_id: str, window: float
    ) -> asyncio.Task[None]:
        """Close the R9 window without holding the request that opened it.

        The wait has to be out of band. A pull worker posts its receipt *inside*
        its frame upload and only then sends the final frame the gateway needs to
        measure, so sleeping in the receipt request would block the very request
        that produces the measurement — and starve the gateway's idle timer into
        failing the job (observed as ten lane failures).

        Any replica may own this task: settlement is idempotent and re-checks the
        job, so the measurement path, the terminal paths and a sweep all win over
        it. A process that dies before the window closes leaves the job to the
        TTL sweep, which releases the hold — still zero billed.
        """
        task = spawn_background(self._settle_unmeasured_later(job_id, window))
        self._background_settles.add(task)
        task.add_done_callback(self._background_settles.discard)
        return task

    async def _wait_for_late_gateway_measurement(self, job_id: str) -> None:
        """R9/Z2b: do not close at zero while a pull frame consumer is active.

        The R9 window is 5 s, but a pull gateway can wait up to its idle
        timeout (60 s in the soak, 30 s default) before the abort path writes
        its F1-a measurement. On S-a job d130834db6174b8485d0f9f24d92c8be the
        deferred close settled at zero 55 s before that measurement landed,
        producing the one ``capped_by_missing_measurement`` job. While the
        frame-consumer progress marker is fresh, wait until that consumer's
        idle deadline (plus a small margin), then close at zero only if no
        measurement arrived. A job with no consumer still closes at the window.
        """
        frames = self.pull_frames
        if frames is None or not self.settings.gateway_billing_authority:
            return
        try:
            age = await frames.consumer_age(job_id)
        except Exception:
            return
        if age is None:
            return
        idle = float(self.settings.pull_gateway_idle_timeout_seconds)
        if idle <= 0 or age >= idle:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (idle - age) + 1.0
        poll = max(0.05, min(0.5, idle / 10.0))
        while True:
            if await self.store.get_gateway_measurement(job_id) is not None:
                return
            current = await self.store.get_job(job_id)
            if current is None or current.status in {"settled", "failed", "expired"}:
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(poll, remaining))

    async def _settle_unmeasured_later(self, job_id: str, window: float) -> None:
        try:
            await asyncio.sleep(window)
            job = await self.store.get_job(job_id)
            if job is None or job.status in {"settled", "failed", "expired"}:
                return
            # C12/Z1: this task is also the durable backstop for a measurement
            # whose own settlement failed (the request's pool budget was spent,
            # or the store blipped). Returning when a measurement exists left
            # the job `placed` for the start watchdog to fail and strike the
            # node. With the window closed, settle from the measurement when one
            # landed, and at zero output when none did; a job the measurement
            # path already settled returned above.
            receipt_doc = job.receipt or await self.store.get_receipt(job_id)
            if receipt_doc is None:
                return
            await self._wait_for_late_gateway_measurement(job_id)
            job = await self.store.get_job(job_id)
            if job is None or job.status in {"settled", "failed", "expired"}:
                return
            await self._reconcile_and_settle(
                job, ReceiptPayload(**receipt_doc["payload"]), allow_wait=False
            )
        except asyncio.CancelledError:  # pragma: no cover - process teardown
            raise
        except Exception:
            # Nothing here may fail a request: the worst case is that the job is
            # left to the sweep, which bills nothing.
            logger.exception("deferred settlement failed for job %s", job_id)

    async def _reconcile_and_settle(
        self,
        job: JobRecord,
        receipt: ReceiptPayload | None,
        *,
        allow_wait: bool = True,
    ) -> SettlementResponse:
        """Bill the job from the WORKER'S SIGNED RECEIPT.

        Billing used to require a matching client ack, which made revenue
        optional for the payer: a client that never acked, or acked a different
        hash (or a different token count), left the job unsettled — and the
        expiry sweep then released the hold, so the completion was free. The
        signed receipt is the only claim anybody in this system can be held to,
        so it is what we bill. The client ack is now evidence for review, never
        a payment trigger: it can flag the job, it cannot cancel the charge.
        """
        ack_doc = await self.store.get_ack(job.job_id)
        ack = AckPayload(**ack_doc) if ack_doc is not None else None
        if receipt is None:
            # Nothing signed to bill yet. The hold stays until the job expires,
            # which is correct: no proof of work, no charge.
            return SettlementResponse(
                job_id=job.job_id,
                status=JobStatus.RUNNING,
                billable_input_tokens=0,
                billable_output_tokens=0,
                total_micro=0,
                compute_micro=0,
                seeder_micro=0,
                platform_micro=0,
                reason="no_worker_receipt",
            )
        if job.status == "settled":
            return self._settlement_response(job, "already settled")

        decision: Reconciliation = reconcile(
            receipt, ack, tolerance_pct=self.settings.receipt_token_tolerance_pct
        )
        billed_input = receipt.input_tokens
        billed_output = receipt.output_tokens
        total = self._cost(job, billed_input, billed_output)
        review_reason = decision.reason if decision.status == "disputed" else None

        # Gateway mode: the coordinator's own gateway held the plaintext, so it
        # counted the completion itself. Where that count and the receipt's
        # disagree beyond tolerance, bill the LOWER one — a worker cannot bill
        # what the coordinator can disprove from the text it just served, and a
        # worker cannot be billed less than it claimed either (that direction is
        # recorded, not charged). This is the authority the ack must never have:
        # the ack is client-supplied, the measurement is not (no HTTP route).
        measurement = await self.store.get_gateway_measurement(job.job_id)
        window = float(self.settings.gateway_measurement_wait_seconds)
        if (
            measurement is None
            and job.via_gateway
            and self.settings.gateway_billing_authority
            and allow_wait
            and window > 0
        ):
            # R9: the receipt may legitimately beat the gateway's own count to
            # the database (the gateway measures at handoff, the worker posts
            # its receipt as soon as it finishes). Record the receipt and settle
            # out of band: the measurement settles the job when it lands, and
            # this task closes the window at zero output if it never does. Never
            # sleep here — a pull worker's receipt is posted inside the upload
            # that still owes the gateway its frames.
            # The wait itself is otherwise invisible: the response only says the
            # settlement is pending, and a soak aggregating "how long did the
            # measurement take to arrive" has no start time to subtract from.
            # One audit row per deferral makes the window measurable without
            # putting anything the customer controls in the record.
            await self.store.audit(
                "job.settlement_deferred",
                subject=job.job_id,
                detail={
                    "window_seconds": window,
                    "via_gateway": True,
                    "receipt_input_tokens": receipt.input_tokens,
                    "receipt_output_tokens": receipt.output_tokens,
                },
            )
            self._settle_unmeasured_after_window(job.job_id, window)
            return self._deferred_settlement(job, window)
        overclaim = False
        if self.settings.gateway_billing_authority and measurement is not None:
            gateway_input = int(measurement.get("prompt_tokens", 0) or 0)
            gateway_output = int(measurement.get("completion_tokens", 0) or 0)
            gateway_total = self._cost(job, gateway_input, gateway_output)
            tolerance = self.settings.gateway_token_tolerance_pct
            if job.via_gateway and billed_output > gateway_output:
                # R9: for a job whose plaintext went through the gateway, the
                # output it delivered is the exact ceiling on billable output —
                # not a tolerance band. A token frame it never streamed is
                # output it never measured, and the claim for it is an overclaim
                # however small. Input keeps the tolerance comparison below: a
                # chat-template offset is a counting difference, not a missing
                # delivery.
                billed_output = gateway_output
                total = self._cost(job, billed_input, billed_output)
                overclaim = True
                review_reason = review_reason or "node_overclaim"
            if total > gateway_total + (gateway_total * tolerance // 100):
                billed_input, billed_output, total = (
                    gateway_input,
                    gateway_output,
                    gateway_total,
                )
                overclaim = True
                review_reason = review_reason or "node_overclaim"
            elif gateway_total > total + (total * tolerance // 100):
                # The gateway counted more than the worker claims. Bill the
                # worker's (lower) number and keep the discrepancy as evidence:
                # an under-claiming engine is a correctness signal about the
                # node, not a reason to charge the customer more.
                review_reason = review_reason or "node_receipt_underclaim"
        elif job.via_gateway and self.settings.gateway_billing_authority:
            # R9: the bounded window closed with no measurement at all — the
            # gateway streamed zero frames, so there is no delivered output to
            # bill. Charging the receipt's output here was the bypass: a pull
            # worker could forge a receipt for an answer nobody received. The
            # input is still bounded by what was placed, exactly as direct mode
            # bounds it, and the hold is released by the settlement below.
            placed_input = int(job.prompt_tokens_estimate or 0)
            tolerance = self.settings.gateway_token_tolerance_pct
            if placed_input > 0 and receipt.input_tokens > placed_input + (
                placed_input * tolerance // 100
            ):
                billed_input = placed_input
            billed_output = 0
            total = self._cost(job, billed_input, 0)
            overclaim = True
            review_reason = review_reason or "gateway_output_unmeasured"
        else:
            # R-08: direct (non-gateway) placements have no coordinator
            # measurement of the OUTPUT — the plaintext never comes back through
            # us — but the prompt was placed by the coordinator, which recorded
            # its own count in job.input_tokens. Before this, a direct-mode
            # receipt could claim up to the hold as input tokens and `overclaim`
            # stayed False, so the node-level overclaim detector — the control
            # that suspends a node billing above what was placed — was blind on
            # exactly the path where nothing can be verified.
            #
            # The bound is the placement count, not the true token count: a
            # customer who under-states their prompt lowers this ceiling, which
            # costs the node revenue (it is paid for fewer input tokens than it
            # processed) and never costs the customer more than the hold they
            # already committed to. That is the safe direction to be wrong in,
            # and it restores the same accounting in both modes.
            placed_input = int(job.prompt_tokens_estimate or 0)
            tolerance = self.settings.gateway_token_tolerance_pct
            if placed_input > 0 and receipt.input_tokens > placed_input + (
                placed_input * tolerance // 100
            ):
                billed_input = placed_input
                total = self._cost(job, billed_input, billed_output)
                overclaim = True
                review_reason = review_reason or "node_overclaim"

        if total > job.hold_micro:
            # A worker cannot bill past the reservation placed for this job: the
            # excess is not billed, but it is flagged rather than refused —
            # refusing it would hand the customer the completion for free. The
            # cap is recorded alongside whatever else was already wrong with this
            # bill, so a reviewer sees every reason, not just the first.
            total = job.hold_micro
            review_reason = (
                f"{review_reason}+settlement_exceeds_hold"
                if review_reason
                else "settlement_exceeds_hold"
            )

        if total <= 0:
            # A receipt that reports no tokens: close the job and free the
            # reservation without a ledger entry (there is no split of zero).
            await self.store.mark_job(job.job_id, status="settled")
            await self.store.release_hold(job.job_id)
            if self.pull is not None:
                await self.pull.release_park_reservation(job.job_id)
            await self.store.audit(
                "job.settled",
                subject=job.job_id,
                detail={"total_micro": 0, "reason": "zero_token_receipt"},
            )
            await self._reconcile_verification(job.job_id)
            job.status = "settled"
            return self._settlement_response(job, "settled with no billable tokens")

        job = await self.store.settle_job(
            job,
            input_tokens=billed_input,
            output_tokens=billed_output,
            total_micro=total,
            dispute_reason=None,
        )
        if self.pull is not None:
            # The worker is free the moment its receipt settles (C7/B3).
            await self.pull.release_park_reservation(job.job_id)
        if review_reason:
            await self.store.flag_job_for_review(job.job_id, review_reason)
            await self.store.audit(
                "job.billing_review",
                subject=job.job_id,
                detail={
                    "reason": review_reason,
                    "receipt_input_tokens": receipt.input_tokens,
                    "receipt_output_tokens": receipt.output_tokens,
                    "charged_input_tokens": billed_input,
                    "charged_output_tokens": billed_output,
                    "charged_micro": total,
                    "gateway_measured": measurement is not None,
                    "ack_present": ack is not None,
                },
            )
        await self.store.audit(
            "job.settled",
            subject=job.job_id,
            detail={
                "total_micro": total,
                "compute_micro": job.compute_micro,
                "seeder_micro": job.seeder_micro,
                "platform_micro": job.platform_micro,
                "billed_from": (
                    "gateway_measurement"
                    if overclaim and measurement is not None
                    else (
                        "gateway_measurement_absent"
                        if overclaim and job.via_gateway
                        else "worker_receipt"
                    )
                ),
            },
        )
        await self._account_node_billing(
            job.node_id, overclaim=overclaim, mismatch=decision.status == "disputed"
        )
        await self._reconcile_verification(job.job_id)
        if review_reason:
            return self._settlement_response(
                job,
                f"billed from the worker receipt; flagged for review: {review_reason}",
            )
        return self._settlement_response(job, "billed from the worker receipt")

    @staticmethod
    def _settlement_response(job: JobRecord, reason: str | None) -> SettlementResponse:
        return SettlementResponse(
            job_id=job.job_id,
            status=JobStatus(job.status),
            billable_input_tokens=job.input_tokens,
            billable_output_tokens=job.output_tokens,
            total_micro=job.total_micro,
            compute_micro=job.compute_micro,
            seeder_micro=job.seeder_micro,
            platform_micro=job.platform_micro,
            reason=reason,
        )

    # ── account ────────────────────────────────────────────────────────────

    async def balance(self, auth: AuthContext) -> BalanceResponse:
        micro = await self.store.balance_micro(auth.account_id)
        held = await self.store.held_micro(auth.account_id)
        return BalanceResponse(
            account_id=auth.account_id,
            credits=float(micro_to_credits(micro)),
            micro_credits=micro,
            held_micro=held,
            available_micro=micro - held,
        )

    async def usage(self, auth: AuthContext, limit: int = 100) -> UsageResponse:
        jobs = await self.store.list_jobs(
            auth.account_id, limit=max(1, min(limit, 500))
        )
        records = [
            UsageRecord(
                job_id=job.job_id,
                model=job.model,
                status=job.status,
                input_tokens=job.input_tokens,
                output_tokens=job.output_tokens,
                total_micro=job.total_micro,
                created_at=job.created_at,
            )
            for job in jobs
        ]
        return UsageResponse(
            account_id=auth.account_id,
            jobs=records,
            total_micro=sum(record.total_micro for record in records),
        )

    async def grant_signup_credits(
        self,
        account_id: str,
        ip_hash: str,
        *,
        device_hash: str = "",
        proof: str = "link",
    ) -> int:
        """Issue the one-time free credit, platform-funded, with every gate on.

        Gates, in the order they run (cheapest and most decisive first):

        1. **Proof of an inbox.** ``users.verified`` must be true *and* the
           verification must have been a signed link (``proof="link"``). The
           CDN auto-verifies an account when no email provider is configured;
           that is proof of nothing, so it is refused in production.
        2. **A real identity.** The address comes from the account row, is
           canonicalised (plus-tags and Gmail dots removed), and one canonical
           address may only ever claim one grant.
        3. **Not a throwaway inbox.** Known disposable providers are refused.
        4. **Velocity.** Per-IP, per-device and per-email-domain counts over a
           rolling window, so one network/browser/domain cannot mint accounts.
        5. **Daily and monthly ceilings.** A UTC-day grant cap bounds the rate;
           the monthly budget bounds the platform's total cost.

        Every refusal is audited with hashes only (never the raw address, IP or
        device id), and so is every grant.
        """
        if self.settings.signup_credits <= 0:
            return 0

        # A caller that forgets the device key shares one conservative bucket
        # instead of skipping the gate.
        device_hash = device_hash or device_bucket(None)
        verified, address = await self.store.account_identity(account_id)
        canonical = canonical_email(address)
        identity_hash = email_hash(address)
        domain = email_domain(address)
        audit_detail = {
            "ip_hash": ip_hash,
            "device_hash": device_hash,
            "email_hash": identity_hash,
            "email_domain": domain,
            "proof": proof,
        }

        async def audited_refusal(code: str, message: str) -> None:
            # Expected refusal, not an error path: audited, then raised so the
            # caller answers with the stable code and the seam logs it once. The
            # caller never learns which inbox, IP or device tripped it.
            await self.store.audit(
                "account.signup_credit_refused",
                actor=account_id,
                subject=account_id,
                detail={**audit_detail, "reason": code},
            )
            if code in {
                "email_not_verified",
                "signup_identity_missing",
                "signup_unproven_email",
            }:
                raise AuthorizationError(message, code=code)
            raise ConflictError(message, code=code, details={"reason": code})

        if not verified:
            await audited_refusal(
                "email_not_verified",
                "email must be verified before the signup credit is granted",
            )
        if await self.store.count_grants_for_account(account_id):
            # A verification retry (resend, a second click on the link) is not a
            # farming attempt: answer idempotently and credit nothing again.
            return 0
        # Auto-verification means "the deployment has no email provider", not
        # "this person owns the inbox". It is a development convenience and must
        # never buy free credit in production; the one exception is a stack
        # explicitly marked staging (config refuses the flag anywhere else).
        auto_proof_ok = proof == "auto" and (
            not self.settings.is_production or self.settings.signup_allow_auto_verified
        )
        if proof != "link" and not auto_proof_ok:
            await audited_refusal(
                "signup_unproven_email",
                "the signup credit needs a verified email, not an auto-verified account",
            )
        if not canonical or not identity_hash:
            await audited_refusal(
                "signup_identity_missing",
                "the account has no usable email identity",
            )
        if self.settings.signup_block_disposable_email and is_disposable_domain(
            domain, extra_blocked=self.settings.signup_extra_blocked_email_domains
        ):
            await audited_refusal(
                "signup_disposable_email",
                "disposable email providers are not eligible for the signup credit",
            )

        if await self.store.count_grants_for_identity(identity_hash):
            await audited_refusal(
                "signup_identity_already_granted",
                "this email identity has already received the signup credit",
            )

        now = int(self.clock())
        window_start = now - self.settings.signup_velocity_window_seconds
        if (
            await self.store.count_grants_for_ip(ip_hash, window_start)
            >= self.settings.signup_ip_cap
        ):
            await audited_refusal(
                "signup_credit_limit",
                "signup credit limit reached for this network",
            )
        if (
            await self.store.count_grants_for_device(device_hash, window_start)
            >= self.settings.signup_device_cap
        ):
            await audited_refusal(
                "signup_device_limit",
                "signup credit limit reached for this device",
            )
        if (
            await self.store.count_grants_for_domain(domain, window_start)
            >= self.settings.signup_email_domain_cap
        ):
            await audited_refusal(
                "signup_domain_limit",
                "signup credit limit reached for this email domain",
            )

        day_start = int(
            datetime.fromtimestamp(now, tz=UTC)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        if (
            await self.store.count_signup_grants_since(day_start)
            >= self.settings.signup_daily_cap
        ):
            await audited_refusal(
                "signup_daily_cap",
                "daily signup credit budget is exhausted",
            )

        month_start = int(
            datetime.fromtimestamp(now, tz=UTC)
            .replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        issued = await self.store.count_signup_grants_since(month_start)
        budgeted = self.settings.signup_monthly_cap_micro
        if (
            budgeted
            and (issued + 1) * self.settings.signup_credits * 1_000_000 > budgeted
        ):
            await audited_refusal(
                "signup_monthly_cap",
                "monthly signup credit budget is exhausted",
            )

        first = await self.store.record_signup_grant(
            account_id,
            ip_hash,
            now,
            email_hash=identity_hash,
            device_hash=device_hash,
            email_domain=domain,
        )
        if not first:
            return 0
        amount = self.settings.signup_credits * 1_000_000
        await self.store.credit(
            account_id,
            amount,
            source=SIGNUP_GRANTS,
            idempotency_key=f"signup:{account_id}",
            kind="signup_credit",
        )
        await self.store.audit(
            "account.signup_credit",
            actor=account_id,
            subject=account_id,
            detail={**audit_detail, "micro": amount},
        )
        return amount

    # ── credit purchases ───────────────────────────────────────────────────

    async def handle_payment_webhook(self, body: bytes, signature: str) -> dict:
        event: PaymentEvent = self.payment_provider.verify_webhook(body, signature)
        # A correctly-signed event is authentic, not necessarily well-formed:
        # the provider validates the fields it needs, but the account id is
        # opaque to it. Without this check a signed event naming a non-UUID
        # account reached the ledger's UUID cast and surfaced as a 500.
        try:
            uuid.UUID(event.account_id)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValidationError(
                "payment event account is not a valid identifier",
                code="invalid_payment_event",
            ) from exc
        # A provider retries a webhook it did not see acknowledged. That is a
        # replay of work already done, not a new purchase: answering it before
        # the caps means a retry can neither be refused (which would keep the
        # provider retrying) nor spend the day's budget a second time.
        key = f"payment:{event.provider}:{event.reference}"
        if await self.store.ledger_has_entry(key):
            logger.info(
                "payment replay acknowledged reference=%s provider=%s",
                event.reference,
                event.provider,
            )
            return {
                "status": "credited",
                "reference": event.reference,
                "amount_micro": event.amount_micro,
                "balance_micro": await self.store.balance_micro(event.account_id),
                "duplicate": True,
            }
        # The stored expectation is read before the caps so a KES charge is
        # measured by the USD-pegged credits it buys, not by an amount the
        # webhook claims. The local read cannot fail a flag-off deployment:
        # the live gate inside _authorise_live_payment still runs first.
        checkout = (
            await self.store.get_checkout(event.reference)
            if event.provider == "paystack"
            else None
        )
        await self._authorise_live_payment(
            event,
            credit_micro=(int(checkout["credit_micro"]) if checkout else None),
        )
        credited_micro = await self._resolve_credit_amount(event, checkout)
        await self.store.credit(
            event.account_id,
            credited_micro,
            source=f"gateway:{event.provider}:clearing",
            idempotency_key=f"payment:{event.provider}:{event.reference}",
            kind="credit_purchase",
        )
        await self.store.audit(
            "billing.credit_purchase",
            actor=event.account_id,
            subject=event.reference,
            detail={"micro": credited_micro, "provider": event.provider},
        )
        return {
            "status": "credited",
            "reference": event.reference,
            "amount_micro": credited_micro,
            "balance_micro": await self.store.balance_micro(event.account_id),
        }

    async def _resolve_credit_amount(
        self, event: PaymentEvent, checkout: dict[str, Any] | None = None
    ) -> int:
        """What this charge is worth, decided from our own records.

        Three independent checks, in increasing cost:

        1. the reference is one we minted (``ai_checkouts`` row);
        2. the signed event's account, currency and amount equal the stored
           expectation — a KES charge for a KES pack passes, a USD-labelled KES
           amount does not;
        3. the provider, asked server-side, agrees the reference was paid for
           that exact amount in that exact currency.

        Only then is the pack's own ``credit_micro`` credited. The amount in the
        webhook is never the price, so a tampered or mislabelled event cannot
        change what a purchase is worth.

        The fake provider is exempt: it is a development double with no checkout
        row and no real money behind it.
        """
        if event.provider != "paystack":
            return event.amount_micro

        if checkout is None:
            checkout = await self.store.get_checkout(event.reference)
        if checkout is None:
            await self.store.audit(
                "billing.checkout_unknown",
                actor=event.account_id,
                subject=event.reference,
                detail={"currency": event.currency, "amount_minor": event.amount_minor},
            )
            raise ValidationError(
                "charge does not match a checkout we created",
                code="unknown_checkout",
            )

        if (
            checkout["account_id"] != event.account_id
            or checkout["currency"] != event.currency.upper()
            or int(checkout["amount_minor"]) != int(event.amount_minor)
        ):
            await self.store.audit(
                "billing.checkout_mismatch",
                actor=event.account_id,
                subject=event.reference,
                detail={
                    "expected_currency": checkout["currency"],
                    "expected_amount_minor": checkout["amount_minor"],
                    "expected_account": checkout["account_id"],
                    "seen_currency": event.currency,
                    "seen_amount_minor": event.amount_minor,
                    "seen_account": event.account_id,
                },
            )
            raise ValidationError(
                "charge does not match the checkout it names",
                code="checkout_mismatch",
            )

        verified = await self.payment_provider.verify_transaction(event.reference)
        if (
            not verified
            or str(verified.get("status", "")) != "success"
            or int(verified.get("amount") or -1) != int(checkout["amount_minor"])
            or str(verified.get("currency", "")).upper() != checkout["currency"]
            or str(verified.get("reference", "")) != event.reference
        ):
            await self.store.audit(
                "billing.verification_failed",
                actor=event.account_id,
                subject=event.reference,
                detail={"verified": verified or {}, "expected": dict(checkout)},
            )
            raise ValidationError(
                "the provider does not confirm this charge",
                code="payment_not_verified",
            )

        credited_micro = int(checkout["credit_micro"])
        await self.store.mark_checkout_credited(
            event.reference, credited_micro=credited_micro
        )
        return credited_micro

    async def refund_credits(
        self, *, account_id: str, amount_micro: int, reason: str, reference: str
    ) -> None:
        """Credit an account from the platform share, as a ledger entry.

        Refunds and goodwill adjustments are transactions, not edits to a
        balance: the entry has a debit account (platform revenue) and a credit
        account (the customer), so the ledger still sums to zero and a
        reconciliation export can tell a refund from a purchase.
        """
        await self._refuse_when_payouts_are_paused("refund")
        await self.store.credit(
            account_id,
            amount_micro,
            source=PLATFORM_REVENUE,
            idempotency_key=f"refund:{reference}",
            kind="refund",
        )
        logger.info(
            "refund issued reference=%s account=%s micro=%s reason=%s",
            reference,
            account_id,
            amount_micro,
            reason,
        )

    # ── operator controls (kill switch) ────────────────────────────────────

    #: Name of the switch row shared by every coordinator instance.
    PAYOUT_SWITCH = "payouts"

    async def _refuse_when_payouts_are_paused(self, action: str) -> None:
        state = await self.store.get_control(self.PAYOUT_SWITCH)
        if state and state.get("paused"):
            raise ConflictError(
                f"{action} is paused by an operator: {state.get('reason', 'no reason')}",
                code="payouts_paused",
                details={"reason": state.get("reason", "")},
            )

    async def set_payout_kill_switch(
        self, *, paused: bool, reason: str, actor: str
    ) -> dict[str, Any]:
        """Stop or resume every money-out action, recorded with who and why.

        Stored in the shared control row (not in process memory) so a switch
        flipped on one instance is honoured by all of them, and it survives a
        restart — a kill switch that a deploy can silently clear is not one.
        """
        if not reason.strip():
            raise ValidationError(
                "a kill-switch change needs a reason", code="missing_reason"
            )
        value = {
            "paused": bool(paused),
            "reason": reason.strip()[:300],
            "changed_at": int(self.clock()),
        }
        await self.store.set_control(self.PAYOUT_SWITCH, value, actor=actor)
        await self.store.audit(
            "admin.payout_kill_switch",
            actor=actor,
            subject=self.PAYOUT_SWITCH,
            detail=value,
        )
        return value

    async def payout_status(self) -> dict[str, Any]:
        state = await self.store.get_control(self.PAYOUT_SWITCH)
        return {"paused": bool(state and state.get("paused")), "state": state}

    # ── operator controls (money in) ───────────────────────────────────────

    #: Shared switch row for live credit purchases. Separate from ``payouts``:
    #: stopping money going out must never stop customers topping up, and vice
    #: versa — the two are flipped for different reasons.
    PAYMENTS_SWITCH = "payments_live"

    async def _refuse_when_payments_are_paused(self) -> None:
        state = await self.store.get_control(self.PAYMENTS_SWITCH)
        if state and state.get("paused"):
            raise ConflictError(
                "live credit purchases are paused by an operator: "
                f"{state.get('reason', 'no reason')}",
                code="payments_live_paused",
                details={"reason": state.get("reason", "")},
            )

    async def set_payments_live_kill_switch(
        self, *, paused: bool, reason: str, actor: str
    ) -> dict[str, Any]:
        """Stop or resume real credit purchases, recorded with who and why.

        Stored in the shared ``ai_controls`` row, so every coordinator instance
        honours it and a redeploy cannot silently clear it — the same reasoning
        as the payout switch. It stops *crediting*, not the provider: nothing
        here can refund a charge that already happened, so the reconciliation
        script is the counterpart.
        """
        if not reason.strip():
            raise ValidationError(
                "a kill-switch change needs a reason", code="missing_reason"
            )
        value = {
            "paused": bool(paused),
            "reason": reason.strip()[:300],
            "changed_at": int(self.clock()),
        }
        await self.store.set_control(self.PAYMENTS_SWITCH, value, actor=actor)
        await self.store.audit(
            "admin.payments_live_kill_switch",
            actor=actor,
            subject=self.PAYMENTS_SWITCH,
            detail=value,
        )
        return value

    async def payments_live_status(self) -> dict[str, Any]:
        state = await self.store.get_control(self.PAYMENTS_SWITCH)
        return {
            "paused": bool(state and state.get("paused")),
            "state": state,
            "enabled": bool(self.settings.payments_live),
            "allowlist_size": len(self.settings.payments_live_accounts),
            "max_purchase_micro": self.settings.payments_live_max_purchase_micro,
            "daily_cap_micro": self.settings.payments_live_daily_cap_micro,
        }

    async def _authorise_live_payment(
        self, event: PaymentEvent, *, credit_micro: int | None = None
    ) -> None:
        """Refuse a verified provider event before it can touch the ledger.

        Order matters: the kill switch and the feature flag are checked before
        the allowlist and the caps, so a paused deployment answers the same way
        for every account and leaks nothing about who is allowed.

        The development fake provider is exempt: it exists so the billing state
        machine can be exercised without a provider account, and it cannot
        produce a real charge.
        """
        if event.provider != "paystack":
            return
        await self._refuse_when_payments_are_paused()
        if not self.settings.payments_live:
            raise UnavailableError(
                "live credit purchases are not enabled on this deployment",
                code="payments_not_live",
            )
        if event.account_id not in self.settings.payments_live_accounts:
            raise AuthorizationError(
                "account is not on the live-purchase allowlist",
                code="payments_account_not_allowlisted",
            )
        # A KES charge carries no USD amount, so the cap is measured by the
        # credits the stored pack sells (USD-pegged) whenever we have them.
        capped_micro = credit_micro if credit_micro is not None else event.amount_micro
        if capped_micro > self.settings.payments_live_max_purchase_micro:
            raise ValidationError(
                "purchase exceeds the per-transaction cap",
                code="payment_above_cap",
                details={"cap_micro": self.settings.payments_live_max_purchase_micro},
            )
        now = int(self.clock())
        since = now - (now % 86_400)
        credited_today = await self.store.credited_purchases_since(since)
        if credited_today + capped_micro > self.settings.payments_live_daily_cap_micro:
            raise LimitExceeded(
                "the daily live-purchase cap has been reached",
                code="payment_daily_cap_reached",
                details={
                    "cap_micro": self.settings.payments_live_daily_cap_micro,
                    "credited_today_micro": credited_today,
                },
            )

    async def record_payout(self, record: dict[str, Any], *, actor: str = "") -> None:
        """Persist a payout record, unless payouts are paused or the node is held.

        A node under billing review has its payouts **held**, not paid: the row
        is stored as ``held_for_review`` and the money stays in the ledger, so an
        operator can release or claw it back instead of finding out afterwards
        that it is already gone.
        """
        await self._refuse_when_payouts_are_paused("payout")
        node_id = str(record.get("node_id", "") or "")
        node = await self.store.get_node(node_id) if node_id else None
        if node is not None and node.payouts_held:
            reason = node.review_reason or "node suspended"
            held = {
                **record,
                "status": "held_for_review",
                "hold_reason": reason,
            }
            await self.store.save_payout(held)
            await self.store.audit(
                "payout.held_node_review",
                actor=actor,
                subject=node_id,
                detail={
                    "amount_micro": record.get("amount_micro"),
                    "component": record.get("component"),
                    "hold_reason": reason,
                    "paid": False,
                },
            )
            return
        await self.store.save_payout(record)
        await self.store.audit(
            "payout.recorded",
            actor=actor,
            subject=str(record.get("node_id", "")),
            detail={
                "amount_micro": record.get("amount_micro"),
                "component": record.get("component"),
                "period_start": record.get("period_start"),
                "period_end": record.get("period_end"),
            },
        )

    # ── redundant-execution verification ───────────────────────────────────

    def verification_decision(self, job_id: str):
        """Deterministic: an auditor can recompute which jobs were sampled."""
        return self.verification.decide(job_id)

    async def record_verification(
        self, job_id: str, outputs: dict[str, str], *, model_id: str | None = None
    ) -> VerificationOutcome:
        """Resolve independent executions; a majority of three owners penalises.

        C8/V2: exact-hash comparison still cannot attribute a near-miss, but it
        can now attribute a *contradiction* without letting two independent
        cheaters forge a majority. ``resolve_executions`` requires three
        distinct owners on the agreeing hash, so the C7 shape (A and B forge
        the same text, C is honest) is inconclusive and C keeps its reputation.

        A confirmed failure is one strike, not a suspension: the strike weight
        decays and a single verdict can never suspend (``_record_verification_failure``).
        """
        owners, trusted = await self._output_owners(outputs)
        outcome = resolve_executions(
            job_id=job_id,
            outputs=outputs,
            owners=owners,
            majority_owners=self.settings.verification_majority_owners,
            eligible_owners=trusted,
        )
        for node_id in outcome.faulty_nodes:
            # C9/L2: a majority convicts, a canary confirms. The strike is
            # withheld while the known-answer probe is queued, because the
            # three agreeing owners may be three accounts of one operator; only
            # a confirmed canary mismatch (two trusted engines) can prove this
            # node's output wrong. A model with no confirmed probe keeps the
            # lower-confidence majority strike.
            if await self.schedule_conviction_canary(
                node_id, model_id=model_id, job_id=job_id
            ):
                await self.store.audit(
                    "node.verification_conviction_pending",
                    subject=node_id,
                    detail={"job_id": job_id, "model": model_id},
                )
                continue
            await self._record_verification_failure(
                node_id,
                kind="majority",
                reason="output_mismatch",
                job_id=job_id,
                model_id=model_id,
            )
        return outcome

    async def _record_verification_failure(
        self,
        node_id: str,
        *,
        kind: str,
        reason: str,
        job_id: str | None = None,
        model_id: str | None = None,
    ) -> float:
        """Record one confirmed failure as a decaying strike (C8/V2c).

        Three properties, each a knob with a default:

        * a strike never suspends by itself -- suspension needs
          ``verification_strike_suspend_threshold`` (3) confirmed failures
          inside the clean-history window;
        * a strike's weight halves every ``verification_strike_decay_seconds``
          (1 day) and rows older than ``verification_clean_history_seconds``
          (7 days) are forgotten, so a clean node starts from zero. The weight
          is reported in the audit, never used as the suspension gate: a sum of
          decayed weights can never reach a whole threshold unless every strike
          lands in the same second (measured: three strikes one second apart
          weigh 2.99998), which made the threshold unreachable in practice;
        * the reputation taken is bounded per UTC day by
          ``verification_reputation_daily_cap`` (40), so a burst cannot zero a
          node in one run.

        Returns the decayed weight after this strike (for tests and the soak
        report); nothing here raises on a store error -- a penalty is evidence,
        and losing it must not crash a completed customer job.
        """
        settings = self.settings
        now = int(self.clock())
        day_start = now - (now % 86_400)
        floor = now - settings.verification_clean_history_seconds
        try:
            history = await self.store.list_verification_penalties(node_id, since=floor)
            used_today = sum(
                row.reputation_delta for row in history if row.created_at >= day_start
            )
            # ``used_today`` is <= 0 (only losses are recorded); the budget is
            # what is left of the daily cap.
            budget = max(0, settings.verification_reputation_daily_cap + used_today)
            delta = -min(settings.verification_reputation_penalty, budget)
            penalty = await self.store.record_verification_penalty(
                VerificationPenaltyRecord(
                    node_id=node_id,
                    kind=kind,
                    reason=reason,
                    reputation_delta=delta,
                    model_id=model_id,
                    job_id=job_id,
                    created_at=now,
                )
            )
            if delta:
                await self.store.penalize_node(
                    node_id, reputation_delta=delta, suspend=False
                )
            decay = max(1.0, float(settings.verification_strike_decay_seconds))
            weight = 0.5 ** ((now - penalty.created_at) / decay)
            for row in history:
                weight += 0.5 ** ((now - row.created_at) / decay)
            await self.store.audit(
                "node.verification_failed",
                subject=node_id,
                detail={
                    "kind": kind,
                    "reason": reason,
                    "job_id": job_id,
                    "model": model_id,
                    "reputation_delta": delta,
                    "strike_count": len(history) + 1,
                    "strike_weight": round(weight, 3),
                },
            )
            strikes = len(history) + 1
            if strikes >= settings.verification_strike_suspend_threshold:
                await self.store.penalize_node(
                    node_id, reputation_delta=0, suspend=True
                )
                await self.store.hold_node_for_review(
                    node_id,
                    f"{strikes} confirmed verification failures "
                    f"(strike weight {weight:.2f})",
                )
                await self.store.audit(
                    "node.verification_suspended",
                    subject=node_id,
                    detail={
                        "kind": kind,
                        "strike_count": strikes,
                        "strike_weight": round(weight, 3),
                        "threshold": settings.verification_strike_suspend_threshold,
                    },
                )
            return weight
        except Exception:
            logger.exception(
                "verification penalty for %s could not be recorded", node_id
            )
            return 0.0

    # ── coordinator keys ───────────────────────────────────────────────────

    def keys(self) -> dict[str, Any]:
        return {
            "bundle": self.keyring.public_bundle(),
            "revocations": self.keyring.revocation_list(),
        }

    async def issue_attestation_nonce(self, node_id: str) -> str:
        rate_result = await self._rate_limiter.allow(f"attest-nonce:{node_id}", cost=1)
        if not rate_result.allowed:
            raise RateLimitedError(
                "attestation nonce issuance is rate limited",
                code="rate_limited",
                details={"retry_after_seconds": rate_result.retry_after_seconds},
            )
        return self.attestation.issue_nonce(node_id)
