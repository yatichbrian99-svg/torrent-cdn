"""TCDN-AI configuration.

Env prefix is ``TCDN_AI_`` so AI settings can never be confused with the CDN's
existing ``JWT_SECRET``/``DATABASE_URL`` family. Every security-relevant default
is the *safe* value; production additionally refuses to boot on an insecure
combination (simulated attestation, dev inference backend, fake payments, burn
enabled without an explicit legal acknowledgement).

The validation is a startup gate, not a warning: a misconfigured deployment
must fail closed rather than serve jobs with weaker guarantees than documented.
"""

from __future__ import annotations

import importlib.util
import logging
import os
from collections.abc import Mapping
from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

Environment = Literal["development", "staging", "production"]

#: The host-level switch. Deliberately outside the ``TCDN_AI_`` prefix so a CDN
#: deployment with no AI configuration at all can import this module.
FLAG_ENV = "ENABLE_TCDN_AI"


def tokenizer_wheel_available() -> bool:
    """Whether the pinned canonical tokenizer can be imported.

    The probe lives with the rest of the deployment's capability questions and
    deliberately does **not** import the package: deciding whether to mount the
    AI surface must not load a 3 MB native extension on a deployment that will
    never count a token.
    """
    try:
        return importlib.util.find_spec("tokenizers") is not None
    except (ImportError, ValueError):  # pragma: no cover - hostile sys.path
        return False


def ai_flag_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether the TCDN-AI surface is switched on for this deployment.

    One reader for one variable, because the answer is needed from three places
    that must agree: ``is_ai_enabled_for_host`` (mount), the production
    validator (which rules only bind when the feature is on), and the mount
    decision in ``app/ai/mount.py``.
    """
    source = os.environ if env is None else env
    return source.get(FLAG_ENV, "").strip().lower() in {"1", "true", "yes"}


class AISettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TCDN_AI_",
        env_file=".env",
        extra="ignore",
        case_sensitive=False,
        # The documented pull switch uses a short alias; the field name stays
        # valid for constructors and tests.
        populate_by_name=True,
    )

    environment: Environment = "development"

    # ── Ephemeral coordination state (audit V-12) ──────────────────────────
    # Ticket replay caches, attestation nonces and rate-limit buckets are safe
    # for one coordinator only while they live in process memory: a second
    # instance neither sees a replay nor shares the quota, so limits multiply and
    # a ticket can be claimed twice across instances. In production a deployment
    # must therefore either configure Redis (REDIS_URL) or say so explicitly with
    # TCDN_AI_ALLOW_IN_PROCESS_STORES=true; the startup gate refuses to boot with
    # neither, instead of degrading quietly. Development and tests default to
    # per-process state, which is what they want.
    allow_in_process_stores: bool | None = None

    # ── Revenue split (percent, must sum to exactly 100) ────────────────────
    compute_share_pct: int = Field(default=70, ge=0, le=100)
    seeder_share_pct: int = Field(default=10, ge=0, le=100)
    platform_share_pct: int = Field(default=20, ge=0, le=100)

    # ── Keys and tickets ───────────────────────────────────────────────────
    coordinator_key_file: str | None = None
    # Complete keyring JSON injected by the platform's secret manager at runtime
    # (TCDN_AI_COORDINATOR_KEYRING_JSON). Read-only: the loader never writes it back.
    coordinator_keyring_json: str | None = None
    key_overlap_seconds: int = Field(default=3600, ge=0)
    ticket_ttl_seconds: int = Field(default=120, ge=5, le=900)
    ticket_skew_seconds: int = Field(default=5, ge=0, le=60)
    attestation_verdict_ttl_seconds: int = Field(default=3600, ge=60)
    attestation_nonce_ttl_seconds: int = Field(default=300, ge=30)

    # ── API keys ───────────────────────────────────────────────────────────
    # A pepper only ever comes from the environment/secret store. When absent in
    # development an ephemeral per-process pepper is generated (documented in
    # ASSUMPTIONS.md A7) — keys do not survive a restart, which is acceptable
    # for dev and impossible in production because validation requires it.
    api_key_pepper: str | None = None
    api_key_pepper_id: str = "v1"

    # ── Limits (OWASP API4: unrestricted resource consumption) ─────────────
    max_tokens_per_request: int = Field(default=4096, ge=1, le=32768)
    #: Ceiling on the DECODED output the gateway will relay for one push job.
    #: The protocol caps a single sealed frame (8 MiB) but nothing capped the
    #: total a worker could stream, so a misbehaving or malicious worker could
    #: make the coordinator buffer an unbounded completion for a request that
    #: asked for ``max_tokens``. The default matches the pull transport's upload
    #: cap (``pull_upload_max_bytes``), and the effective cap is the smaller of
    #: this and ``max_tokens * gateway_output_bytes_per_token`` — a request for
    #: 8 tokens cannot legitimately produce 4 MiB.
    gateway_output_cap_bytes: int = Field(default=4 * 1024 * 1024, ge=1024)
    #: Worst-case bytes one output token can decode to (a UTF-8 token is at most
    #: a few bytes; 32 is a deliberately generous ceiling that still bounds the
    #: buffer by the request's own limit).
    gateway_output_bytes_per_token: int = Field(default=32, ge=1, le=4096)
    max_messages: int = Field(default=64, ge=1, le=256)
    max_prompt_chars: int = Field(default=200_000, ge=1)
    max_body_bytes: int = Field(default=262_144, ge=1024)
    max_concurrent_jobs_per_key: int = Field(default=8, ge=1, le=1024)
    #: F1-e: how long one SSE body write may wait for the customer to drain
    #: before the stream is abandoned. A client that stops reading without
    #: closing leaves uvicorn's ``send`` waiting on socket flow control forever,
    #: which pinned the response task, the worker's stream and the job's hold.
    #: On expiry the gateway abandons the stream through the F1-a path (the
    #: tokens it actually delivered are measured), closes the upstream worker
    #: stream, and ends the response so the connection is released. 30 s is
    #: longer than any healthy client's pause and short enough to bound a leak.
    gateway_client_drain_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    rate_limit_per_minute: int = Field(default=120, ge=1)
    rate_limit_burst: int = Field(default=30, ge=1)
    max_worker_concurrency: int = Field(default=4, ge=1, le=256)

    # ── Money ──────────────────────────────────────────────────────────────
    signup_credits: int = Field(default=500, ge=0)
    #: Velocity limits for the free credit. Each counter is per *window*, not
    #: lifetime, so an established network is not locked out forever by three
    #: signups in a year: IP, device key and email domain are counted over
    #: ``signup_velocity_window_seconds`` (30 days by default).
    signup_ip_cap: int = Field(default=3, ge=1)
    signup_device_cap: int = Field(default=3, ge=1)
    signup_email_domain_cap: int = Field(default=20, ge=1)
    signup_velocity_window_seconds: int = Field(default=30 * 86_400, ge=3600)
    #: Global ceiling on grants per UTC day. The monthly budget bounds the cost;
    #: this bounds the *rate*, so a scripted run of verified addresses cannot
    #: drain the month's budget in one hour before anyone notices.
    signup_daily_cap: int = Field(default=2_000, ge=1)
    #: Throwaway-inbox providers are refused by default. ``DISPOSABLE_EMAIL_DOMAINS``
    #: in ``signup_policy`` is the bundled list; this tuple adds operator entries
    #: and can never unblock a bundled one.
    signup_block_disposable_email: bool = True
    signup_extra_blocked_email_domains: tuple[str, ...] = ()
    #: Staging-only escape: accept the CDN's auto-verified path (no email
    #: provider configured) as proof for the free credit. Production refuses to
    #: boot with this on unless ``STAGING_DEPLOYMENT=true``, so it cannot be
    #: smuggled into a real deployment; render.staging.yaml is its only user.
    signup_allow_auto_verified: bool = False
    #: Platform-funded ceiling for ALL signup credits issued in a calendar month
    #: (UTC). Free credit is a cost, not income: without a budget, N verified
    #: throwaway addresses drain the platform share at signup_credits each.
    #: 100_000 credits = $100 at 1 credit = $0.001.
    signup_monthly_cap_micro: int = Field(default=100_000 * 1_000_000, ge=0)
    confidential_uplift_pct: int = Field(default=25, ge=0, le=1000)
    launch_pricing_until: str = "2027-04-01"
    price_lock_days: int = Field(default=180, ge=0)
    receipt_token_tolerance_pct: int = Field(default=2, ge=0, le=100)
    # ── Gateway-mode billing authority ──────────────────────────────────────
    # In gateway mode the coordinator's own gateway holds the plaintext, so it
    # can count the tokens it received instead of trusting the worker's receipt.
    # When the two disagree by more than this percentage the LOWER count is
    # billed and the node is flagged: the payer is never charged a claim the
    # coordinator can disprove, and the worker is never charged less than it said
    # (a worker that under-claims, e.g. because its engine tokens and the
    # gateway's estimate differ, is flagged too but keeps its own lower number).
    gateway_billing_authority: bool = True
    gateway_token_tolerance_pct: int = Field(default=25, ge=0, le=100)
    #: How long a gateway-mode receipt waits for the gateway's own measurement
    #: before it settles without one (C10/R9). The measurement is written by
    #: ``Gateway.finalize`` right after the completion is handed over, so the
    #: window only has to cover that handoff; a receipt that arrives first
    #: defers to the count instead of becoming it. Closing the window with no
    #: measurement bills zero output: unmeasured output is not billable.
    gateway_measurement_wait_seconds: float = Field(default=5.0, ge=0, le=60)
    # ── Canonical token counting (Phase B2: shadow only) ────────────────────
    # The canonical count is the pinned tokenizer's count of the chat-rendered,
    # profile-normalized text. It is recorded next to the billing numbers and
    # compared; it never changes a price, a hold or a ledger entry in this
    # phase.
    #
    # Where verified tokenizer artifacts live. Content-addressed by the SHA-256
    # in the profile (<dir>/<sha256>.json); empty means the deployment has no
    # artifact and canonical counting is unavailable, which is recorded as a
    # shadow error rather than guessed around.
    tokenizer_artifact_dir: str = ""
    # Concurrent counts. A bounded semaphore, because counting runs in the
    # shared thread pool: without a bound, AI traffic can starve every other
    # offloaded call in the process.
    tokenizer_concurrency: int = Field(default=4, ge=1, le=64)
    # Wall-clock deadline for one count. The exact count is CPU-unbounded on
    # adversarial input; a timeout is a 503, never a wrong number.
    tokenizer_deadline_seconds: float = Field(default=5.0, gt=0, le=60)
    # What a model with no verified profile gets. ``refuse`` is a stable 400
    # (unknown_tokenizer_profile); ``experimental`` keeps the worker-receipt
    # behaviour while a profile is still missing.
    gateway_unknown_tokenizer: Literal["refuse", "experimental"] = "refuse"
    # Shadow recording itself. Off never changes a response; on never changes a
    # charge.
    tokenizer_shadow_enabled: bool = True
    # ── Pull transport (Phase C3) ──────────────────────────────────────────
    # Off by default, and off means the pull routes are not mounted at all.
    # Requires a shared Redis: the park key, per-park queue and nonce replay
    # cache are cross-instance state, and per-process state would let two
    # coordinators park the same node twice.
    #: ``TCDN_AI_PULL_TRANSPORT`` is the documented switch; the generated
    #: ``..._TRANSPORT_ENABLED`` name stays accepted so neither spelling breaks
    #: a deployment (the C3 docs used the short one, which pydantic would have
    #: ignored without this alias).
    pull_transport_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "TCDN_AI_PULL_TRANSPORT", "TCDN_AI_PULL_TRANSPORT_ENABLED"
        ),
    )
    #: C10/D2: share of parked pull slots that customer placement may not take,
    #: so verification and canary runs always have somewhere to land. The floor
    #: is ``max(1, ceil(free * fraction))``, capped at ``free - 1`` because
    #: reserving the only free slot would starve customers -- the other half of
    #: the same requirement -- and a verification run never takes the last slot
    #: for the same reason. 0 disables the floor.
    verification_reserved_slots_fraction: float = Field(default=0.1, ge=0.0, le=1.0)
    #: Dedicated connection pool for blocking parks. A parked worker holds one
    #: Dedicated connection pool for blocking parks. A parked worker holds one
    #: connection for the whole long-poll, so this pool is separate from the
    #: client every ticket/nonce/rate-limit path uses. Default 12: the largest
    #: pool that leaves room for the frame client, the CDN client and the two
    #: synchronous twins inside the 50-connection Render Key Value plan —
    #: (12 + 12 + 6 + 8 + 4) x 1 worker + 8 reserve = 50 (C6b/A2).
    pull_park_pool_size: int = Field(default=12, ge=1, le=500)
    #: Per-instance parked cap. The effective cap is the smaller of this and
    #: ``pull_park_pool_size``: a park above the pool size would wait for a
    #: connection instead of being refused, which is not a park.
    pull_max_parked_per_instance: int = Field(default=200, ge=1, le=5000)
    #: Long-poll ceiling. A client asking for more is refused, not clamped.
    pull_wait_max_seconds: int = Field(default=25, ge=1, le=60)
    #: How long a claimed pull job may go without the worker acknowledging the
    #: handoff before the hold is released and the job fails early.
    pull_start_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    pull_park_ttl_seconds: int = Field(default=40, ge=5, le=120)
    pull_queue_ttl_seconds: int = Field(default=60, ge=5, le=300)
    pull_nonce_ttl_seconds: int = Field(default=120, ge=30, le=600)
    pull_clock_skew_seconds: int = Field(default=30, ge=0, le=300)
    # ── Pull store (C5/L2) ─────────────────────────────────────────────────
    #: The pull transport owns cross-instance state that must never be evicted
    #: silently: park keys, claims, queues, frame streams, strikes, nonces and
    #: tickets. It therefore needs its OWN Redis database — ``TCDN_AI_REDIS_URL``
    #: — rather than the CDN's ``REDIS_URL``, whose keys are caches that may be
    #: evicted at will, and whose ``allkeys-lru`` policy would evict a parked
    #: job's claim under memory pressure. Mount refuses pull when this is unset
    #: or equal to ``REDIS_URL``.
    redis_url: str | None = None
    #: Escape hatch for a provider that does not permit ``CONFIG GET`` (some
    #: managed Redis offerings disable it). Setting this true is an OPERATOR
    #: ASSERTION that the instance runs ``maxmemory-policy noeviction``; the
    #: startup check logs that it could not verify the policy, so the claim is
    #: auditable. It never turns a *verified* wrong policy into a pass.
    redis_noeviction_ack: bool = False

    # ── Redis connection budget (C4/G2) ────────────────────────────────────
    # The park pool is per process, and the Dockerfile starts one worker per
    # WEB_CONCURRENCY. The mount decision multiplies the pool by that count and
    # refuses a deployment whose parks, plus the connections the shared client
    # needs, would exceed the instance's cap: the first casualty of exhaustion
    # is ticket/nonce/rate-limit traffic, not parking. The Render Key Value
    # free plan allows 50 connections (docs/tcdn-ai/LIMITATIONS.md).
    #: Default 50 matches the Render Key Value free plan. A bigger plan raises
    #: this; more workers or a bigger pool must raise it too, or the mount
    #: decision refuses the surface (C4/G2).
    redis_max_connections: int = Field(default=50, ge=1)
    #: Not a pool size. It is the headroom the formula keeps for clients this
    #: process does not own: pull workers parked from outside, the soak harness
    #: and an operator's redis-cli. A budget that ignores them is a budget that
    #: Redis refuses under load (C6b/A2), so they are counted by construction.
    redis_reserved_shared: int = Field(default=8, ge=0)
    #: The frame stream's own pool. Frames used to borrow the park pool, so a
    #: process with every park slot busy could not read a frame — the measured
    #: source of ``MaxConnectionsError`` 500s mid-stream (C6b/A3).
    pull_frame_pool_size: int = Field(default=6, ge=1, le=500)
    #: How long a placement waits for a parked worker before shedding.
    #: 0 (the default) is a fast 503 with ``Retry-After``: under overload the
    #: honest answer is "come back", not a request that occupies a coordinator
    #: slot for as long as the fleet is busy. A deployment that prefers a short
    #: bounded wait raises this; the deadline is a hard ceiling, and the same
    #: stable code is returned when it expires (C6b/A5).
    pull_dispatch_wait_seconds: float = Field(default=0.0, ge=0, le=30)
    #: Frame reads poll instead of holding a connection in a blocking XREAD:
    #: a blocking reader needs one connection per concurrent stream, which no
    #: fixed pool can satisfy. This is the sleep between empty polls.
    pull_frame_poll_seconds: float = Field(default=0.05, gt=0, le=1.0)
    #: Hard cap on the CDN's own Redis client (rate limits, replay cache, daily
    #: verification counter). It defaults to a small pool because it is counted
    #: in the pull budget even though it lives on the other URL.
    redis_app_pool_size: int = Field(default=8, ge=1, le=500)
    #: Hard cap on each synchronous twin (ticket replay cache, nonce store).
    #: Two twins per process, so the formula counts this twice.
    redis_twin_pool_size: int = Field(default=2, ge=1, le=50)
    # ── Pull strike backoff (C4/G4) ────────────────────────────────────────
    # A node whose claimed job misses the start window is not immediately
    # eligible again: each consecutive strike doubles the suppression from
    # ``base`` up to ``max``. At ``threshold`` the node is suspended through the
    # existing ``penalize_node(suspend=True)`` machinery, which persists on the
    # node row and needs an operator to clear.
    pull_strike_backoff_base_seconds: float = Field(default=5.0, gt=0, le=3600)
    pull_strike_backoff_max_seconds: float = Field(default=300.0, gt=0, le=86400)
    pull_strike_suspend_threshold: int = Field(default=5, ge=1, le=100)
    pull_strike_decay_seconds: int = Field(default=3600, ge=60, le=7 * 86_400)
    # ── Pull frame stream (C4/F1) ──────────────────────────────────────────
    # Frames are the same sealed frames the push path streams. The per-frame
    # cap is the protocol's own (MAX_FRAME_BYTES, 8 MiB); the total is bounded
    # here because the push path has no total cap and a stream is shared state.
    pull_frame_stream_maxlen: int = Field(default=8192, ge=16, le=1_000_000)
    pull_frame_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    #: An upload no consumer has touched for this long is aborted (503).
    pull_frame_backpressure_seconds: float = Field(default=5.0, gt=0, le=120)
    pull_upload_max_bytes: int = Field(default=4 * 1024 * 1024, ge=1024)
    #: How long the handoff record (node + claim id) survives. It must outlive
    #: the longest generation, because the frame upload and receipt both prove
    #: possession of the claim, not just the start-ack.
    pull_claim_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    #: How long the gateway waits for the next frame before declaring the
    #: stream incomplete (same stable code as a truncated push stream).
    pull_gateway_idle_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    # Verified profile documents injected at deploy (JSON object or array). Each
    # is checked exactly like a fetched one; a bad entry is logged at ERROR and
    # never registered, so it can only make counting unavailable, never wrong.
    tokenizer_profiles_json: str = ""
    # ── Per-node billing-integrity review ───────────────────────────────────
    # A node whose receipts bill above the gateway's own count in more than this
    # share of its settled jobs is suspended and its pending payouts are held
    # until an operator clears it. The sample floor keeps a single odd job on a
    # quiet node from tripping it.
    node_overclaim_rate_pct: int = Field(default=25, ge=0, le=100)
    node_overclaim_min_samples: int = Field(default=5, ge=1, le=1000)
    # ── Credit-hold headroom ────────────────────────────────────────────────
    # The coordinator never sees the prompt (Part 1 invariant), so it prices the
    # reservation from the client's token ESTIMATE. A real engine counts the
    # prompt AFTER applying the model's chat template, which adds tens of tokens
    # the estimate cannot know about (Qwen2.5 added 41 in testing). Without
    # headroom every real-engine job bills at the hold ceiling instead of its
    # real cost and is flagged for review — observed live, see
    # docs/tcdn-ai/evidence/10-real-engine/.
    hold_input_margin_tokens: int = Field(default=64, ge=0, le=8192)
    hold_input_margin_pct: int = Field(default=10, ge=0, le=100)
    #: Checklist 6.1 specifies 3 %. The sample is keyed (below), so the rate is
    #: the only knob a deployment needs to tune against its verification budget.
    verification_sample_pct: int = Field(default=3, ge=0, le=100)
    # ── Verdict rule (C8/V2) ────────────────────────────────────────────────
    # A majority may penalise only when at least this many DISTINCT owners agree
    # on the same output hash and the disagreeing owners are strictly fewer.
    # Two independent cheaters forging the same text therefore cannot outvote
    # one honest execution (the C7/C1 framing shape). Anything weaker is
    # inconclusive and penalises nobody.
    verification_majority_owners: int = Field(default=3, ge=2, le=5)
    #: Executions a sampled job may be escalated to while looking for that
    #: owner majority (primary + verifier + up to three more). Every extra run
    #: is platform-paid and counts against ``verification_daily_cap``.
    verification_max_executions: int = Field(default=5, ge=2, le=5)
    # ── Verification lane (C9/L1) ───────────────────────────────────────────
    # A sampled run is dispatched only after the primary completion. Its ticket
    # is therefore minted at handoff time, not at scheduling time, and with the
    # same on-wire lifetime as a customer job's (``ticket_ttl_seconds``): a
    # longer lifetime would tell a worker, from the envelope alone, that the
    # job is a check (C10/X4).
    #: How long a chosen pull verifier's single park slot is held for the sample
    #: between scheduling and handoff. The lane is one handoff per parked worker
    #: (the same slot a customer job takes), so a sample that cannot hold a slot
    #: is ``lost_sample`` rather than a transport failure.
    verification_reservation_ttl_seconds: int = Field(default=120, ge=30, le=900)
    #: How long the dispatch waits for its chosen pull verifier to be free. The
    #: verifier is chosen while parked, but it may take a customer job or let its
    #: park expire before the primary finishes; it re-parks within seconds and
    #: its ticket is still valid, so waiting is cheaper than losing the sample.
    verification_slot_wait_seconds: float = Field(default=3.0, gt=0, le=30)
    # ── Operator gate (C8/V4) ──────────────────────────────────────────────
    # An owner counts as a distinct vote only when the account has a verified
    # email and is at least this old. A fresh inbox farm therefore cannot own
    # all three votes of a majority; its nodes are simply not part of the
    # verdict (canaries still apply). Development stores treat every account as
    # eligible unless a test says otherwise.
    verification_owner_gate_enabled: bool = True
    verification_owner_min_age_seconds: int = Field(
        default=86_400, ge=0, le=30 * 86_400
    )
    # ── Penalties: strikes, decay, caps (C8/V2c) ───────────────────────────
    # A confirmed failure is one strike. A strike never suspends on its own:
    # suspension needs the decayed strike weight to reach the threshold. A
    # strike's weight halves every ``verification_strike_decay_seconds`` and a
    # row older than ``verification_clean_history_seconds`` is forgotten, so a
    # node with a long clean history starts from zero.
    verification_strike_suspend_threshold: float = Field(default=3.0, ge=2, le=100)
    verification_strike_decay_seconds: int = Field(default=86_400, ge=60, le=7 * 86_400)
    verification_clean_history_seconds: int = Field(
        default=7 * 86_400, ge=3600, le=90 * 86_400
    )
    #: Reputation a confirmed failure takes, and the most any node can lose to
    #: verification penalties in one UTC day (a burst cannot zero a node).
    verification_reputation_penalty: int = Field(default=20, ge=0, le=100)
    verification_reputation_daily_cap: int = Field(default=40, ge=0, le=100)
    #: Secrets used to key the sample MAC. Left unset, the sampler falls back to
    #: the API-key pepper (already mandatory in production), so an operator does
    #: not have to add a secret to get an unpredictable sample. Set this to
    #: separate the sampling key from key hashing (documented in
    #: ``KEY_INVENTORY.md``); in development with no pepper an ephemeral key is
    #: generated, which makes the sample unguessable but not reproducible across
    #: restarts (``verification_decision`` notes that in its audit record).
    verification_sample_key: str | None = None
    #: Upper bound on redundant executions dispatched per UTC day. Every sampled
    #: job costs a second inference the platform pays for, so the sample rate is
    #: capped even when traffic is high (checklist 6.1).
    verification_daily_cap: int = Field(default=500, ge=0, le=100_000)
    #: Ceiling on what one shadow execution can earn. The amount is the compute
    #: share of that run's own token counts, funded from platform revenue; the cap
    #: bounds a self-reported token count (5 credits = $0.05 at the peg).
    verification_payout_cap_micro: int = Field(default=5_000_000, ge=0)
    #: How long a worker keeps encrypted per-token records for challenge
    #: opening. Part 3 §3 default is 24 hours.
    transcript_retention_seconds: int = Field(default=86_400, ge=60, le=7 * 86_400)
    # ── Known-answer canaries (C8/V2b) ─────────────────────────────────────
    # A canary probe is a temperature-0 prompt whose accepted output hash was
    # recorded by at least two independent trusted engines. A node that returns
    # a different hash is re-probed with a different canary; only the repeated
    # failure counts, and only for a probe with two independent sources. No
    # majority is involved, so a canary cannot frame an honest node.
    canary_interval_seconds: int = Field(default=600, ge=30, le=86_400)
    #: Deterministic sweep (C10/D1): every eligible node is probed once per
    #: interval, staggered by up to this fraction of it so a sweep is not a
    #: thundering herd. The node's ``canary_next_due`` is persisted, so a
    #: restart does not reset the schedule. Worst-case detection latency is
    #: ``interval * (1 + fraction) + tick``, where the sweep tick is
    #: ``interval // 6`` (at most 60 s): 660 s + 60 s = 720 s at the defaults.
    canary_jitter_fraction: float = Field(default=0.1, ge=0.0, le=0.5)
    canary_reprobe_attempts: int = Field(default=2, ge=2, le=3)
    #: How long a confirmation re-probe stays owed when the worker is between
    #: parks. The obligation is a persisted run row with ``due_at`` and
    #: ``expires_at`` and is handed over at the node's next park; if the window
    #: elapses first, the node is recorded ``unverifiable_for_confirmation`` and
    #: penalised nothing. 0 derives three canary intervals (the default 1800 s),
    #: so a window always spans several scheduled probes.
    canary_confirmation_window_seconds: int = Field(default=0, ge=0, le=86_400)
    canary_max_tokens: int = Field(default=16, ge=1, le=256)
    #: C10/C-PRIV: the same node is not asked the same probe within this window.
    #: 24 h keeps the default 600 s schedule from cycling one small bank brick
    #: by brick; if the bank is smaller than the schedule's needs, selection
    #: reuses the oldest probe and audits ``canary.cooldown_relaxed`` rather than
    #: skipping the probe (D1's detection bound must not weaken).
    canary_probe_cooldown_seconds: int = Field(default=86_400, ge=0, le=2_592_000)
    #: Extra runs in flight per canary dispatch; 0 disables the background loop
    #: (the registration canary and the admin route still work).
    canary_dispatch_batch: int = Field(default=4, ge=0, le=32)

    # ── Security posture ───────────────────────────────────────────────────
    require_tls: bool = True
    allow_simulated_attestation: bool = True
    allow_dev_stub_backend: bool = True
    payment_provider: Literal["fake", "paystack"] = "fake"
    # ── Live credit purchases (money in) ────────────────────────────────────
    # Off by default, and independent of `payment_provider`: having a provider
    # key configured must not start moving money on its own. While this is off
    # a correctly-signed Paystack webhook is refused before the ledger write, so
    # turning it on is a deliberate, reviewable deploy. The development fake
    # provider is unaffected — it is how the billing tests run.
    payments_live: bool = False
    #: The console's simulated-checkout seam. Development only: it credits an
    #: account without a provider, so staging (a real deployment with real
    #: data) is refused at boot just like production. See ``_validate``.
    fake_checkout: bool = False
    #: Accounts allowed to make a real purchase, comma-separated. Empty means
    #: nobody: the allowlist is the blast-radius control for the owner's live
    #: test, and production refuses to boot with the flag on and this empty.
    payments_live_allowlist: str = ""
    #: Ceilings, in micro-credits (1 credit = 1e6). A single purchase above the
    #: per-transaction cap is refused, and the sum of credited purchases in the
    #: current UTC day may not exceed the daily cap. Both are checked at the
    #: webhook, before the ledger write, so a replayed event cannot spend the
    #: day's budget twice.
    #: 1 credit = 1e6 micro = $0.01, so these defaults are $50 per purchase and
    #: $200 for the UTC day.
    payments_live_max_purchase_micro: int = Field(default=5_000_000_000, ge=1)
    payments_live_daily_cap_micro: int = Field(default=20_000_000_000, ge=1)
    enable_tcdn_burn: bool = False
    burn_legal_review_ack: bool = False
    allowed_origin_hosts: tuple[str, ...] = ()

    # A deployment is considered to have the AI environment meaningfully
    # configured when at least one coordindator secret source is present. This is
    # used by the host app to decide whether to mount the /api/ai/v1 routes and
    # run AI_TABLES_DDL when APP_ENV=production.
    @property
    def has_secret_source(self) -> bool:
        return bool(
            self.coordinator_key_file
            or self.coordinator_keyring_json
            or self.api_key_pepper
        )

    # ── P2P ────────────────────────────────────────────────────────────────
    max_model_bytes: int = Field(default=400 * 1024**3, ge=1)
    max_shard_bytes: int = Field(default=256 * 1024**2, ge=1)
    shard_fetch_concurrency: int = Field(default=8, ge=1, le=64)
    shard_fetch_attempts: int = Field(default=3, ge=1, le=10)
    seeder_quota_bytes: int = Field(default=200 * 1024**3, ge=1)
    seeder_payout_delay_seconds: int = Field(default=86400, ge=0)
    seeder_pair_cap_bytes: int = Field(default=50 * 1024**3, ge=1)

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def unknown_tokenizer_policy(self) -> Literal["refuse", "experimental"]:
        return self.gateway_unknown_tokenizer

    @property
    def in_process_stores_allowed(self) -> bool:
        """Whether per-process nonce/replay/rate-limit state is acceptable.

        Unset means "the environment's default": refused in production, allowed
        everywhere else. Setting it explicitly overrides that, so a
        single-instance production deployment can opt in knowingly.
        """
        if self.allow_in_process_stores is not None:
            return self.allow_in_process_stores
        return not self.is_production

    @property
    def payments_live_accounts(self) -> frozenset[str]:
        """Parsed allowlist. Kept as a string field so an env var is just a
        comma-separated list, not JSON."""
        return frozenset(
            part.strip()
            for part in self.payments_live_allowlist.split(",")
            if part.strip()
        )

    @model_validator(mode="after")
    def _validate(self) -> AISettings:
        if self.canary_confirmation_window_seconds == 0:
            self.canary_confirmation_window_seconds = 3 * max(
                30, int(self.canary_interval_seconds)
            )
        total = self.compute_share_pct + self.seeder_share_pct + self.platform_share_pct
        if total != 100:
            raise ValueError(
                "compute/seeder/platform share percentages must sum to exactly 100 "
                f"(got {total})"
            )
        if self.fake_checkout and self.environment != "development":
            # Not folded into the production problem list below: staging is a
            # first-class environment with real data, and the seam it enables
            # mints credits without a provider. Development is the only place
            # this can ever be on.
            raise ValueError(
                "TCDN_AI_FAKE_CHECKOUT is development-only "
                f"(environment is '{self.environment}'): the simulated "
                "checkout credits an account without a payment provider"
            )
        if self.is_production:
            problems: list[str] = []
            if not self.require_tls:
                problems.append("TCDN_AI_REQUIRE_TLS must be true in production")
            if self.allow_simulated_attestation:
                problems.append(
                    "TCDN_AI_ALLOW_SIMULATED_ATTESTATION must be false in production"
                )
            if self.allow_dev_stub_backend:
                problems.append(
                    "TCDN_AI_ALLOW_DEV_STUB_BACKEND must be false in production"
                )
            if self.payment_provider == "fake":
                problems.append(
                    "TCDN_AI_PAYMENT_PROVIDER must not be 'fake' in production"
                )
            if self.payments_live:
                if self.payment_provider != "paystack":
                    problems.append(
                        "TCDN_AI_PAYMENTS_LIVE requires "
                        "TCDN_AI_PAYMENT_PROVIDER=paystack"
                    )
                if not self.payments_live_accounts:
                    problems.append(
                        "TCDN_AI_PAYMENTS_LIVE requires "
                        "TCDN_AI_PAYMENTS_LIVE_ALLOWLIST (empty means nobody)"
                    )
                if (
                    self.payments_live_max_purchase_micro
                    > self.payments_live_daily_cap_micro
                ):
                    problems.append(
                        "TCDN_AI_PAYMENTS_LIVE_MAX_PURCHASE_MICRO must not exceed "
                        "TCDN_AI_PAYMENTS_LIVE_DAILY_CAP_MICRO"
                    )
            if not self.api_key_pepper:
                problems.append("TCDN_AI_API_KEY_PEPPER must be set in production")
            # Audit V-12. Only binding when the feature is on: a CDN deployment
            # that does not mount TCDN-AI must not be refused a boot — or log
            # anything above debug — because an AI-only requirement is unmet.
            if (
                ai_flag_enabled()
                and not self.in_process_stores_allowed
                and not os.environ.get("REDIS_URL", "").strip()
            ):
                problems.append(
                    "REDIS_URL must be set in production (or "
                    "TCDN_AI_ALLOW_IN_PROCESS_STORES=true to accept "
                    "per-process nonce/replay/rate-limit state)"
                )
            if not self.coordinator_key_file and not self.coordinator_keyring_json:
                problems.append(
                    "TCDN_AI_COORDINATOR_KEY_FILE or TCDN_AI_COORDINATOR_KEYRING_JSON must "
                    "supply the coordinator keyring in production"
                )
            if self.signup_allow_auto_verified and os.environ.get(
                "STAGING_DEPLOYMENT", ""
            ).strip().lower() not in {"1", "true", "yes"}:
                problems.append(
                    "TCDN_AI_SIGNUP_ALLOW_AUTO_VERIFIED is staging-only "
                    "(requires STAGING_DEPLOYMENT=true)"
                )
            if self.enable_tcdn_burn and not self.burn_legal_review_ack:
                problems.append(
                    "TCDN_AI_ENABLE_TCDN_BURN requires TCDN_AI_BURN_LEGAL_REVIEW_ACK=true "
                    "(legal/tax review) in production"
                )
            if problems:
                raise ValueError(
                    "insecure TCDN-AI production config: " + "; ".join(problems)
                )
        return self

    def is_ai_enabled_for_host(
        self, host_env: str, *, env: Mapping[str, str] | None = None
    ) -> bool:
        """Feature-flag decision used by the host app (main.py).

        The gate is ENABLE_TCDN_AI (default off). When off, the host app does not
        mount the /api/ai/v1 routes or run AI_TABLES_DDL.

        When the host app is in production, we also refuse to enable the AI routes
        unless the AI environment is actually configured: if TCDN_AI_ENVIRONMENT is
        absent or still development, the host app treats that as a misconfigured
        production deployment and keeps AI routes off rather than silently falling
        back to development defaults.
        """
        if not ai_flag_enabled(env):
            return False
        if host_env == "production":
            if self.environment != "production":
                return False
            if not self.has_secret_source:
                return False
        return True

    def pull_redis_url(self, host_env: Mapping[str, str] | None = None) -> str:
        """The dedicated pull-store URL, or "" when it cannot be resolved."""
        source = os.environ if host_env is None else host_env
        return str(self.redis_url or source.get("TCDN_AI_REDIS_URL", "")).strip()

    @property
    def pull_shared_pool_size(self) -> int:
        """The non-blocking pull pool in one process. One per parked request.

        Measured, not guessed: with 40 parks and a 10-connection side pool, a
        real two-process run had only 36 of 40 parks reach the nonce stage
        inside the parks' own 10 s window — every park also needs the side pool
        before and after its blocking pop, so a smaller pool serialises the
        fleet behind itself. Sized to the park pool, the same run parks all 40.
        The cost is that both pools count against the connection budget.
        """
        return max(1, self.pull_park_pool_size)

    def pull_redis_budget(self, web_concurrency: int) -> int:
        """Every connection this fleet may open against one Redis server.

        C6b/A2: a budget that only counted the two pull pools permitted exactly
        the failure it was supposed to prevent. The frame client borrowed the
        park pool, the CDN client and the two synchronous twins were uncounted,
        and no pool had a hard cap — 133 clients appeared against a "50"
        budget. The formula now counts every pool that exists in a process:

        ``(park + shared + frames + app + 2 * twin) * WEB_CONCURRENCY + reserve``

        Every term is a hard ``max_connections`` on a real pool, so the total is
        enforced by construction; the mount decision refuses a deployment whose
        total exceeds the server cap instead of discovering it under load.
        """
        per_process = (
            self.pull_park_pool_size
            + self.pull_shared_pool_size
            + self.pull_frame_pool_size
            + self.redis_app_pool_size
            + 2 * self.redis_twin_pool_size
        )
        return per_process * max(1, web_concurrency) + self.redis_reserved_shared

    def pull_redis_budget_problem(self, web_concurrency: int) -> str | None:
        """Why the fleet's pull budget does not fit, or None when it does."""
        used = self.pull_redis_budget(web_concurrency)
        if used <= self.redis_max_connections:
            return None
        return (
            "(TCDN_AI_PULL_PARK_POOL_SIZE + TCDN_AI_PULL_PARK_POOL_SIZE + "
            "TCDN_AI_PULL_FRAME_POOL_SIZE + TCDN_AI_REDIS_APP_POOL_SIZE + "
            "2 * TCDN_AI_REDIS_TWIN_POOL_SIZE) * WEB_CONCURRENCY + "
            "TCDN_AI_REDIS_RESERVED_SHARED exceeds "
            "TCDN_AI_REDIS_MAX_CONNECTIONS "
            f"({used} > {self.redis_max_connections}). Lower "
            "TCDN_AI_PULL_PARK_POOL_SIZE or raise "
            "TCDN_AI_REDIS_MAX_CONNECTIONS"
        )

    def verification_sampling_secret(self) -> bytes:
        """Key material for the redundant-execution sample (never leaves the coordinator)."""
        if self.verification_sample_key:
            return b"tcdn-ai/verification/sample-key/v1:" + (
                self.verification_sample_key.encode("utf-8")
            )
        return self.pepper_bytes()

    def pepper_bytes(self) -> bytes:
        """API-key pepper. Dev-only ephemeral fallback, production enforced above."""
        if self.api_key_pepper:
            return self.api_key_pepper.encode("utf-8")
        if self.is_production:  # pragma: no cover - validator already rejects
            raise RuntimeError("api key pepper missing in production")
        pepper = os.urandom(32).hex()
        logger.warning(
            "TCDN_AI_API_KEY_PEPPER unset — generated an ephemeral development "
            "pepper; API keys will not survive a restart"
        )
        return pepper.encode("utf-8")


@lru_cache
def get_ai_settings() -> AISettings:
    return AISettings()
