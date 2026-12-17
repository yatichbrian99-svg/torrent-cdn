"""Persistence for the coordinator.

Two implementations of the same ``Store`` protocol:

* ``PostgresStore`` — production. Parameterised SQL only; money-affecting writes
  run inside a transaction, and holds take a per-account advisory lock so two
  concurrent placements cannot overdraw the same balance.
* ``MemoryStore`` — tests and local development **only**. It refuses to be
  constructed when ``TCDN_AI_ENVIRONMENT=production`` and is documented as a
  test double, never a silent fallback.

DDL is additive and idempotent, matching the repo's existing startup-migration
style (``CREATE TABLE IF NOT EXISTS`` / ``ALTER TABLE ... IF NOT EXISTS``).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from asyncpg.exceptions import CheckViolationError, UniqueViolationError

from .config import AISettings
from .errors import (
    ConflictError,
    InsufficientCredits,
    NotFoundError,
    UnavailableError,
    ValidationError,
)
from .ledger import (
    PLATFORM_REVENUE,
    SEEDER_POOL,
    Ledger,
    Split,
    account_credits,
    assert_credit_debit_is_inference,
    compute_earnings,
    split_amounts,
)

AI_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS ai_accounts (
    account_id UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    price_lock_until BIGINT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS ai_api_keys (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id UUID NOT NULL REFERENCES ai_accounts(account_id) ON DELETE CASCADE,
    key_hash TEXT NOT NULL UNIQUE,
    prefix VARCHAR(24) NOT NULL,
    scopes TEXT[] NOT NULL DEFAULT '{inference}',
    pepper_id VARCHAR(16) NOT NULL DEFAULT 'v1',
    status VARCHAR(16) NOT NULL DEFAULT 'active',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    last_used_at TIMESTAMP WITH TIME ZONE,
    revoked_at TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_ai_api_keys_account ON ai_api_keys(account_id);

CREATE TABLE IF NOT EXISTS ai_nodes (
    node_id VARCHAR(64) PRIMARY KEY,
    owner_id UUID,
    identity_public_key TEXT NOT NULL,
    identity_key_id VARCHAR(64) NOT NULL,
    session_public_key TEXT NOT NULL,
    node_type VARCHAR(16) NOT NULL DEFAULT 'compute',
    models TEXT[] NOT NULL DEFAULT '{}',
    gpu_model VARCHAR(64) NOT NULL DEFAULT 'unknown',
    vram_gb INTEGER NOT NULL DEFAULT 0,
    region VARCHAR(64) NOT NULL DEFAULT 'unknown',
    price_micro_per_mtok BIGINT NOT NULL DEFAULT 0,
    confidentiality VARCHAR(16) NOT NULL DEFAULT 'none',
    attestation_verdict VARCHAR(16),
    attestation_expires_at BIGINT,
    attestation_ref TEXT,
    reputation INTEGER NOT NULL DEFAULT 50,
    load_percent INTEGER NOT NULL DEFAULT 0,
    latency_ms_p95 INTEGER NOT NULL DEFAULT 200,
    healthy BOOLEAN NOT NULL DEFAULT TRUE,
    suspended BOOLEAN NOT NULL DEFAULT FALSE,
    software_version VARCHAR(32),
    endpoint TEXT,
    -- How the coordinator reaches the node: 'push' (dial the endpoint) or
    -- 'pull' (the node parks a request; C3). Default keeps old rows push.
    transport VARCHAR(16) NOT NULL DEFAULT 'push',
    last_heartbeat BIGINT,
    settled_jobs INTEGER NOT NULL DEFAULT 0,
    overclaim_events INTEGER NOT NULL DEFAULT 0,
    mismatch_events INTEGER NOT NULL DEFAULT 0,
    review_reason TEXT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ai_jobs (
    job_id VARCHAR(64) PRIMARY KEY,
    account_id UUID NOT NULL,
    node_id VARCHAR(64),
    model VARCHAR(128) NOT NULL,
    manifest_hash CHAR(64) NOT NULL,
    status VARCHAR(16) NOT NULL,
    tier VARCHAR(16) NOT NULL,
    confidentiality VARCHAR(16) NOT NULL,
    max_tokens INTEGER NOT NULL,
    max_price_micro BIGINT,
    prompt_tokens_estimate INTEGER NOT NULL DEFAULT 0,
    ticket_hash CHAR(64),
    hold_micro BIGINT NOT NULL DEFAULT 0,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    total_micro BIGINT NOT NULL DEFAULT 0,
    compute_micro BIGINT NOT NULL DEFAULT 0,
    seeder_micro BIGINT NOT NULL DEFAULT 0,
    platform_micro BIGINT NOT NULL DEFAULT 0,
    price_effective_from BIGINT,
    input_micro_per_mtok BIGINT,
    output_micro_per_mtok BIGINT,
    split_compute_pct INTEGER,
    split_seeder_pct INTEGER,
    split_platform_pct INTEGER,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    settled_at TIMESTAMP WITH TIME ZONE,
    dispute_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_jobs_account ON ai_jobs(account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_jobs_status ON ai_jobs(status);
-- Canonical tokenizer shadow measurements (Phase B2). Nullable on purpose: a
-- job placed before these columns existed, or for a model with no verified
-- profile, has no canonical count, and "unknown" must never read as zero.
-- They are recorded next to the billing numbers and never feed back into them.
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS tokenizer_id TEXT;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS profile_hash TEXT;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS shadow_prompt_tokens INTEGER;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS shadow_output_tokens INTEGER;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS shadow_delta_prompt INTEGER;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS shadow_delta_output INTEGER;
CREATE INDEX IF NOT EXISTS idx_ai_jobs_tokenizer ON ai_jobs(tokenizer_id, profile_hash);
-- K2: the authoritative record that a job left the coordinator. NULL means the
-- job never reached a worker and may be abandoned; set once, atomically, before
-- the first byte is sent (gateway) or before the ticket is returned (direct).
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS dispatched_at TIMESTAMP WITH TIME ZONE;
-- C10/R9: whether this job's plaintext passed through the coordinator's own
-- gateway, and so whether the gateway's measurement is the output authority.
-- A direct/SDK placement has no such measurement and keeps the receipt.
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS via_gateway BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS ai_holds (
    job_id VARCHAR(64) PRIMARY KEY,
    account_id UUID NOT NULL,
    amount_micro BIGINT NOT NULL CHECK (amount_micro > 0),
    status VARCHAR(16) NOT NULL DEFAULT 'open',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ai_holds_account_status ON ai_holds(account_id, status);

CREATE TABLE IF NOT EXISTS ai_ledger_entries (
    entry_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    debit_account TEXT NOT NULL,
    credit_account TEXT NOT NULL,
    amount_micro BIGINT NOT NULL CHECK (amount_micro > 0),
    idempotency_key TEXT NOT NULL UNIQUE,
    kind VARCHAR(32) NOT NULL,
    job_id VARCHAR(64),
    created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_ledger_accounts ON ai_ledger_entries(debit_account, credit_account);
-- C10: every ledger read in the invariant check is by (job_id, kind), and
-- without this index that check did three sequential scans per settled job.
-- At 41k jobs / 123k entries it ran 35+ minutes without finishing and the
-- 110-minute detection soak never wrote its report.
CREATE INDEX IF NOT EXISTS idx_ai_ledger_job ON ai_ledger_entries(job_id, kind);
-- C13/Y1: a job can have at most one settlement posting per split kind,
-- whatever code path or idempotency key tries to write it.
CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_ledger_one_settlement_per_job_kind
    ON ai_ledger_entries(job_id, kind)
    WHERE kind IN ('job_compute', 'job_seeder', 'job_platform');

CREATE TABLE IF NOT EXISTS ai_receipts (
    id BIGSERIAL PRIMARY KEY,
    job_id VARCHAR(64) NOT NULL,
    -- 'gateway' is the gateway's OWN token measurement of the completion it
    -- held in plaintext (checklist: gateway-mode billing authority). It is not
    -- client-supplied: only Coordinator.submit_gateway_measurement writes it.
    kind VARCHAR(8) NOT NULL CONSTRAINT ai_receipts_kind_check
        CHECK (kind IN ('worker', 'client', 'gateway')),
    node_id VARCHAR(64),
    body JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    UNIQUE (job_id, kind)
);

CREATE TABLE IF NOT EXISTS ai_attestations (
    id BIGSERIAL PRIMARY KEY,
    node_id VARCHAR(64) NOT NULL,
    platform VARCHAR(16) NOT NULL,
    status VARCHAR(16) NOT NULL,
    verifier VARCHAR(32) NOT NULL,
    session_key_sha256 CHAR(64) NOT NULL,
    evidence_hash CHAR(64) NOT NULL,
    verdict_hash CHAR(64),
    issued_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ai_attestations_node ON ai_attestations(node_id, created_at DESC);

CREATE TABLE IF NOT EXISTS ai_models (
    model_id VARCHAR(128) PRIMARY KEY,
    name VARCHAR(128) NOT NULL,
    format VARCHAR(32) NOT NULL,
    manifest_hash CHAR(64) NOT NULL,
    size_bytes BIGINT NOT NULL,
    required_vram_gb INTEGER NOT NULL,
    license_note TEXT,
    allowlisted BOOLEAN NOT NULL DEFAULT FALSE,
    price_class VARCHAR(16) NOT NULL DEFAULT 'small',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS ai_model_prices (
    id BIGSERIAL PRIMARY KEY,
    model_id VARCHAR(128) NOT NULL REFERENCES ai_models(model_id) ON DELETE CASCADE,
    input_micro_per_mtok BIGINT NOT NULL,
    output_micro_per_mtok BIGINT NOT NULL,
    effective_from BIGINT NOT NULL,
    launch_pricing BOOLEAN NOT NULL DEFAULT TRUE,
    UNIQUE (model_id, effective_from)
);

CREATE TABLE IF NOT EXISTS ai_transfer_receipts (
    id BIGSERIAL PRIMARY KEY,
    downloader_id VARCHAR(64) NOT NULL,
    seeder_id VARCHAR(64) NOT NULL,
    shard_sha256 CHAR(64) NOT NULL,
    bytes BIGINT NOT NULL CHECK (bytes > 0),
    downloader_signature TEXT NOT NULL,
    seeder_signature TEXT NOT NULL,
    verified BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    UNIQUE (downloader_id, seeder_id, shard_sha256, bytes)
);

CREATE TABLE IF NOT EXISTS ai_payouts (
    id BIGSERIAL PRIMARY KEY,
    period_start BIGINT NOT NULL,
    period_end BIGINT NOT NULL,
    node_id VARCHAR(64) NOT NULL,
    component VARCHAR(16) NOT NULL,
    amount_micro BIGINT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    UNIQUE (period_start, period_end, node_id, component)
);

-- One row per free-credit identity. ``email_hash`` is the canonical identity
-- (plus-tags and Gmail dots removed) and is unique, so a second account from
-- the same inbox cannot claim a second grant even from a different network or
-- device. ``device_hash``, ``email_domain`` and ``granted_at`` feed the
-- velocity counters; nothing here holds a raw address, IP or device id.
CREATE TABLE IF NOT EXISTS ai_signup_grants (
    account_id UUID PRIMARY KEY,
    ip_hash TEXT NOT NULL,
    email_hash TEXT NOT NULL DEFAULT '',
    device_hash TEXT NOT NULL DEFAULT '',
    email_domain TEXT NOT NULL DEFAULT '',
    granted_at BIGINT NOT NULL
);
-- Upgrades of a database created before the abuse columns existed.
ALTER TABLE ai_signup_grants ADD COLUMN IF NOT EXISTS email_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE ai_signup_grants ADD COLUMN IF NOT EXISTS device_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE ai_signup_grants ADD COLUMN IF NOT EXISTS email_domain TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_ai_signup_grants_ip ON ai_signup_grants(ip_hash, granted_at);
CREATE INDEX IF NOT EXISTS idx_ai_signup_grants_device ON ai_signup_grants(device_hash, granted_at);
CREATE INDEX IF NOT EXISTS idx_ai_signup_grants_domain ON ai_signup_grants(email_domain, granted_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_signup_grants_identity ON ai_signup_grants(email_hash) WHERE email_hash <> '';

-- Idempotency-Key replay store for creation requests (checklist 2.5). The
-- response is the ORIGINAL reply, kept so a retry after a lost response gets
-- the same job instead of a second hold. A row with response IS NULL is a
-- request still in flight: a concurrent retry gets 409, never a duplicate.
CREATE TABLE IF NOT EXISTS ai_idempotency (
    account_id UUID NOT NULL,
    scope VARCHAR(32) NOT NULL,
    idem_key VARCHAR(128) NOT NULL,
    request_hash CHAR(64) NOT NULL,
    response JSONB,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    PRIMARY KEY (account_id, scope, idem_key)
);

-- Redundant-execution bookkeeping (checklist 6.1). Kept out of ai_jobs on
-- purpose: a verification run has no hold, no settlement and no money, and the
-- job table's columns are all about those.
CREATE TABLE IF NOT EXISTS ai_verifications (
    job_id VARCHAR(64) PRIMARY KEY,
    account_id UUID NOT NULL,
    primary_node_id VARCHAR(64) NOT NULL,
    verification_job_id VARCHAR(64) NOT NULL UNIQUE,
    verification_node_id VARCHAR(64) NOT NULL,
    status VARCHAR(24) NOT NULL,
    outcome VARCHAR(16),
    faulty_node_id VARCHAR(64),
    ticket JSONB,
    shadow_output_sha256 CHAR(64),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    completed_at TIMESTAMP WITH TIME ZONE
);

-- Upgrades of a database created before these columns existed. Creating the
-- table above is a no-op there, so the columns are added explicitly
-- (idempotent, and cheap enough to run on every start).
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS ticket JSONB;
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS shadow_output_sha256 CHAR(64);
-- V2: a disagreement between the primary and the verifier escalates to a third
-- execution on a node distinct by node id AND owner. Kept beside the second
-- run so the comparison reads one row, and nullable because a job that agrees
-- (or has no eligible third node) never has one.
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS tertiary_job_id VARCHAR(64);
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS tertiary_node_id VARCHAR(64);
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS tertiary_ticket JSONB;
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS tertiary_output_sha256 CHAR(64);
--: Why the record ended the way it did (inconclusive reason, or the skip
--: reason for a non-deterministic request). NULL on the ordinary paths.
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS reason VARCHAR(48);
--: True when pairing had to exclude by node id only because a chosen node has
--: no owner_id. Recorded rather than assumed away.
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS owner_unknown BOOLEAN NOT NULL DEFAULT FALSE;
CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_verifications_tertiary
    ON ai_verifications (tertiary_job_id) WHERE tertiary_job_id IS NOT NULL;

-- Billing-integrity columns on ai_nodes (node overclaim review). A database
-- created before them keeps its rows and gains the columns empty.
ALTER TABLE ai_nodes ADD COLUMN IF NOT EXISTS settled_jobs INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ai_nodes ADD COLUMN IF NOT EXISTS overclaim_events INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ai_nodes ADD COLUMN IF NOT EXISTS mismatch_events INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ai_nodes ADD COLUMN IF NOT EXISTS review_reason TEXT;
-- Transport is a new registration field (C2/P1). Old rows are push nodes,
-- which is exactly what they behaved as before the column existed.
ALTER TABLE ai_nodes ADD COLUMN IF NOT EXISTS transport VARCHAR(16) NOT NULL DEFAULT 'push';
--: C10/D1: persisted canary schedule, so a restart does not reset it.
ALTER TABLE ai_nodes ADD COLUMN IF NOT EXISTS canary_next_due BIGINT;

-- The receipt table gained the 'gateway' kind. An older database has the
-- two-value CHECK, so it is replaced (the constraint is named, not implicit).
ALTER TABLE ai_receipts DROP CONSTRAINT IF EXISTS ai_receipts_kind_check;
ALTER TABLE ai_receipts ADD CONSTRAINT ai_receipts_kind_check
    CHECK (kind IN ('worker', 'client', 'gateway'));

-- Operator switches that must survive a restart and be visible to every
-- coordinator instance (checklist 5.9). The value is JSON so a switch can carry
-- its own reason and the identity that set it.
CREATE TABLE IF NOT EXISTS ai_controls (
    name VARCHAR(64) PRIMARY KEY,
    value JSONB NOT NULL,
    updated_by TEXT,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ai_audit_log (
    id BIGSERIAL PRIMARY KEY,
    event VARCHAR(64) NOT NULL,
    actor VARCHAR(128),
    subject VARCHAR(128),
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Checkout intents. A row is written BEFORE the provider is asked to take
-- money, and it is the only thing that decides what a later charge is worth:
-- the pack's credit_micro and the exact amount/currency/account the charge was
-- initialised for. Crediting from the webhook's own amount is what allowed a
-- currency mismatch to credit nothing (KES initialised, USD required) or, if
-- relabelled, 130x too much. amount_minor is the provider's smallest unit.
CREATE TABLE IF NOT EXISTS ai_checkouts (
    reference VARCHAR(96) PRIMARY KEY,
    account_id UUID NOT NULL,
    pack_id VARCHAR(32) NOT NULL,
    credit_micro BIGINT NOT NULL,
    currency CHAR(3) NOT NULL,
    amount_minor BIGINT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    credited_micro BIGINT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    credited_at TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS ai_checkouts_account_idx
    ON ai_checkouts (account_id, created_at DESC);

-- C8/V2: executions beyond the tertiary tie-breaker. One JSON array so the
-- comparison reads every run of a sampled job together; entries are
-- {job_id, node_id, ticket, output_sha256}.
ALTER TABLE ai_verifications ADD COLUMN IF NOT EXISTS extra_runs JSONB NOT NULL DEFAULT '[]'::jsonb;

-- C8/V2b: known-answer canaries. ``hashes`` maps an accepted output SHA-256 to
-- the independent trusted engine ids that produced it; a probe is confirmed
-- only when one hash has two distinct sources.
CREATE TABLE IF NOT EXISTS ai_canary_probes (
    model_id VARCHAR(128) NOT NULL,
    probe_id VARCHAR(32) NOT NULL,
    messages JSONB NOT NULL,
    max_tokens INTEGER NOT NULL,
    hashes JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    PRIMARY KEY (model_id, probe_id)
);
CREATE TABLE IF NOT EXISTS ai_canary_runs (
    job_id VARCHAR(64) PRIMARY KEY,
    node_id VARCHAR(64) NOT NULL,
    model_id VARCHAR(128) NOT NULL,
    probe_id VARCHAR(32) NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    parent_job_id VARCHAR(64),
    status VARCHAR(24) NOT NULL,
    ticket JSONB,
    output_sha256 CHAR(64),
    reason VARCHAR(64),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    completed_at TIMESTAMP WITH TIME ZONE,
    due_at TIMESTAMP WITH TIME ZONE,
    expires_at TIMESTAMP WITH TIME ZONE
);
-- C10: a confirmation re-probe is an obligation, not a best-effort handoff.
-- ``due_at`` is when it became owed (its next park) and ``expires_at`` bounds
-- how long it may wait for one; a scheduled run with an expiry is an obligation.
ALTER TABLE ai_canary_runs ADD COLUMN IF NOT EXISTS due_at TIMESTAMP WITH TIME ZONE;
ALTER TABLE ai_canary_runs ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP WITH TIME ZONE;
CREATE INDEX IF NOT EXISTS idx_ai_canary_runs_node
    ON ai_canary_runs(node_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_canary_runs_expiry
    ON ai_canary_runs(expires_at)
    WHERE status = 'scheduled' AND expires_at IS NOT NULL;

-- C10/C-PRIV: rotation. A retired probe stays in the registry (historical runs
-- still resolve) but is never selected again; ``use_count`` makes reuse visible.
ALTER TABLE ai_canary_probes ADD COLUMN IF NOT EXISTS retired BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE ai_canary_probes ADD COLUMN IF NOT EXISTS use_count INTEGER NOT NULL DEFAULT 0;
-- One row per (probe, node, use). Selection reads the recent window to enforce
-- a per-node cooldown, so the same probe is not asked twice in a row.
CREATE TABLE IF NOT EXISTS ai_canary_probe_uses (
    id BIGSERIAL PRIMARY KEY,
    model_id VARCHAR(128) NOT NULL,
    probe_id VARCHAR(32) NOT NULL,
    node_id VARCHAR(64) NOT NULL,
    used_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);
-- The table may exist from an earlier C-PRIV build without its key.
ALTER TABLE ai_canary_probe_uses ADD COLUMN IF NOT EXISTS id BIGSERIAL;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'ai_canary_probe_uses'::regclass AND contype = 'p'
    ) THEN
        ALTER TABLE ai_canary_probe_uses ADD PRIMARY KEY (id);
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_ai_canary_probe_uses_node
    ON ai_canary_probe_uses(model_id, node_id, used_at DESC);

-- C8/V2c: one row per confirmed failure (a strike). A strike's weight decays
-- with age, so the suspension decision reads timestamps instead of a counter;
-- the daily reputation cap is the sum of ``reputation_delta`` for today.
CREATE TABLE IF NOT EXISTS ai_verification_penalties (
    id BIGSERIAL PRIMARY KEY,
    node_id VARCHAR(64) NOT NULL,
    kind VARCHAR(24) NOT NULL,
    model_id VARCHAR(128),
    job_id VARCHAR(64),
    reason VARCHAR(64) NOT NULL,
    reputation_delta INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ai_verification_penalties_node
    ON ai_verification_penalties(node_id, created_at DESC);
"""


# ── records ─────────────────────────────────────────────────────────────────


logger = logging.getLogger(__name__)


@dataclass
class ApiKeyRecord:
    account_id: str
    key_hash: str
    prefix: str
    scopes: tuple[str, ...] = ("inference",)
    pepper_id: str = "v1"
    status: str = "active"
    created_at: int = 0
    last_used_at: int | None = None
    #: Opaque id the console uses to revoke a key without ever handling its hash.
    key_id: str | None = None
    revoked_at: int | None = None


@dataclass
class NodeRecord:
    node_id: str
    owner_id: str | None
    identity_public_key: str
    identity_key_id: str
    session_public_key: str
    node_type: str = "compute"
    models: list[str] = field(default_factory=list)
    gpu_model: str = "unknown"
    vram_gb: int = 0
    region: str = "unknown"
    price_micro_per_mtok: int = 0
    confidentiality: str = "none"
    attestation_verdict: str | None = None
    attestation_expires_at: int | None = None
    attestation_ref: str | None = None
    reputation: int = 50
    load: float = 0.0
    latency_ms_p95: int = 200
    healthy: bool = True
    suspended: bool = False
    software_version: str = "0.1.0"
    endpoint: str = ""
    #: `push` or `pull`; see models.WorkerRegistrationPayload.transport.
    transport: str = "push"
    last_heartbeat: int | None = None
    # Billing-integrity counters. ``settled_jobs`` is the denominator, so one
    # bad job on a busy node cannot trip the review threshold on its own.
    settled_jobs: int = 0
    overclaim_events: int = 0
    mismatch_events: int = 0
    #: Set when the node is under review: pending payouts are held, not paid.
    review_reason: str | None = None
    #: Epoch seconds when the deterministic sweep next probes this node
    #: (C10/D1). ``None`` means never scheduled yet: probe it first.
    canary_next_due: int | None = None

    @property
    def overclaim_rate_pct(self) -> int:
        """Receipts that billed above the gateway's own count, as a percentage."""
        if self.settled_jobs <= 0:
            return 0
        return self.overclaim_events * 100 // self.settled_jobs

    @property
    def payouts_held(self) -> bool:
        return self.suspended or self.review_reason is not None

    @property
    def key_attestation_ref(self) -> str | None:
        return self.attestation_ref


@dataclass
class ClaimTarget:
    """Which record a pull claim names, and who it was handed to (C10/X4).

    ``kind`` is ``job`` (a customer job), ``verification`` (a sampled run) or
    ``canary`` (a known-answer probe). The node is the one the claim was handed
    to, already resolved for the tertiary and extra verification runs, so the
    caller never has to know which record had to be read to answer.
    """

    kind: str
    node_id: str
    status: str


@dataclass
class JobRecord:
    job_id: str
    account_id: str
    node_id: str
    model: str
    manifest_hash: str
    status: str
    tier: str
    confidentiality: str
    max_tokens: int
    max_price_micro: int
    prompt_tokens_estimate: int
    hold_micro: int
    ticket_hash: str
    price_effective_from: int
    split: Split
    input_micro_per_mtok: int = 0
    output_micro_per_mtok: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_micro: int = 0
    compute_micro: int = 0
    seeder_micro: int = 0
    platform_micro: int = 0
    created_at: int = 0
    settled_at: int | None = None
    dispute_reason: str | None = None
    #: Epoch seconds at first dispatch; ``None`` until the job leaves the
    #: coordinator. Abandonment is refused once this is set.
    dispatched_at: int | None = None
    #: True when the coordinator's gateway held this job's plaintext, so the
    #: gateway's own count of the delivered output bounds what may be billed
    #: (C10/R9). A direct/SDK placement is billed from the worker receipt.
    via_gateway: bool = False
    receipt: dict[str, Any] | None = None
    ack: dict[str, Any] | None = None


@dataclass
class VerificationRecord:
    """One redundant execution scheduled for one job.

    ``status`` is deliberately explicit rather than a boolean: "scheduled" (a
    second node was chosen), "dispatched" (the gateway actually sent it),
    "not_dispatched_sdk_mode" (the coordinator holds no plaintext and cannot
    re-run it), "completed", or a refusal reason such as
    "no_alternate_node".

    ``ticket`` holds the signed second ticket until the gateway collects it.
    It is persisted rather than held in memory so a coordinator restart between
    placement and dispatch does not silently drop the sample.
    """

    job_id: str
    account_id: str
    primary_node_id: str
    verification_job_id: str
    verification_node_id: str
    status: str
    outcome: str | None = None
    faulty_node_id: str | None = None
    created_at: int = 0
    completed_at: int | None = None
    ticket: dict[str, Any] | None = None
    #: Output hash the verification node reported. Stored as soon as it arrives
    #: so the comparison does not depend on which of the two runs finishes first.
    shadow_output_sha256: str | None = None
    #: The third execution, scheduled only when the first two disagree.
    tertiary_job_id: str | None = None
    tertiary_node_id: str | None = None
    tertiary_ticket: dict[str, Any] | None = None
    tertiary_output_sha256: str | None = None
    #: Why this record is inconclusive, or why a sampled job was not run.
    reason: str | None = None
    #: Pairing fell back to node-id-only exclusion because a node had no owner.
    owner_unknown: bool = False
    #: Executions after the tertiary tie-breaker (C8/V2a). Each entry is
    #: ``{job_id, node_id, ticket, output_sha256}``; the owner majority may need
    #: up to five executions when the first three split 2-1.
    extra_runs: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ModelRecord:
    model_id: str
    name: str
    format: str
    manifest_hash: str
    size_bytes: int
    required_vram_gb: int
    license_note: str
    allowlisted: bool
    price_class: str
    input_micro_per_mtok: int
    output_micro_per_mtok: int
    effective_from: int = 0
    launch_pricing: bool = True
    history: list[tuple[int, int, int]] = field(default_factory=list)


@dataclass
class CanaryProbeRecord:
    """A known-answer probe and the output hashes trusted engines accepted.

    ``hashes`` maps an output SHA-256 to the ids of the independent trusted
    engines that produced it. A probe is *confirmed* only when one accepted
    hash has at least two distinct sources; until then a failure is recorded
    but never penalised (C8/V2b).
    """

    model_id: str
    probe_id: str
    messages: list[dict[str, str]]
    max_tokens: int = 16
    hashes: dict[str, list[str]] = field(default_factory=dict)
    created_at: int = 0
    #: C10/C-PRIV rotation: a retired probe stays in the registry for history
    #: but is never selected again. ``use_count`` is how often it was issued.
    retired: bool = False
    use_count: int = 0

    @property
    def sources(self) -> int:
        return max((len(ids) for ids in self.hashes.values()), default=0)

    @property
    def confirmed(self) -> bool:
        return self.sources >= 2


@dataclass
class CanaryRunRecord:
    """One canary execution on one node (C8/V2b).

    ``attempt`` counts repeated probes after a failure. A first failure only
    schedules a re-probe with a *different* canary; only a repeated failure on
    a confirmed probe becomes a strike.
    """

    job_id: str
    node_id: str
    model_id: str
    probe_id: str
    attempt: int = 1
    parent_job_id: str | None = None
    status: str = "scheduled"
    ticket: dict[str, Any] | None = None
    output_sha256: str | None = None
    reason: str | None = None
    created_at: int = 0
    completed_at: int | None = None
    #: C10: present only on a persisted confirmation obligation. ``due_at`` is
    #: when the re-probe became owed; ``expires_at`` closes the window and the
    #: row is then recorded ``expired`` without a penalty.
    due_at: int = 0
    expires_at: int | None = None


@dataclass
class VerificationPenaltyRecord:
    """A confirmed failure (strike) and the reputation it actually took."""

    node_id: str
    kind: str
    reason: str
    reputation_delta: int = 0
    model_id: str | None = None
    job_id: str | None = None
    created_at: int = 0


class Store(Protocol):
    async def init(self) -> None: ...

    async def create_api_key(self, record: ApiKeyRecord) -> None: ...

    async def get_api_key(self, key_hash: str) -> ApiKeyRecord | None: ...

    async def touch_api_key(self, key_hash: str, at: int) -> None: ...

    async def list_api_keys(self, account_id: str) -> list[ApiKeyRecord]: ...

    async def revoke_api_key(self, account_id: str, key_id: str) -> bool: ...

    async def register_node(self, node: NodeRecord) -> NodeRecord: ...

    async def get_node(self, node_id: str) -> NodeRecord | None: ...

    async def list_nodes(self) -> list[NodeRecord]: ...

    async def account_price_lock(self, account_id: str) -> int | None: ...

    async def update_node_heartbeat(
        self, node_id: str, *, load: float, healthy: bool, at: int, endpoint: str = ""
    ) -> None: ...

    async def penalize_node(
        self, node_id: str, *, reputation_delta: int, suspend: bool = False
    ) -> None: ...

    async def save_attestation(self, node_id: str, **kwargs: Any) -> None: ...

    async def record_node_billing(
        self, node_id: str, *, overclaim: bool, mismatch: bool
    ) -> NodeRecord:
        """Count one settled job against a node's billing-integrity record.

        ``overclaim`` means the worker's receipt billed above the gateway's own
        count of the same completion; ``mismatch`` means the customer's ack
        disagreed with the receipt. Both are evidence for a review, not verdicts.
        """

    async def hold_node_for_review(self, node_id: str, reason: str) -> NodeRecord:
        """Suspend the node and hold its pending payouts until an operator clears it."""

    async def set_canary_due(self, node_id: str, due: int | None) -> None:
        """Persist when the next scheduled known-answer probe is due (C10/D1).

        Without this the sweep picked nodes at random each interval, so a
        cheater could go many intervals unprobed; with it every node has its
        own due time that survives a coordinator restart.
        """

    async def get_gateway_measurement(self, job_id: str) -> dict | None: ...

    async def create_job(self, job: JobRecord) -> None: ...

    async def get_job(self, job_id: str) -> JobRecord | None: ...

    async def resolve_claim_target(self, job_id: str) -> ClaimTarget | None: ...

    async def list_jobs(self, account_id: str, limit: int = 100) -> list[JobRecord]: ...

    async def count_active_jobs(self, account_id: str) -> int:
        """Jobs placed but not yet settled/expired/disputed — the concurrency cap.

        Counted from the job table rather than a separate counter so every
        instance and every process sees the same number: the cap is a property
        of the account, not of whichever coordinator took the request.
        """
        ...

    async def place_hold(
        self, job_id: str, account_id: str, amount_micro: int
    ) -> None: ...

    async def release_hold(self, job_id: str) -> None: ...

    async def reserve_idempotency(
        self, account_id: str, scope: str, idem_key: str, request_hash: str
    ) -> dict[str, Any] | None: ...

    async def complete_idempotency(
        self, account_id: str, scope: str, idem_key: str, response: dict
    ) -> None: ...

    async def clear_idempotency(
        self, account_id: str, scope: str, idem_key: str
    ) -> None: ...

    async def save_verification(self, record: VerificationRecord) -> None: ...

    async def get_verification(self, job_id: str) -> VerificationRecord | None: ...

    async def get_verification_by_shadow(
        self, verification_job_id: str
    ) -> VerificationRecord | None: ...

    async def verification_coverage(self) -> dict[str, Any]: ...

    async def update_verification(self, job_id: str, **fields: Any) -> None: ...

    async def save_canary_probe(self, probe: CanaryProbeRecord) -> None: ...

    async def get_canary_probe(
        self, model_id: str, probe_id: str
    ) -> CanaryProbeRecord | None: ...

    async def list_canary_probes(self, model_id: str) -> list[CanaryProbeRecord]: ...

    async def add_canary_observation(
        self, model_id: str, probe_id: str, output_sha256: str, source: str
    ) -> int: ...
    async def canary_probe_uses_since(
        self, model_id: str, node_id: str, since: int
    ) -> set[str]: ...
    async def set_canary_probe_retired(
        self, model_id: str, probe_id: str, retired: bool
    ) -> None: ...
    async def save_canary_run(self, run: CanaryRunRecord) -> None: ...

    async def get_canary_run(self, job_id: str) -> CanaryRunRecord | None: ...

    async def update_canary_run(self, job_id: str, **fields: Any) -> None: ...

    async def list_canary_runs(
        self,
        *,
        status: str | None = None,
        node_id: str | None = None,
        limit: int = 100,
    ) -> list[CanaryRunRecord]: ...

    async def list_expired_canary_obligations(
        self, now: int, *, limit: int = 100
    ) -> list[CanaryRunRecord]: ...

    async def mark_canary_dispatched(self, job_id: str) -> bool: ...

    async def record_verification_penalty(
        self, penalty: VerificationPenaltyRecord
    ) -> VerificationPenaltyRecord: ...

    async def list_verification_penalties(
        self, node_id: str, *, since: int = 0, limit: int = 1000
    ) -> list[VerificationPenaltyRecord]: ...

    async def save_receipt(
        self, job_id: str, kind: str, node_id: str, body: dict
    ) -> None: ...

    async def get_receipt(self, job_id: str) -> dict | None: ...

    async def get_ack(self, job_id: str) -> dict | None: ...

    async def settle_job(
        self,
        job: JobRecord,
        *,
        input_tokens: int,
        output_tokens: int,
        total_micro: int,
        dispute_reason: str | None,
    ) -> JobRecord: ...

    async def mark_job(self, job_id: str, **fields: Any) -> None: ...

    async def mark_dispatched(self, job_id: str, at: int) -> bool: ...

    async def record_shadow_prompt(
        self,
        job_id: str,
        *,
        tokenizer_id: str,
        profile_hash: str,
        prompt_tokens: int,
        delta_prompt: int,
    ) -> None: ...

    async def record_shadow_output(
        self, job_id: str, *, output_tokens: int, delta_output: int
    ) -> None: ...

    async def shadow_tokenizer_report(self) -> dict[str, Any]: ...

    async def flag_job_for_review(self, job_id: str, reason: str) -> None: ...

    async def expire_stale_jobs(self, ttl_seconds: int) -> list[str]: ...

    async def balance_micro(self, account_id: str) -> int: ...

    async def held_micro(self, account_id: str) -> int: ...

    async def credit(
        self,
        account_id: str,
        amount_micro: int,
        *,
        source: str,
        idempotency_key: str,
        kind: str,
    ) -> None: ...

    async def credited_purchases_since(self, since_epoch: int) -> int:
        """Sum of purchase credits posted at or after ``since_epoch``.

        Reads the ledger rather than a process counter so two coordinator
        instances share one daily cap, and a restart does not forget what was
        already sold.
        """
        ...

    async def ledger_has_entry(self, idempotency_key: str) -> bool:
        """True when this exact posting already happened (provider replay)."""
        ...

    async def ledger_amount(self, idempotency_key: str) -> int | None:
        """Amount posted under this idempotency key, or None if never posted.

        Used by the console to answer "is this checkout paid?" from the ledger
        rather than from a browser return URL.
        """
        ...

    async def save_checkout(
        self,
        *,
        reference: str,
        account_id: str,
        pack_id: str,
        credit_micro: int,
        currency: str,
        amount_minor: int,
    ) -> None:
        """Record the expectation for a reference before money is requested."""
        ...

    async def get_checkout(self, reference: str) -> dict[str, Any] | None:
        """The stored expectation for a reference, or None if we never minted it."""
        ...

    async def mark_checkout_credited(
        self, reference: str, *, credited_micro: int
    ) -> bool:
        """Flip a pending checkout to credited; False if it was not pending."""
        ...

    async def post_ledger(
        self,
        *,
        debit: str,
        credit: str,
        amount_micro: int,
        idempotency_key: str,
        kind: str,
        job_id: str | None = None,
    ) -> None:
        """Post one balanced entry between two arbitrary accounts.

        ``credit`` only ever credits an account's credit balance, which cannot
        express a payout into a node's earnings account (verification runs are
        funded by the platform, not by a customer). This is the general form, and
        it is what the ledger's double-entry invariant is checked against.
        """
        ...

    async def list_models(self) -> list[ModelRecord]: ...

    async def get_model(self, model_id: str) -> ModelRecord | None: ...

    async def record_signup_grant(
        self,
        account_id: str,
        ip_hash: str,
        at: int,
        *,
        email_hash: str = "",
        device_hash: str = "",
        email_domain: str = "",
    ) -> bool:
        """Record the grant, or return False when the identity is already used."""
        ...

    async def count_grants_for_account(self, account_id: str) -> int:
        """1 when this account already received its grant (a retry, not abuse)."""
        ...

    async def count_grants_for_ip(self, ip_hash: str, since: int = 0) -> int: ...

    async def count_grants_for_device(
        self, device_hash: str, since: int = 0
    ) -> int: ...

    async def count_grants_for_domain(
        self, email_domain: str, since: int = 0
    ) -> int: ...

    async def count_grants_for_identity(self, email_hash: str) -> int: ...

    async def count_signup_grants_since(self, since: int) -> int: ...

    async def account_identity(self, account_id: str) -> tuple[bool, str]:
        """The CDN's own verification flag and address for this account.

        Read from ``users``, never from the caller: a request cannot claim
        someone else's verified inbox. ``(False, "")`` for an unknown account.
        """
        ...

    async def owner_verification_eligible(
        self, owner_id: str, *, min_age_seconds: int, at: int
    ) -> tuple[bool, str]: ...

    async def save_transfer_receipt(self, record: dict[str, Any]) -> None: ...

    async def transfer_receipts(self, since: int) -> list[dict[str, Any]]: ...

    async def save_payout(self, record: dict[str, Any]) -> None: ...

    async def set_control(
        self, name: str, value: dict[str, Any], *, actor: str
    ) -> None: ...

    async def get_control(self, name: str) -> dict[str, Any] | None: ...

    async def audit(
        self,
        event: str,
        *,
        actor: str = "",
        subject: str = "",
        detail: dict | None = None,
    ) -> None: ...


# ── memory implementation ───────────────────────────────────────────────────


class MemoryStore:
    """Test/dev store. Refuses to exist in production."""

    def __init__(self, settings: AISettings, *, clock=time.time) -> None:
        if settings.is_production:
            raise RuntimeError("MemoryStore is not available in production")
        self.settings = settings
        self._clock = clock
        self.ledger = Ledger(clock=lambda: int(self._clock()))
        self.api_keys: dict[str, ApiKeyRecord] = {}
        self.idempotency: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.nodes: dict[str, NodeRecord] = {}
        self.jobs: dict[str, JobRecord] = {}
        self.receipts: dict[tuple[str, str], dict] = {}
        self.models: dict[str, ModelRecord] = {}
        self.signup_grants: dict[str, dict[str, Any]] = {}
        self.verified_accounts: set[str] = set()
        self.account_emails: dict[str, str] = {}
        #: C8/V4: owner ids the Sybil tests declare ineligible to vote.
        self.unverified_owners: set[str] = set()
        self.verifications: dict[str, VerificationRecord] = {}
        self.canary_probes: dict[tuple[str, str], CanaryProbeRecord] = {}
        self.canary_runs: dict[str, CanaryRunRecord] = {}
        #: (model_id, probe_id, node_id, used_at) for cooldown selection.
        self.canary_probe_uses: list[tuple[str, str, str, int]] = []
        self.verification_penalties: list[VerificationPenaltyRecord] = []
        self.transfers: list[dict] = []
        self.payouts: list[dict] = []
        self.controls: dict[str, dict[str, Any]] = {}
        self.checkouts: dict[str, dict[str, Any]] = {}
        self.audit_log: list[dict] = []
        self.attestations: list[dict] = []
        self.price_locks: dict[str, int] = {}
        self.shadow: dict[str, dict[str, Any]] = {}

    async def init(self) -> None:
        return None

    async def create_api_key(self, record: ApiKeyRecord) -> None:
        # Postgres mints the id in the DDL default; the in-memory store has to
        # mint one here or a key has no id to revoke by.
        if record.key_id is None:
            record.key_id = str(uuid.uuid4())
        self.api_keys[record.key_hash] = record

    async def get_api_key(self, key_hash: str) -> ApiKeyRecord | None:
        return self.api_keys.get(key_hash)

    async def touch_api_key(self, key_hash: str, at: int) -> None:
        record = self.api_keys.get(key_hash)
        if record is not None:
            record.last_used_at = at

    async def list_api_keys(self, account_id: str) -> list[ApiKeyRecord]:
        """Every key on the account, newest first. Hashes stay in the store."""
        keys = [
            record
            for record in self.api_keys.values()
            if record.account_id == account_id
        ]
        return sorted(keys, key=lambda record: record.created_at, reverse=True)

    async def revoke_api_key(self, account_id: str, key_id: str) -> bool:
        """Revoke one key, only if it belongs to ``account_id``.

        Scoping by account here rather than trusting the caller is what stops a
        guessed id from revoking someone else's credential.
        """
        for record in self.api_keys.values():
            if record.key_id == key_id and record.account_id == account_id:
                if record.status == "revoked":
                    return False
                record.status = "revoked"
                record.revoked_at = int(self._clock())
                return True
        return False

    async def register_node(self, node: NodeRecord) -> NodeRecord:
        node.last_heartbeat = int(self._clock())
        self.nodes[node.node_id] = node
        return node

    async def get_node(self, node_id: str) -> NodeRecord | None:
        return self.nodes.get(node_id)

    async def list_nodes(self) -> list[NodeRecord]:
        return list(self.nodes.values())

    async def account_price_lock(self, account_id: str) -> int | None:
        return self.price_locks.get(account_id)

    async def update_node_heartbeat(
        self, node_id: str, *, load: float, healthy: bool, at: int, endpoint: str = ""
    ) -> None:
        node = self.nodes.get(node_id)
        if node is None:
            raise NotFoundError("unknown node")
        node.load = max(0.0, min(1.0, load))
        node.healthy = healthy
        node.last_heartbeat = at
        if endpoint:
            node.endpoint = endpoint

    async def penalize_node(
        self, node_id: str, *, reputation_delta: int, suspend: bool = False
    ) -> None:
        node = self.nodes.get(node_id)
        if node is None:
            raise NotFoundError("unknown node")
        node.reputation = max(0, min(100, node.reputation + reputation_delta))
        if suspend:
            node.suspended = True

    async def save_attestation(self, node_id: str, **kwargs: Any) -> None:
        node = self.nodes.get(node_id)
        if node is None:
            raise NotFoundError("unknown node")
        node.attestation_verdict = kwargs.get("status")
        node.attestation_expires_at = kwargs.get("expires_at")
        node.attestation_ref = kwargs.get("verdict_hash")
        self.attestations.append({"node_id": node_id, **kwargs})

    async def record_node_billing(
        self, node_id: str, *, overclaim: bool, mismatch: bool
    ) -> NodeRecord:
        node = self.nodes.get(node_id)
        if node is None:
            raise NotFoundError("unknown node")
        node.settled_jobs += 1
        if overclaim:
            node.overclaim_events += 1
        if mismatch:
            node.mismatch_events += 1
        return node

    async def hold_node_for_review(self, node_id: str, reason: str) -> NodeRecord:
        node = self.nodes.get(node_id)
        if node is None:
            raise NotFoundError("unknown node")
        node.suspended = True
        node.review_reason = reason
        return node

    async def set_canary_due(self, node_id: str, due: int | None) -> None:
        node = self.nodes.get(node_id)
        if node is None:
            raise NotFoundError("unknown node")
        node.canary_next_due = due

    async def create_job(self, job: JobRecord) -> None:
        self.jobs[job.job_id] = job

    async def get_job(self, job_id: str) -> JobRecord | None:
        return self.jobs.get(job_id)

    async def resolve_claim_target(self, job_id: str) -> ClaimTarget | None:
        job = self.jobs.get(job_id)
        if job is not None:
            return ClaimTarget(kind="job", node_id=job.node_id, status=job.status)
        for record in self.verifications.values():
            if job_id in (record.verification_job_id, record.tertiary_job_id):
                node_id = (
                    record.tertiary_node_id
                    if job_id == record.tertiary_job_id
                    else record.verification_node_id
                )
                return ClaimTarget(
                    kind="verification",
                    node_id=str(node_id or ""),
                    status=record.status,
                )
            if any(run.get("job_id") == job_id for run in record.extra_runs):
                return ClaimTarget(
                    kind="verification",
                    node_id=str(record.verification_node_id or ""),
                    status=record.status,
                )
        run = self.canary_runs.get(job_id)
        if run is not None:
            return ClaimTarget(kind="canary", node_id=run.node_id, status=run.status)
        return None

    async def list_jobs(self, account_id: str, limit: int = 100) -> list[JobRecord]:
        jobs = [j for j in self.jobs.values() if j.account_id == account_id]
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return jobs[:limit]

    async def count_active_jobs(self, account_id: str) -> int:
        # "placed" is the only non-terminal status a job is created with; the
        # TTL sweep moves an abandoned one to "expired", which frees the slot.
        return sum(
            1
            for job in self.jobs.values()
            if job.account_id == account_id and job.status == "placed"
        )

    async def place_hold(self, job_id: str, account_id: str, amount_micro: int) -> None:
        self.ledger.place_hold(
            job_id=job_id,
            account=account_credits(account_id),
            amount_micro=amount_micro,
        )

    async def release_hold(self, job_id: str) -> None:
        self.ledger.release_hold(job_id)

    async def reserve_idempotency(
        self, account_id: str, scope: str, idem_key: str, request_hash: str
    ) -> dict[str, Any] | None:
        key = (account_id, scope, idem_key)
        if key in self.idempotency:
            return dict(self.idempotency[key])
        # No await between the check and the write: on one event loop this is the
        # same guarantee the Postgres PRIMARY KEY gives across processes.
        self.idempotency[key] = {"request_hash": request_hash, "response": None}
        return None

    async def complete_idempotency(
        self, account_id: str, scope: str, idem_key: str, response: dict
    ) -> None:
        key = (account_id, scope, idem_key)
        record = self.idempotency.get(key)
        if record is None:
            raise NotFoundError("idempotency reservation disappeared")
        record["response"] = response

    async def clear_idempotency(
        self, account_id: str, scope: str, idem_key: str
    ) -> None:
        self.idempotency.pop((account_id, scope, idem_key), None)

    async def save_verification(self, record: VerificationRecord) -> None:
        self.verifications[record.job_id] = record

    async def get_verification(self, job_id: str) -> VerificationRecord | None:
        return self.verifications.get(job_id)

    async def get_verification_by_shadow(
        self, verification_job_id: str
    ) -> VerificationRecord | None:
        for record in self.verifications.values():
            if verification_job_id in (
                record.verification_job_id,
                record.tertiary_job_id,
            ):
                return record
            if any(
                run.get("job_id") == verification_job_id for run in record.extra_runs
            ):
                return record
        return None

    async def update_verification(self, job_id: str, **fields: Any) -> None:
        record = self.verifications.get(job_id)
        if record is None:
            raise NotFoundError("unknown verification")
        for name, value in fields.items():
            if not hasattr(record, name):
                raise ValidationError(f"unknown verification field {name!r}")
            setattr(record, name, value)

    # ── canaries and verification penalties (C8/V2) ────────────────────

    async def save_canary_probe(self, probe: CanaryProbeRecord) -> None:
        self.canary_probes.setdefault((probe.model_id, probe.probe_id), probe)

    async def get_canary_probe(
        self, model_id: str, probe_id: str
    ) -> CanaryProbeRecord | None:
        return self.canary_probes.get((model_id, probe_id))

    async def list_canary_probes(self, model_id: str) -> list[CanaryProbeRecord]:
        return [
            probe
            for (probe_model, _probe_id), probe in self.canary_probes.items()
            if probe_model == model_id
        ]

    async def add_canary_observation(
        self, model_id: str, probe_id: str, output_sha256: str, source: str
    ) -> int:
        probe = self.canary_probes.get((model_id, probe_id))
        if probe is None:
            raise NotFoundError("unknown canary probe")
        sources = probe.hashes.setdefault(output_sha256, [])
        if source not in sources:
            sources.append(source)
        return len(sources)

    async def canary_probe_uses_since(
        self, model_id: str, node_id: str, since: int
    ) -> set[str]:
        return {
            probe_id
            for (use_model, probe_id, use_node, used_at) in self.canary_probe_uses
            if use_model == model_id and use_node == node_id and used_at >= since
        }

    async def set_canary_probe_retired(
        self, model_id: str, probe_id: str, retired: bool
    ) -> None:
        probe = self.canary_probes.get((model_id, probe_id))
        if probe is None:
            raise NotFoundError("unknown canary probe")
        probe.retired = retired

    async def save_canary_run(self, run: CanaryRunRecord) -> None:
        self.canary_runs[run.job_id] = run
        probe = self.canary_probes.get((run.model_id, run.probe_id))
        if probe is not None:
            probe.use_count += 1
            self.canary_probe_uses.append(
                (run.model_id, run.probe_id, run.node_id, run.created_at)
            )

    async def get_canary_run(self, job_id: str) -> CanaryRunRecord | None:
        return self.canary_runs.get(job_id)

    async def update_canary_run(self, job_id: str, **fields: Any) -> None:
        run = self.canary_runs.get(job_id)
        if run is None:
            raise NotFoundError("unknown canary run")
        for name, value in fields.items():
            if not hasattr(run, name):
                raise ValidationError(f"unknown canary run field {name!r}")
            setattr(run, name, value)

    async def list_canary_runs(
        self,
        *,
        status: str | None = None,
        node_id: str | None = None,
        limit: int = 100,
    ) -> list[CanaryRunRecord]:
        runs = [
            run
            for run in self.canary_runs.values()
            if (status is None or run.status == status)
            and (node_id is None or run.node_id == node_id)
        ]
        runs.sort(key=lambda run: run.created_at, reverse=True)
        return runs[:limit]

    async def list_expired_canary_obligations(
        self, now: int, *, limit: int = 100
    ) -> list[CanaryRunRecord]:
        runs = [
            run
            for run in self.canary_runs.values()
            if run.status == "scheduled"
            and run.expires_at is not None
            and run.expires_at <= now
        ]
        runs.sort(key=lambda run: run.expires_at or 0)
        return runs[:limit]

    async def mark_canary_dispatched(self, job_id: str) -> bool:
        """Atomically take a scheduled run for dispatch (C10).

        Two coordinator processes run the canary sweep. Both used to read the
        same ``scheduled`` row and push the same handoff into the park; the
        loser's gateway then idled out and failed the run as
        ``canary_transport_failed``, and the worker's pull-start 404'd. Only the
        process that wins this transition may dispatch.
        """
        run = self.canary_runs.get(job_id)
        if run is None or run.status != "scheduled":
            return False
        run.status = "dispatched"
        return True

    async def record_verification_penalty(
        self, penalty: VerificationPenaltyRecord
    ) -> VerificationPenaltyRecord:
        self.verification_penalties.append(penalty)
        return penalty

    async def list_verification_penalties(
        self, node_id: str, *, since: int = 0, limit: int = 1000
    ) -> list[VerificationPenaltyRecord]:
        rows = [
            row
            for row in self.verification_penalties
            if row.node_id == node_id and row.created_at >= since
        ]
        rows.sort(key=lambda row: row.created_at, reverse=True)
        return rows[:limit]

    async def verification_coverage(self) -> dict[str, Any]:
        return _coverage_from_records(list(self.verifications.values()))

    async def expire_stale_jobs(self, ttl_seconds: int) -> list[str]:
        cutoff = int(self._clock()) - ttl_seconds
        expired: list[str] = []
        for job in list(self.jobs.values()):
            if job.status == "placed" and job.created_at < cutoff:
                job.status = "expired"
                self.ledger.release_hold(job.job_id)
                expired.append(job.job_id)
        orphan_cutoff = int(self._clock()) - 60
        for hold in list(self.ledger._holds.values()):
            if (
                hold.status == "open"
                and hold.created_at < orphan_cutoff
                and hold.job_id not in self.jobs
            ):
                self.ledger.release_hold(hold.job_id)
        return expired

    async def save_receipt(
        self, job_id: str, kind: str, node_id: str, body: dict
    ) -> None:
        key = (job_id, kind)
        if key in self.receipts:
            raise ConflictError(
                "receipt already submitted for this job", code="duplicate_receipt"
            )
        self.receipts[key] = {
            "job_id": job_id,
            "kind": kind,
            "node_id": node_id,
            "body": body,
        }

    async def get_receipt(self, job_id: str) -> dict | None:
        record = self.receipts.get((job_id, "worker"))
        return record["body"] if record else None

    async def get_ack(self, job_id: str) -> dict | None:
        record = self.receipts.get((job_id, "client"))
        return record["body"] if record else None

    async def get_gateway_measurement(self, job_id: str) -> dict | None:
        record = self.receipts.get((job_id, "gateway"))
        return record["body"] if record else None

    async def settle_job(
        self,
        job: JobRecord,
        *,
        input_tokens: int,
        output_tokens: int,
        total_micro: int,
        dispute_reason: str | None,
    ) -> JobRecord:
        # C13/Y1: single settlement per job. The stored record is authoritative;
        # a stale caller must return the existing outcome and write nothing.
        stored = self.jobs.get(job.job_id, job)
        if stored.status in {"settled", "disputed", "failed", "expired"}:
            return stored
        if dispute_reason is not None:
            stored.status = "disputed"
            stored.dispute_reason = dispute_reason
            stored.input_tokens = input_tokens
            stored.output_tokens = output_tokens
            return stored
        settlement = self.ledger.settle(
            job_id=stored.job_id,
            total_micro=total_micro,
            split=stored.split,
            compute_account=compute_earnings(stored.node_id),
            seeder_account=SEEDER_POOL,
            platform_account=PLATFORM_REVENUE,
            at=int(self._clock()),
        )
        stored.status = "settled"
        stored.input_tokens = input_tokens
        stored.output_tokens = output_tokens
        stored.total_micro = settlement.total_micro
        stored.compute_micro = settlement.compute_micro
        stored.seeder_micro = settlement.seeder_micro
        stored.platform_micro = settlement.platform_micro
        stored.settled_at = int(self._clock())
        return stored

    async def mark_job(self, job_id: str, **fields: Any) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            raise NotFoundError("unknown job")
        for key, value in fields.items():
            if not hasattr(job, key):
                raise ValidationError(f"unknown job field: {key}")
            setattr(job, key, value)

    async def mark_dispatched(self, job_id: str, at: int) -> bool:
        """Set the dispatch marker once. Returns False if it was already set."""
        job = self.jobs.get(job_id)
        if job is None:
            return False
        if job.dispatched_at is not None:
            return False
        job.dispatched_at = at
        return True

    async def record_shadow_prompt(
        self,
        job_id: str,
        *,
        tokenizer_id: str,
        profile_hash: str,
        prompt_tokens: int,
        delta_prompt: int,
    ) -> None:
        """Shadow measurement only: it never touches a hold, a charge or a status."""
        if job_id not in self.jobs:
            raise NotFoundError("unknown job")
        self.shadow.setdefault(job_id, {}).update(
            {
                "tokenizer_id": tokenizer_id,
                "profile_hash": profile_hash,
                "shadow_prompt_tokens": prompt_tokens,
                "shadow_delta_prompt": delta_prompt,
            }
        )

    async def record_shadow_output(
        self, job_id: str, *, output_tokens: int, delta_output: int
    ) -> None:
        if job_id not in self.jobs:
            raise NotFoundError("unknown job")
        self.shadow.setdefault(job_id, {}).update(
            {
                "shadow_output_tokens": output_tokens,
                "shadow_delta_output": delta_output,
            }
        )

    async def shadow_tokenizer_report(self) -> dict[str, Any]:
        rows = [
            {
                "job_id": job_id,
                "tokenizer_id": values.get("tokenizer_id"),
                "profile_hash": values.get("profile_hash"),
                "shadow_prompt_tokens": values.get("shadow_prompt_tokens"),
                "shadow_output_tokens": values.get("shadow_output_tokens"),
                "shadow_delta_prompt": values.get("shadow_delta_prompt"),
                "shadow_delta_output": values.get("shadow_delta_output"),
            }
            for job_id, values in self.shadow.items()
        ]
        errors = [
            entry
            for entry in self.audit_log
            if entry["event"] == "tokenizer.shadow_error"
        ]
        skipped = [
            entry
            for entry in self.audit_log
            if entry["event"] == "tokenizer.shadow_skipped"
        ]
        return _shadow_report(rows, errors, skipped)

    async def flag_job_for_review(self, job_id: str, reason: str) -> None:
        """Mark a *billed* job for human review without changing its status.

        The charge stands; ``dispute_reason`` records why an operator should
        look at it (the only way money moves back is the admin refund path).
        """
        job = self.jobs.get(job_id)
        if job is None:
            raise NotFoundError("unknown job")
        job.dispute_reason = reason

    async def balance_micro(self, account_id: str) -> int:
        return self.ledger.balance(account_credits(account_id))

    async def credited_purchases_since(self, since_epoch: int) -> int:
        return sum(
            entry.amount_micro
            for entry in self.ledger.entries
            if entry.kind == "credit_purchase" and entry.created_at >= since_epoch
        )

    async def ledger_has_entry(self, idempotency_key: str) -> bool:
        return self.ledger.posted(idempotency_key)

    async def ledger_amount(self, idempotency_key: str) -> int | None:
        for entry in self.ledger.entries:
            if entry.idempotency_key == idempotency_key:
                return int(entry.amount_micro)
        return None

    async def save_checkout(
        self,
        *,
        reference: str,
        account_id: str,
        pack_id: str,
        credit_micro: int,
        currency: str,
        amount_minor: int,
    ) -> None:
        self.checkouts[reference] = {
            "reference": reference,
            "account_id": account_id,
            "pack_id": pack_id,
            "credit_micro": int(credit_micro),
            "currency": currency.upper(),
            "amount_minor": int(amount_minor),
            "status": "pending",
            "credited_micro": None,
        }

    async def get_checkout(self, reference: str) -> dict[str, Any] | None:
        row = self.checkouts.get(reference)
        return dict(row) if row else None

    async def mark_checkout_credited(
        self, reference: str, *, credited_micro: int
    ) -> bool:
        row = self.checkouts.get(reference)
        if row is None or row["status"] != "pending":
            return False
        row["status"] = "credited"
        row["credited_micro"] = int(credited_micro)
        return True

    async def held_micro(self, account_id: str) -> int:
        return self.ledger.held(account_credits(account_id))

    async def credit(
        self,
        account_id: str,
        amount_micro: int,
        *,
        source: str,
        idempotency_key: str,
        kind: str,
    ) -> None:
        self.ledger.deposit(
            account=account_credits(account_id),
            amount_micro=amount_micro,
            source=source,
            idempotency_key=idempotency_key,
            kind=kind,
            at=int(self._clock()),
        )

    async def post_ledger(
        self,
        *,
        debit: str,
        credit: str,
        amount_micro: int,
        idempotency_key: str,
        kind: str,
        job_id: str | None = None,
    ) -> None:
        self.ledger.post(
            debit=debit,
            credit=credit,
            amount_micro=amount_micro,
            idempotency_key=idempotency_key,
            kind=kind,
            job_id=job_id,
            at=int(self._clock()),
        )

    async def list_models(self) -> list[ModelRecord]:
        return list(self.models.values())

    async def get_model(self, model_id: str) -> ModelRecord | None:
        return self.models.get(model_id)

    async def record_signup_grant(
        self,
        account_id: str,
        ip_hash: str,
        at: int,
        *,
        email_hash: str = "",
        device_hash: str = "",
        email_domain: str = "",
    ) -> bool:
        if account_id in self.signup_grants:
            return False
        if email_hash and any(
            grant["email_hash"] == email_hash for grant in self.signup_grants.values()
        ):
            return False
        self.signup_grants[account_id] = {
            "ip_hash": ip_hash,
            "email_hash": email_hash,
            "device_hash": device_hash,
            "email_domain": email_domain,
            "granted_at": at,
        }
        return True

    async def count_grants_for_account(self, account_id: str) -> int:
        return 1 if account_id in self.signup_grants else 0

    async def count_grants_for_ip(self, ip_hash: str, since: int = 0) -> int:
        return sum(
            1
            for grant in self.signup_grants.values()
            if grant["ip_hash"] == ip_hash and grant["granted_at"] >= since
        )

    async def count_grants_for_device(self, device_hash: str, since: int = 0) -> int:
        return sum(
            1
            for grant in self.signup_grants.values()
            if grant["device_hash"] == device_hash and grant["granted_at"] >= since
        )

    async def count_grants_for_domain(self, email_domain: str, since: int = 0) -> int:
        return sum(
            1
            for grant in self.signup_grants.values()
            if grant["email_domain"] == email_domain and grant["granted_at"] >= since
        )

    async def count_grants_for_identity(self, email_hash: str) -> int:
        return sum(
            1
            for grant in self.signup_grants.values()
            if email_hash and grant["email_hash"] == email_hash
        )

    async def count_signup_grants_since(self, since: int) -> int:
        return sum(
            1 for grant in self.signup_grants.values() if grant["granted_at"] >= since
        )

    async def account_identity(self, account_id: str) -> tuple[bool, str]:
        # The real users table lives in the CDN schema; the memory store has no
        # users table, so tests opt an account in explicitly.
        return (
            account_id in self.verified_accounts,
            self.account_emails.get(account_id, ""),
        )

    async def owner_verification_eligible(
        self, owner_id: str, *, min_age_seconds: int, at: int
    ) -> tuple[bool, str]:
        """C8/V4 gate for tests: eligible unless the test marks it ineligible.

        A memory store has no signup flow, so the default is the useful one for
        the thousands of tests that build owners directly. Sybil tests add the
        id to ``unverified_owners`` (or use a real Postgres store).
        """
        if owner_id in self.unverified_owners:
            return (False, "email_not_verified")
        return (True, "memory_store")

    async def save_transfer_receipt(self, record: dict[str, Any]) -> None:
        self.transfers.append(record)

    async def transfer_receipts(self, since: int) -> list[dict[str, Any]]:
        return [r for r in self.transfers if r.get("created_at", 0) >= since]

    async def save_payout(self, record: dict[str, Any]) -> None:
        self.payouts.append(record)

    async def set_control(
        self, name: str, value: dict[str, Any], *, actor: str
    ) -> None:
        self.controls[name] = {"value": value, "updated_by": actor}

    async def get_control(self, name: str) -> dict[str, Any] | None:
        record = self.controls.get(name)
        return dict(record["value"]) if record else None

    async def audit(
        self,
        event: str,
        *,
        actor: str = "",
        subject: str = "",
        detail: dict | None = None,
    ) -> None:
        self.audit_log.append(
            {"event": event, "actor": actor, "subject": subject, "detail": detail or {}}
        )


# ── postgres implementation ─────────────────────────────────────────────────


def _row_to_node(row: Any) -> NodeRecord:
    return NodeRecord(
        node_id=row["node_id"],
        owner_id=str(row["owner_id"]) if row.get("owner_id") else None,
        identity_public_key=row["identity_public_key"],
        identity_key_id=row["identity_key_id"],
        session_public_key=row["session_public_key"],
        node_type=row["node_type"],
        models=list(row["models"] or []),
        gpu_model=row["gpu_model"],
        vram_gb=int(row["vram_gb"] or 0),
        region=row["region"],
        price_micro_per_mtok=int(row["price_micro_per_mtok"] or 0),
        confidentiality=row["confidentiality"],
        attestation_verdict=row["attestation_verdict"],
        attestation_expires_at=row["attestation_expires_at"],
        attestation_ref=row["attestation_ref"],
        reputation=int(row["reputation"] or 50),
        load=float(row["load_percent"] or 0) / 100.0,
        latency_ms_p95=int(row["latency_ms_p95"] or 200),
        healthy=bool(row["healthy"]),
        suspended=bool(row["suspended"]),
        software_version=row["software_version"] or "0.1.0",
        endpoint=row["endpoint"] or "",
        transport=row["transport"] or "push",
        last_heartbeat=row["last_heartbeat"],
        settled_jobs=int(row["settled_jobs"] or 0),
        overclaim_events=int(row["overclaim_events"] or 0),
        mismatch_events=int(row["mismatch_events"] or 0),
        review_reason=row["review_reason"],
        canary_next_due=row["canary_next_due"],
    )


#: A verification status that will never produce a comparison. ``completed`` is
#: the only success; ``scheduled``/``dispatched``/``awaiting_primary`` and
#: ``third_scheduled`` are still in flight.
VERIFICATION_LOST_STATUSES = frozenset(
    {
        "dispatch_failed",
        "no_alternate_node",
        "no_alternate_endpoint",
        "daily_cap_reached",
        "skipped_nondeterministic",
        # C9/L1: the sample could not hold the verifier's pull slot. It was
        # never offered to anyone, so it is a lost sample with a reason, not a
        # transport failure.
        "lost_sample",
    }
)


def _coverage_summary(rows: list[tuple[str, str | None, int]]) -> dict[str, Any]:
    """Turn (status, reason, count) rows into the operator's coverage figures."""
    by_status: dict[str, int] = {}
    lost_by_reason: dict[str, int] = {}
    sampled = 0
    completed = 0
    for status, reason, count in rows:
        sampled += count
        by_status[status] = by_status.get(status, 0) + count
        if status == "completed":
            completed += count
        elif status in VERIFICATION_LOST_STATUSES:
            key = reason or status
            lost_by_reason[key] = lost_by_reason.get(key, 0) + count
    lost = sum(lost_by_reason.values())
    in_flight = sampled - completed - lost
    return {
        "sampled": sampled,
        "completed": completed,
        "lost_samples": lost,
        "in_flight": max(0, in_flight),
        "coverage": round(completed / sampled, 4) if sampled else None,
        "lost_sample_rate": round(lost / sampled, 4) if sampled else None,
        "by_status": dict(sorted(by_status.items())),
        "lost_by_reason": dict(sorted(lost_by_reason.items())),
    }


def _coverage_from_rows(rows: list[Any]) -> dict[str, Any]:
    return _coverage_summary(
        [(row["status"], row["reason"], int(row["n"])) for row in rows]
    )


def _coverage_from_records(records: list[VerificationRecord]) -> dict[str, Any]:
    counts: dict[tuple[str, str | None], int] = {}
    for record in records:
        key = (record.status, record.reason)
        counts[key] = counts.get(key, 0) + 1
    return _coverage_summary(
        [(status, reason, count) for (status, reason), count in counts.items()]
    )


def _row_to_verification(row: Any) -> VerificationRecord:
    return VerificationRecord(
        job_id=row["job_id"],
        account_id=str(row["account_id"]),
        primary_node_id=row["primary_node_id"],
        verification_job_id=row["verification_job_id"],
        verification_node_id=row["verification_node_id"],
        status=row["status"],
        outcome=row["outcome"],
        faulty_node_id=row["faulty_node_id"],
        ticket=(
            json.loads(row["ticket"])
            if isinstance(row["ticket"], str)
            else row["ticket"]
        ),
        shadow_output_sha256=row["shadow_output_sha256"],
        tertiary_job_id=row["tertiary_job_id"],
        tertiary_node_id=row["tertiary_node_id"],
        tertiary_ticket=(
            json.loads(row["tertiary_ticket"])
            if isinstance(row["tertiary_ticket"], str)
            else row["tertiary_ticket"]
        ),
        tertiary_output_sha256=row["tertiary_output_sha256"],
        reason=row["reason"],
        owner_unknown=bool(row["owner_unknown"]),
        extra_runs=(
            json.loads(row["extra_runs"])
            if isinstance(row["extra_runs"], str)
            else list(row["extra_runs"] or [])
        ),
        created_at=(
            int(row["created_at"].timestamp()) if row["created_at"] is not None else 0
        ),
        completed_at=(
            int(row["completed_at"].timestamp())
            if row["completed_at"] is not None
            else None
        ),
    )


def _row_to_canary_probe(row: Any) -> CanaryProbeRecord:
    messages = row["messages"]
    hashes = row["hashes"]
    return CanaryProbeRecord(
        model_id=row["model_id"],
        probe_id=row["probe_id"],
        messages=json.loads(messages) if isinstance(messages, str) else list(messages),
        max_tokens=int(row["max_tokens"]),
        hashes=json.loads(hashes) if isinstance(hashes, str) else dict(hashes or {}),
        created_at=(
            int(row["created_at"].timestamp()) if row["created_at"] is not None else 0
        ),
        retired=bool(row["retired"]),
        use_count=int(row["use_count"]),
    )


def _row_to_canary_run(row: Any) -> CanaryRunRecord:
    ticket = row["ticket"]
    return CanaryRunRecord(
        job_id=row["job_id"],
        node_id=row["node_id"],
        model_id=row["model_id"],
        probe_id=row["probe_id"],
        attempt=int(row["attempt"]),
        parent_job_id=row["parent_job_id"],
        status=row["status"],
        ticket=json.loads(ticket) if isinstance(ticket, str) else ticket,
        output_sha256=row["output_sha256"],
        reason=row["reason"],
        created_at=(
            int(row["created_at"].timestamp()) if row["created_at"] is not None else 0
        ),
        completed_at=(
            int(row["completed_at"].timestamp())
            if row["completed_at"] is not None
            else None
        ),
        due_at=(int(row["due_at"].timestamp()) if row["due_at"] is not None else 0),
        expires_at=(
            int(row["expires_at"].timestamp())
            if row["expires_at"] is not None
            else None
        ),
    )


def _row_to_verification_penalty(row: Any) -> VerificationPenaltyRecord:
    return VerificationPenaltyRecord(
        node_id=row["node_id"],
        kind=row["kind"],
        reason=row["reason"],
        reputation_delta=int(row["reputation_delta"]),
        model_id=row["model_id"],
        job_id=row["job_id"],
        created_at=(
            int(row["created_at"].timestamp()) if row["created_at"] is not None else 0
        ),
    )


def _row_to_job(row: Any) -> JobRecord:
    return JobRecord(
        job_id=row["job_id"],
        account_id=str(row["account_id"]),
        node_id=row["node_id"] or "",
        model=row["model"],
        manifest_hash=row["manifest_hash"],
        status=row["status"],
        tier=row["tier"],
        confidentiality=row["confidentiality"],
        max_tokens=int(row["max_tokens"]),
        max_price_micro=int(row["max_price_micro"] or 0),
        prompt_tokens_estimate=int(row["prompt_tokens_estimate"] or 0),
        hold_micro=int(row["hold_micro"] or 0),
        ticket_hash=row["ticket_hash"] or "",
        price_effective_from=int(row["price_effective_from"] or 0),
        input_micro_per_mtok=int(row["input_micro_per_mtok"] or 0),
        output_micro_per_mtok=int(row["output_micro_per_mtok"] or 0),
        split=Split(
            compute_pct=int(row["split_compute_pct"]),
            seeder_pct=int(row["split_seeder_pct"]),
            platform_pct=int(row["split_platform_pct"]),
        ),
        input_tokens=int(row["input_tokens"] or 0),
        output_tokens=int(row["output_tokens"] or 0),
        total_micro=int(row["total_micro"] or 0),
        compute_micro=int(row["compute_micro"] or 0),
        seeder_micro=int(row["seeder_micro"] or 0),
        platform_micro=int(row["platform_micro"] or 0),
        # created_at is a timestamptz in Postgres but an epoch int in
        # JobRecord. Leaving it at the default 0 made every job look older
        # than the TTL: the coordinator rejected every worker receipt as
        # "job has expired", so no job on Postgres could ever settle.
        created_at=(
            int(row["created_at"].timestamp()) if row["created_at"] is not None else 0
        ),
        # Same conversion as created_at, and for the same reason: the dataclass
        # says epoch seconds, so a raw timestamptz here leaks a datetime into
        # every consumer (the console rendered it as an invalid date).
        dispatched_at=(
            int(row["dispatched_at"].timestamp())
            if row["dispatched_at"] is not None
            else None
        ),
        settled_at=(
            int(row["settled_at"].timestamp())
            if row["settled_at"] is not None
            else None
        ),
        dispute_reason=row["dispute_reason"],
        via_gateway=bool(row["via_gateway"]),
    )


class PostgresStore:
    """Production store. All SQL is parameterised; no string interpolation."""

    def __init__(self, pool: Any, settings: AISettings) -> None:
        self.pool = pool
        self.settings = settings

    async def init(self) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(AI_TABLES_DDL)

    async def create_api_key(self, record: ApiKeyRecord) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO ai_accounts (account_id) VALUES ($1) ON CONFLICT DO NOTHING",
                _uuid(record.account_id),
            )
            await conn.execute(
                """
                INSERT INTO ai_api_keys (account_id, key_hash, prefix, scopes, pepper_id, status)
                VALUES ($1, $2, $3, $4, $5, 'active')
                """,
                _uuid(record.account_id),
                record.key_hash,
                record.prefix,
                list(record.scopes),
                record.pepper_id,
            )

    async def get_api_key(self, key_hash: str) -> ApiKeyRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM ai_api_keys WHERE key_hash = $1 AND status = 'active'",
                key_hash,
            )
        if row is None:
            return None
        return ApiKeyRecord(
            account_id=str(row["account_id"]),
            key_hash=row["key_hash"],
            prefix=row["prefix"],
            scopes=tuple(row["scopes"] or ()),
            pepper_id=row["pepper_id"],
            status=row["status"],
        )

    async def touch_api_key(self, key_hash: str, at: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE ai_api_keys SET last_used_at = NOW() WHERE key_hash = $1",
                key_hash,
            )

    async def list_api_keys(self, account_id: str) -> list[ApiKeyRecord]:
        """Key metadata for one account. ``key_hash`` never leaves the store layer."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, account_id, key_hash, prefix, scopes, pepper_id, status,
                       EXTRACT(EPOCH FROM created_at)::bigint AS created_unix,
                       EXTRACT(EPOCH FROM last_used_at)::bigint AS last_used_unix,
                       EXTRACT(EPOCH FROM revoked_at)::bigint AS revoked_unix
                FROM ai_api_keys
                WHERE account_id = $1
                ORDER BY created_at DESC
                """,
                _uuid(account_id),
            )
        return [
            ApiKeyRecord(
                account_id=str(row["account_id"]),
                key_hash=row["key_hash"],
                prefix=row["prefix"],
                scopes=tuple(row["scopes"] or ()),
                pepper_id=row["pepper_id"],
                status=row["status"],
                created_at=int(row["created_unix"] or 0),
                last_used_at=int(row["last_used_unix"])
                if row["last_used_unix"]
                else None,
                key_id=str(row["id"]),
                revoked_at=int(row["revoked_unix"]) if row["revoked_unix"] else None,
            )
            for row in rows
        ]

    async def revoke_api_key(self, account_id: str, key_id: str) -> bool:
        """Revoke one key owned by ``account_id``; False if nothing changed."""
        try:
            key_uuid = _uuid(key_id)
        except (ValueError, AttributeError):
            return False
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE ai_api_keys
                SET status = 'revoked', revoked_at = NOW()
                WHERE id = $1 AND account_id = $2 AND status = 'active'
                """,
                key_uuid,
                _uuid(account_id),
            )
        return result.endswith(" 1")

    async def register_node(self, node: NodeRecord) -> NodeRecord:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_nodes (
                    node_id, owner_id, identity_public_key, identity_key_id,
                    session_public_key, node_type, models, gpu_model, vram_gb, region,
                    price_micro_per_mtok, confidentiality, software_version, endpoint,
                    transport, last_heartbeat
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,
                          EXTRACT(EPOCH FROM NOW())::BIGINT)
                ON CONFLICT (node_id) DO UPDATE SET
                    identity_public_key = EXCLUDED.identity_public_key,
                    identity_key_id = EXCLUDED.identity_key_id,
                    session_public_key = EXCLUDED.session_public_key,
                    node_type = EXCLUDED.node_type,
                    models = EXCLUDED.models,
                    gpu_model = EXCLUDED.gpu_model,
                    vram_gb = EXCLUDED.vram_gb,
                    region = EXCLUDED.region,
                    price_micro_per_mtok = EXCLUDED.price_micro_per_mtok,
                    confidentiality = EXCLUDED.confidentiality,
                    software_version = EXCLUDED.software_version,
                    endpoint = EXCLUDED.endpoint,
                    transport = EXCLUDED.transport,
                    -- Registering is proof of life: a node with no heartbeat yet
                    -- must still be schedulable for its first job.
                    last_heartbeat = EXCLUDED.last_heartbeat
                """,
                node.node_id,
                _uuid(node.owner_id) if node.owner_id else None,
                node.identity_public_key,
                node.identity_key_id,
                node.session_public_key,
                node.node_type,
                node.models,
                node.gpu_model,
                node.vram_gb,
                node.region,
                node.price_micro_per_mtok,
                node.confidentiality,
                node.software_version,
                node.endpoint,
                node.transport,
            )
        return node

    async def get_node(self, node_id: str) -> NodeRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM ai_nodes WHERE node_id = $1", node_id
            )
        return _row_to_node(row) if row else None

    async def list_nodes(self) -> list[NodeRecord]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM ai_nodes")
        return [_row_to_node(row) for row in rows]

    async def account_price_lock(self, account_id: str) -> int | None:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT price_lock_until FROM ai_accounts WHERE account_id = $1",
                _uuid(account_id),
            )
        return int(value) if value is not None else None

    async def update_node_heartbeat(
        self, node_id: str, *, load: float, healthy: bool, at: int, endpoint: str = ""
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_nodes SET load_percent = $2, healthy = $3,
                    last_heartbeat = $4, endpoint = COALESCE(NULLIF($5, ''), endpoint)
                WHERE node_id = $1
                """,
                node_id,
                int(max(0.0, min(1.0, load)) * 100),
                healthy,
                at,
                endpoint,
            )

    async def penalize_node(
        self, node_id: str, *, reputation_delta: int, suspend: bool = False
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_nodes SET
                    reputation = GREATEST(0, LEAST(100, reputation + $2)),
                    suspended = suspended OR $3
                WHERE node_id = $1
                """,
                node_id,
                reputation_delta,
                suspend,
            )

    async def record_node_billing(
        self, node_id: str, *, overclaim: bool, mismatch: bool
    ) -> NodeRecord:
        """Counters are incremented in SQL, so concurrent settlements cannot lose one."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE ai_nodes SET
                    settled_jobs = settled_jobs + 1,
                    overclaim_events = overclaim_events + $2,
                    mismatch_events = mismatch_events + $3
                WHERE node_id = $1
                RETURNING *
                """,
                node_id,
                1 if overclaim else 0,
                1 if mismatch else 0,
            )
        if row is None:
            raise NotFoundError("unknown node")
        return _row_to_node(row)

    async def hold_node_for_review(self, node_id: str, reason: str) -> NodeRecord:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE ai_nodes SET suspended = TRUE, review_reason = $2
                WHERE node_id = $1
                RETURNING *
                """,
                node_id,
                reason,
            )
        if row is None:
            raise NotFoundError("unknown node")
        return _row_to_node(row)

    async def set_canary_due(self, node_id: str, due: int | None) -> None:
        async with self.pool.acquire() as conn:
            status = await conn.execute(
                "UPDATE ai_nodes SET canary_next_due = $2 WHERE node_id = $1",
                node_id,
                due,
            )
        if status == "UPDATE 0":
            raise NotFoundError("unknown node")

    async def save_attestation(self, node_id: str, **kwargs: Any) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                    INSERT INTO ai_attestations (
                        node_id, platform, status, verifier, session_key_sha256,
                        evidence_hash, verdict_hash, issued_at, expires_at
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                    """,
                node_id,
                kwargs["platform"],
                kwargs["status"],
                kwargs["verifier"],
                kwargs["session_key_sha256"],
                kwargs["evidence_hash"],
                kwargs.get("verdict_hash"),
                kwargs["issued_at"],
                kwargs["expires_at"],
            )
            await conn.execute(
                """
                    UPDATE ai_nodes SET attestation_verdict = $2,
                        attestation_expires_at = $3, attestation_ref = $4
                    WHERE node_id = $1
                    """,
                node_id,
                kwargs["status"],
                kwargs["expires_at"],
                kwargs.get("verdict_hash"),
            )

    async def create_job(self, job: JobRecord) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_jobs (
                    job_id, account_id, node_id, model, manifest_hash, status, tier,
                    confidentiality, max_tokens, max_price_micro, prompt_tokens_estimate,
                    ticket_hash, hold_micro, price_effective_from,
                    input_micro_per_mtok, output_micro_per_mtok,
                    split_compute_pct, split_seeder_pct, split_platform_pct,
                    via_gateway
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20)
                """,
                job.job_id,
                _uuid(job.account_id),
                job.node_id,
                job.model,
                job.manifest_hash,
                job.status,
                job.tier,
                job.confidentiality,
                job.max_tokens,
                job.max_price_micro,
                job.prompt_tokens_estimate,
                job.ticket_hash,
                job.hold_micro,
                job.price_effective_from,
                job.input_micro_per_mtok,
                job.output_micro_per_mtok,
                job.split.compute_pct,
                job.split.seeder_pct,
                job.split.platform_pct,
                job.via_gateway,
            )

    async def get_job(self, job_id: str) -> JobRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM ai_jobs WHERE job_id = $1", job_id)
        return _row_to_job(row) if row else None

    async def resolve_claim_target(self, job_id: str) -> ClaimTarget | None:
        """Which record a pull claim names, in one round trip (C10/X4).

        A claim is a customer job, a verification run or a canary. Resolving
        them one after another made the start-ack and the frame-upload proof
        cost one round trip for a job, two for a verification and three for a
        canary -- a measured timing channel (2/3/4 store calls, ack p50
        4.5/5.4/7.3 ms, KS p<0.001) that let a worker classify every handoff.
        One UNION over three indexed lookups answers for all three classes at
        the same cost, and costs a canary two round trips fewer than before.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT kind, node_id, status FROM (
                       SELECT 'job'::text AS kind, node_id, status
                         FROM ai_jobs WHERE job_id = $1
                       UNION ALL
                       SELECT 'verification'::text AS kind,
                              CASE WHEN tertiary_job_id = $1
                                   THEN COALESCE(tertiary_node_id, '')
                                   ELSE COALESCE(verification_node_id, '')
                              END AS node_id,
                              status
                         FROM ai_verifications
                        WHERE verification_job_id = $1 OR tertiary_job_id = $1
                           OR EXISTS (
                               SELECT 1 FROM jsonb_array_elements(extra_runs) run
                               WHERE run->>'job_id' = $1
                           )
                       UNION ALL
                       SELECT 'canary'::text AS kind, node_id, status
                         FROM ai_canary_runs WHERE job_id = $1
                   ) resolved
                   LIMIT 1""",
                job_id,
            )
        if row is None:
            return None
        return ClaimTarget(
            kind=str(row["kind"]),
            node_id=str(row["node_id"] or ""),
            status=str(row["status"] or ""),
        )

    async def list_jobs(self, account_id: str, limit: int = 100) -> list[JobRecord]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM ai_jobs WHERE account_id = $1 ORDER BY created_at DESC LIMIT $2",
                _uuid(account_id),
                limit,
            )
        return [_row_to_job(row) for row in rows]

    async def count_active_jobs(self, account_id: str) -> int:
        async with self.pool.acquire() as conn:
            count = await conn.fetchval(
                """
                    SELECT count(*) FROM ai_jobs
                    WHERE account_id = $1 AND status = 'placed'
                    """,
                _uuid(account_id),
            )
        return int(count or 0)

    async def place_hold(self, job_id: str, account_id: str, amount_micro: int) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            # Serialise per account so two concurrent placements cannot both
            # see the same available balance.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", account_id)
            available = await conn.fetchval(
                """
                    SELECT COALESCE((
                        SELECT SUM(CASE WHEN credit_account = $1 THEN amount_micro
                                        ELSE -amount_micro END)
                        FROM ai_ledger_entries
                        WHERE $1 IN (debit_account, credit_account)
                    ), 0) - COALESCE((
                        SELECT SUM(amount_micro) FROM ai_holds
                        WHERE account_id = $2 AND status = 'open'
                    ), 0)
                    """,
                account_credits(account_id),
                _uuid(account_id),
            )
            if int(available or 0) < amount_micro:
                raise InsufficientCredits(
                    "insufficient credit balance for this job",
                    details={
                        "available_micro": max(0, int(available or 0)),
                        "required_micro": amount_micro,
                    },
                )
            await conn.execute(
                "INSERT INTO ai_holds (job_id, account_id, amount_micro) VALUES ($1,$2,$3)",
                job_id,
                _uuid(account_id),
                amount_micro,
            )

    async def release_hold(self, job_id: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE ai_holds SET status = 'released' WHERE job_id = $1 AND status = 'open'",
                job_id,
            )

    async def reserve_idempotency(
        self, account_id: str, scope: str, idem_key: str, request_hash: str
    ) -> dict[str, Any] | None:
        """Claim ``(account, scope, key)``; return the existing row if taken.

        One statement, so the claim is atomic across coordinator processes: the
        loser of a race never places a second job and never takes a second hold.
        """
        async with self.pool.acquire() as conn:
            claimed = await conn.fetchrow(
                """
                INSERT INTO ai_idempotency (account_id, scope, idem_key, request_hash)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (account_id, scope, idem_key) DO NOTHING
                RETURNING request_hash
                """,
                _uuid(account_id),
                scope,
                idem_key,
                request_hash,
            )
            if claimed is not None:
                return None
            row = await conn.fetchrow(
                """
                SELECT request_hash, response FROM ai_idempotency
                WHERE account_id = $1 AND scope = $2 AND idem_key = $3
                """,
                _uuid(account_id),
                scope,
                idem_key,
            )
        if row is None:  # pragma: no cover - only if another request deleted it
            return None
        stored = row["response"]
        return {
            "request_hash": row["request_hash"],
            "response": json.loads(stored) if stored else None,
        }

    async def complete_idempotency(
        self, account_id: str, scope: str, idem_key: str, response: dict
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_idempotency SET response = $4::jsonb
                WHERE account_id = $1 AND scope = $2 AND idem_key = $3
                """,
                _uuid(account_id),
                scope,
                idem_key,
                json.dumps(response),
            )

    async def clear_idempotency(
        self, account_id: str, scope: str, idem_key: str
    ) -> None:
        # A failed placement must not leave a reservation behind, or the retry
        # would get 409 forever and the customer could never resubmit.
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                DELETE FROM ai_idempotency
                WHERE account_id = $1 AND scope = $2 AND idem_key = $3
                """,
                _uuid(account_id),
                scope,
                idem_key,
            )

    async def save_verification(self, record: VerificationRecord) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_verifications (
                    job_id, account_id, primary_node_id, verification_job_id,
                    verification_node_id, status, outcome, faulty_node_id,
                    ticket, shadow_output_sha256, created_at,
                    tertiary_job_id, tertiary_node_id, tertiary_ticket,
                    tertiary_output_sha256, reason, owner_unknown, extra_runs
                ) VALUES (
                    $1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,to_timestamp($11),
                    $12,$13,$14::jsonb,$15,$16,$17,$18::jsonb
                )
                """,
                record.job_id,
                _uuid(record.account_id),
                record.primary_node_id,
                record.verification_job_id,
                record.verification_node_id,
                record.status,
                record.outcome,
                record.faulty_node_id,
                (json.dumps(record.ticket) if record.ticket is not None else None),
                record.shadow_output_sha256,
                record.created_at,
                record.tertiary_job_id,
                record.tertiary_node_id,
                (
                    json.dumps(record.tertiary_ticket)
                    if record.tertiary_ticket is not None
                    else None
                ),
                record.tertiary_output_sha256,
                record.reason,
                record.owner_unknown,
                json.dumps(record.extra_runs),
            )

    async def get_verification(self, job_id: str) -> VerificationRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM ai_verifications WHERE job_id = $1", job_id
            )
        return _row_to_verification(row) if row else None

    async def get_verification_by_shadow(
        self, verification_job_id: str
    ) -> VerificationRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT * FROM ai_verifications
                   WHERE verification_job_id = $1 OR tertiary_job_id = $1
                      OR EXISTS (
                          SELECT 1 FROM jsonb_array_elements(extra_runs) run
                          WHERE run->>'job_id' = $1
                      )""",
                verification_job_id,
            )
        return _row_to_verification(row) if row else None

    async def verification_coverage(self) -> dict[str, Any]:
        """Sampled jobs, completed comparisons, lost samples and coverage.

        C6b/Part 3: the operator question is not "how many verifications
        exist" but "what share of samples produced a comparison", and the
        complement is a lost sample with a reason. Nothing here retries or
        penalizes: the rows are the record.
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT status, reason, count(*) AS n
                   FROM ai_verifications GROUP BY status, reason"""
            )
        return _coverage_from_rows(rows)

    async def update_verification(self, job_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            "outcome",
            "faulty_node_id",
            "completed_at",
            "shadow_output_sha256",
            "ticket",
            "tertiary_job_id",
            "tertiary_node_id",
            "tertiary_ticket",
            "tertiary_output_sha256",
            "reason",
            "owner_unknown",
            "extra_runs",
        }
        unknown = set(fields) - allowed
        if unknown:
            # Whitelisted so a caller cannot write an arbitrary column with a
            # dynamically built statement.
            raise ValidationError(f"unknown verification field(s) {sorted(unknown)}")
        if not fields:
            return
        # One static statement, not assembled SQL: a NULL parameter means "leave
        # this column alone". Every field above is only ever set to a value (none
        # is ever cleared), so COALESCE is exact here — and the static SQL audit
        # (tests/test_ai_security.py) stays meaningful.
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_verifications SET
                    status = COALESCE($2, status),
                    outcome = COALESCE($3, outcome),
                    faulty_node_id = COALESCE($4, faulty_node_id),
                    completed_at = COALESCE(to_timestamp($5), completed_at),
                    shadow_output_sha256 = COALESCE($6, shadow_output_sha256),
                    tertiary_job_id = COALESCE($7, tertiary_job_id),
                    tertiary_node_id = COALESCE($8, tertiary_node_id),
                    tertiary_ticket = COALESCE($9::jsonb, tertiary_ticket),
                    tertiary_output_sha256 = COALESCE($10, tertiary_output_sha256),
                    reason = COALESCE($11, reason),
                    owner_unknown = COALESCE($12, owner_unknown),
                    extra_runs = COALESCE($13::jsonb, extra_runs)
                WHERE job_id = $1
                """,
                job_id,
                fields.get("status"),
                fields.get("outcome"),
                fields.get("faulty_node_id"),
                fields.get("completed_at"),
                fields.get("shadow_output_sha256"),
                fields.get("tertiary_job_id"),
                fields.get("tertiary_node_id"),
                (
                    json.dumps(fields["tertiary_ticket"])
                    if fields.get("tertiary_ticket") is not None
                    else None
                ),
                fields.get("tertiary_output_sha256"),
                fields.get("reason"),
                fields.get("owner_unknown"),
                (
                    json.dumps(fields["extra_runs"])
                    if fields.get("extra_runs") is not None
                    else None
                ),
            )

    # ── canaries and verification penalties (C8/V2) ────────────────────

    async def save_canary_probe(self, probe: CanaryProbeRecord) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_canary_probes
                    (model_id, probe_id, messages, max_tokens, hashes, created_at)
                VALUES ($1, $2, $3::jsonb, $4, $5::jsonb, to_timestamp($6))
                ON CONFLICT (model_id, probe_id) DO UPDATE
                    SET messages = EXCLUDED.messages,
                        max_tokens = EXCLUDED.max_tokens
                """,
                probe.model_id,
                probe.probe_id,
                json.dumps(probe.messages),
                probe.max_tokens,
                json.dumps(probe.hashes),
                probe.created_at,
            )

    async def get_canary_probe(
        self, model_id: str, probe_id: str
    ) -> CanaryProbeRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT * FROM ai_canary_probes
                   WHERE model_id = $1 AND probe_id = $2""",
                model_id,
                probe_id,
            )
        return _row_to_canary_probe(row) if row else None

    async def list_canary_probes(self, model_id: str) -> list[CanaryProbeRecord]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM ai_canary_probes WHERE model_id = $1 ORDER BY probe_id",
                model_id,
            )
        return [_row_to_canary_probe(row) for row in rows]

    async def add_canary_observation(
        self, model_id: str, probe_id: str, output_sha256: str, source: str
    ) -> int:
        """Add one trusted source for a hash and return its source count.

        The JSON is rewritten inside one statement so two registrations cannot
        lose each other's source.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE ai_canary_probes SET hashes = jsonb_set(
                    hashes,
                    ARRAY[$3],
                    (
                        SELECT to_jsonb(array_agg(DISTINCT value))
                        FROM jsonb_array_elements_text(
                            COALESCE(hashes->$3, '[]'::jsonb)
                            || to_jsonb(ARRAY[$4]::text[])
                        ) AS value
                    )
                )
                WHERE model_id = $1 AND probe_id = $2
                RETURNING hashes->$3 AS sources
                """,
                model_id,
                probe_id,
                output_sha256,
                source,
            )
        if row is None:
            raise NotFoundError("unknown canary probe")
        sources = row["sources"]
        if isinstance(sources, str):
            sources = json.loads(sources)
        return len(sources or [])

    async def canary_probe_uses_since(
        self, model_id: str, node_id: str, since: int
    ) -> set[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT DISTINCT probe_id FROM ai_canary_probe_uses
                    WHERE model_id = $1 AND node_id = $2
                      AND used_at >= to_timestamp($3)""",
                model_id,
                node_id,
                since,
            )
        return {row["probe_id"] for row in rows}

    async def set_canary_probe_retired(
        self, model_id: str, probe_id: str, retired: bool
    ) -> None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """UPDATE ai_canary_probes SET retired = $3
                    WHERE model_id = $1 AND probe_id = $2
                    RETURNING probe_id""",
                model_id,
                probe_id,
                retired,
            )
        if row is None:
            raise NotFoundError("unknown canary probe")

    async def save_canary_run(self, run: CanaryRunRecord) -> None:
        """Save one issued run and account for its probe use in the same trip.

        The use counter and cooldown row belong to the issue, not to the
        receipt: doing them in one statement keeps the hot dispatch path's
        round-trip count unchanged (a receipt is never delayed by bookkeeping).
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                WITH inserted AS (
                    INSERT INTO ai_canary_runs (
                        job_id, node_id, model_id, probe_id, attempt,
                        parent_job_id, status, ticket, output_sha256, reason,
                        created_at, completed_at, due_at, expires_at
                    ) VALUES (
                        $1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10,to_timestamp($11),
                        to_timestamp($12),to_timestamp($13),to_timestamp($14)
                    )
                    RETURNING job_id
                ), used AS (
                    INSERT INTO ai_canary_probe_uses
                        (model_id, probe_id, node_id, used_at)
                    SELECT $3, $4, $2, to_timestamp($11)
                ), counted AS (
                    UPDATE ai_canary_probes SET use_count = use_count + 1
                     WHERE model_id = $3 AND probe_id = $4
                )
                SELECT job_id FROM inserted
                """,
                run.job_id,
                run.node_id,
                run.model_id,
                run.probe_id,
                run.attempt,
                run.parent_job_id,
                run.status,
                json.dumps(run.ticket) if run.ticket is not None else None,
                run.output_sha256,
                run.reason,
                run.created_at,
                run.completed_at,
                run.due_at or None,
                run.expires_at,
            )

    async def get_canary_run(self, job_id: str) -> CanaryRunRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM ai_canary_runs WHERE job_id = $1", job_id
            )
        return _row_to_canary_run(row) if row else None

    async def update_canary_run(self, job_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            "ticket",
            "output_sha256",
            "reason",
            "completed_at",
            "probe_id",
            "attempt",
            "parent_job_id",
            "due_at",
            "expires_at",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValidationError(f"unknown canary run field(s) {sorted(unknown)}")
        if not fields:
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_canary_runs SET
                    status = COALESCE($2, status),
                    ticket = COALESCE($3::jsonb, ticket),
                    output_sha256 = COALESCE($4, output_sha256),
                    reason = COALESCE($5, reason),
                    completed_at = COALESCE(to_timestamp($6), completed_at),
                    probe_id = COALESCE($7, probe_id),
                    attempt = COALESCE($8, attempt),
                    parent_job_id = COALESCE($9, parent_job_id),
                    due_at = COALESCE(to_timestamp($10), due_at),
                    expires_at = COALESCE(to_timestamp($11), expires_at)
                WHERE job_id = $1
                """,
                job_id,
                fields.get("status"),
                (
                    json.dumps(fields["ticket"])
                    if fields.get("ticket") is not None
                    else None
                ),
                fields.get("output_sha256"),
                fields.get("reason"),
                fields.get("completed_at"),
                fields.get("probe_id"),
                fields.get("attempt"),
                fields.get("parent_job_id"),
                fields.get("due_at"),
                fields.get("expires_at"),
            )

    async def list_canary_runs(
        self,
        *,
        status: str | None = None,
        node_id: str | None = None,
        limit: int = 100,
    ) -> list[CanaryRunRecord]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT * FROM ai_canary_runs
                   WHERE ($1::text IS NULL OR status = $1)
                     AND ($2::text IS NULL OR node_id = $2)
                   ORDER BY created_at DESC LIMIT $3""",
                status,
                node_id,
                limit,
            )
        return [_row_to_canary_run(row) for row in rows]

    async def list_expired_canary_obligations(
        self, now: int, *, limit: int = 100
    ) -> list[CanaryRunRecord]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT * FROM ai_canary_runs
                   WHERE status = 'scheduled'
                     AND expires_at IS NOT NULL
                     AND expires_at <= to_timestamp($1)
                   ORDER BY expires_at LIMIT $2""",
                now,
                limit,
            )
        return [_row_to_canary_run(row) for row in rows]

    async def mark_canary_dispatched(self, job_id: str) -> bool:
        """Atomically take a scheduled run for dispatch (C10)."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """UPDATE ai_canary_runs SET status = 'dispatched'
                    WHERE job_id = $1 AND status = 'scheduled'
                    RETURNING job_id""",
                job_id,
            )
        return row is not None

    async def record_verification_penalty(
        self, penalty: VerificationPenaltyRecord
    ) -> VerificationPenaltyRecord:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_verification_penalties (
                    node_id, kind, model_id, job_id, reason,
                    reputation_delta, created_at
                ) VALUES ($1,$2,$3,$4,$5,$6,to_timestamp($7))
                """,
                penalty.node_id,
                penalty.kind,
                penalty.model_id,
                penalty.job_id,
                penalty.reason,
                penalty.reputation_delta,
                penalty.created_at,
            )
        return penalty

    async def list_verification_penalties(
        self, node_id: str, *, since: int = 0, limit: int = 1000
    ) -> list[VerificationPenaltyRecord]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT * FROM ai_verification_penalties
                   WHERE node_id = $1 AND created_at >= to_timestamp($2)
                   ORDER BY created_at DESC LIMIT $3""",
                node_id,
                since,
                limit,
            )
        return [_row_to_verification_penalty(row) for row in rows]

    async def expire_stale_jobs(self, ttl_seconds: int) -> list[str]:
        """Expire jobs whose worker never reported, and free their holds.

        Without the hold release a crashed worker locks the customer's credits
        forever: the job is terminal, but the money stays reserved.
        """
        async with self.pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                """
                WITH stale AS (
                    SELECT job_id FROM ai_jobs
                    WHERE status = 'placed'
                      AND created_at < NOW() - make_interval(secs => $1)
                    FOR UPDATE SKIP LOCKED
                ), updated AS (
                    UPDATE ai_jobs SET status = 'expired', updated_at = NOW()
                    WHERE job_id IN (SELECT job_id FROM stale)
                    RETURNING job_id
                ), released AS (
                    UPDATE ai_holds SET status = 'released'
                    WHERE job_id IN (SELECT job_id FROM updated) AND status = 'open'
                    RETURNING job_id
                )
                SELECT job_id FROM updated
                """,
                int(ttl_seconds),
            )
            # C12/Z1b: place_hold can commit and then create_job fail on a DB
            # pool timeout, and the placement's release_hold can lose the same
            # pool. That left an open hold with no job row forever (2 in the
            # 10-min S-b run). A 60 s grace is far longer than the adjacent
            # place_hold -> create_job calls; after it, the hold is orphaned.
            await conn.execute(
                """
                UPDATE ai_holds h SET status = 'released'
                WHERE h.status = 'open'
                  AND h.created_at < NOW() - make_interval(secs => 60)
                  AND NOT EXISTS (
                      SELECT 1 FROM ai_jobs j WHERE j.job_id = h.job_id
                  )
                """
            )
        return [str(row["job_id"]) for row in rows]

    async def save_receipt(
        self, job_id: str, kind: str, node_id: str, body: dict
    ) -> None:
        try:
            payload = json.dumps(body)
        except (TypeError, ValueError) as exc:
            # The body comes from an operator over the wire; a value that cannot
            # be stored is their error, not a storage problem.
            raise ValidationError(
                "receipt body is not JSON-serialisable", code="receipt_body_invalid"
            ) from exc
        async with self.pool.acquire() as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO ai_receipts (job_id, kind, node_id, body)
                    VALUES ($1,$2,$3,$4::jsonb)
                    """,
                    job_id,
                    kind,
                    node_id,
                    payload,
                )
            except UniqueViolationError as exc:
                # The one failure this insert is EXPECTED to produce: a worker
                # retried a receipt. Distinct so a caller can treat it as
                # idempotent rather than as an error.
                raise ConflictError(
                    "receipt already submitted for this job", code="duplicate_receipt"
                ) from exc
            except CheckViolationError as exc:
                # ai_receipts_kind_check: an unknown kind is a caller bug, and
                # conflating it with a duplicate hid that.
                raise ValidationError(
                    f"unknown receipt kind {kind!r}", code="invalid_receipt_kind"
                ) from exc
            except Exception as exc:
                # Anything else is storage trouble (connection, timeout,
                # serialisation at the driver). Reporting it as
                # "duplicate_receipt" sent operators looking for a
                # double-submission that did not happen, so it gets its own
                # code and the original exception class in the log.
                logger.error(
                    "receipt storage failed for job %s (kind=%s): %s",
                    job_id,
                    kind,
                    type(exc).__name__,
                )
                raise UnavailableError(
                    "receipt could not be stored", code="receipt_storage_failed"
                ) from exc

    async def get_receipt(self, job_id: str) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT body FROM ai_receipts WHERE job_id = $1 AND kind = 'worker'",
                job_id,
            )
        return json.loads(row["body"]) if row else None

    async def get_ack(self, job_id: str) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT body FROM ai_receipts WHERE job_id = $1 AND kind = 'client'",
                job_id,
            )
        return json.loads(row["body"]) if row else None

    async def get_gateway_measurement(self, job_id: str) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT body FROM ai_receipts WHERE job_id = $1 AND kind = 'gateway'",
                job_id,
            )
        return json.loads(row["body"]) if row else None

    async def settle_job(
        self,
        job: JobRecord,
        *,
        input_tokens: int,
        output_tokens: int,
        total_micro: int,
        dispute_reason: str | None,
    ) -> JobRecord:
        if job.status == "settled":
            return job
        terminal = {"settled", "disputed", "failed", "expired"}
        if dispute_reason is not None:
            async with self.pool.acquire() as conn, conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM ai_jobs WHERE job_id = $1 FOR UPDATE", job.job_id
                )
                if row is not None and row["status"] in terminal:
                    return _row_to_job(row)
                await conn.execute(
                    """
                    UPDATE ai_jobs SET status = 'disputed', dispute_reason = $2,
                        input_tokens = $3, output_tokens = $4, updated_at = NOW()
                    WHERE job_id = $1
                    """,
                    job.job_id,
                    dispute_reason,
                    input_tokens,
                    output_tokens,
                )
                row = await conn.fetchrow(
                    "SELECT * FROM ai_jobs WHERE job_id = $1", job.job_id
                )
            return _row_to_job(row) if row is not None else job

        amounts = split_amounts(total_micro, job.split)
        compute = amounts.compute_micro
        seeder = amounts.seeder_micro
        platform = amounts.platform_micro
        entries = [
            (
                account_credits(job.account_id),
                compute_earnings(job.node_id),
                compute,
                "job_compute",
            ),
            (account_credits(job.account_id), SEEDER_POOL, seeder, "job_seeder"),
            (
                account_credits(job.account_id),
                PLATFORM_REVENUE,
                platform,
                "job_platform",
            ),
        ]
        for debit, _credit, _amount, kind in entries:
            assert_credit_debit_is_inference(debit, kind)
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))", job.account_id
                )
                # C13/Y1: lock the job row and re-read its status under the lock.
                # The old check only looked at the passed JobRecord, so two
                # concurrent settlements both posted and the second overwrote
                # the totals while the ledger kept the first split.
                row = await conn.fetchrow(
                    "SELECT * FROM ai_jobs WHERE job_id = $1 FOR UPDATE", job.job_id
                )
                if row is not None and row["status"] in terminal:
                    return _row_to_job(row)
                existing = await conn.fetchval(
                    """
                    SELECT COUNT(*) FROM ai_ledger_entries
                    WHERE job_id = $1
                      AND kind IN ('job_compute','job_seeder','job_platform')
                    """,
                    job.job_id,
                )
                if int(existing or 0) > 0:
                    return _row_to_job(row) if row is not None else job
                await conn.execute(
                    """
                    UPDATE ai_holds SET status = 'settled' WHERE job_id = $1
                    """,
                    job.job_id,
                )
                for debit, credit, amount, kind in entries:
                    if amount <= 0:
                        continue
                    await conn.execute(
                        """
                        INSERT INTO ai_ledger_entries (
                            debit_account, credit_account, amount_micro,
                            idempotency_key, kind, job_id, created_at
                        ) VALUES ($1,$2,$3,$4,$5,$6,$7)
                        """,
                        debit,
                        credit,
                        amount,
                        f"settle:{job.job_id}:{kind}",
                        kind,
                        job.job_id,
                        int(time.time()),
                    )
                await conn.execute(
                    """
                    UPDATE ai_jobs SET status = 'settled', input_tokens = $2,
                        output_tokens = $3, total_micro = $4, compute_micro = $5,
                        seeder_micro = $6, platform_micro = $7, settled_at = NOW(),
                        updated_at = NOW()
                    WHERE job_id = $1
                    """,
                    job.job_id,
                    input_tokens,
                    output_tokens,
                    total_micro,
                    compute,
                    seeder,
                    platform,
                )
                row = await conn.fetchrow(
                    "SELECT * FROM ai_jobs WHERE job_id = $1", job.job_id
                )
            return _row_to_job(row) if row is not None else job
        except UniqueViolationError:
            # C13/Y1: the unique settlement index is the independent backstop.
            # A second writer that slipped past the row lock is rejected with
            # no partial writes; return the existing outcome, never a 500.
            existing_job = await self.get_job(job.job_id)
            return existing_job if existing_job is not None else job

    async def mark_job(self, job_id: str, **fields: Any) -> None:
        allowed = {"status", "node_id", "ticket_hash"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValidationError(f"unknown job fields: {sorted(unknown)}")
        # Static SQL with COALESCE: no identifier is ever interpolated.
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_jobs SET
                    status = COALESCE($2, status),
                    node_id = COALESCE($3, node_id),
                    ticket_hash = COALESCE($4, ticket_hash),
                    updated_at = NOW()
                WHERE job_id = $1
                """,
                job_id,
                fields.get("status"),
                fields.get("node_id"),
                fields.get("ticket_hash"),
            )

    async def mark_dispatched(self, job_id: str, at: int) -> bool:
        """Set the dispatch marker once, atomically, in one statement.

        The ``WHERE dispatched_at IS NULL`` is the single-use guarantee: two
        concurrent gateway requests both trying to dispatch the same job cannot
        both succeed, and no read-then-write window exists between replicas.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE ai_jobs SET dispatched_at = to_timestamp($2), updated_at = NOW()
                WHERE job_id = $1 AND dispatched_at IS NULL
                RETURNING job_id
                """,
                job_id,
                float(at),
            )
        return row is not None

    async def record_shadow_prompt(
        self,
        job_id: str,
        *,
        tokenizer_id: str,
        profile_hash: str,
        prompt_tokens: int,
        delta_prompt: int,
    ) -> None:
        """Record the canonical prompt count beside the billing numbers.

        Nothing reads these columns back into a price, a hold or a settlement;
        they exist so enforcement can be decided from data instead of belief.
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_jobs SET
                    tokenizer_id = $2,
                    profile_hash = $3,
                    shadow_prompt_tokens = $4,
                    shadow_delta_prompt = $5,
                    updated_at = NOW()
                WHERE job_id = $1
                """,
                job_id,
                tokenizer_id,
                profile_hash,
                prompt_tokens,
                delta_prompt,
            )

    async def record_shadow_output(
        self, job_id: str, *, output_tokens: int, delta_output: int
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_jobs SET
                    shadow_output_tokens = $2,
                    shadow_delta_output = $3,
                    updated_at = NOW()
                WHERE job_id = $1
                """,
                job_id,
                output_tokens,
                delta_output,
            )

    async def shadow_tokenizer_report(self) -> dict[str, Any]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT job_id, tokenizer_id, profile_hash,
                       shadow_prompt_tokens, shadow_output_tokens,
                       shadow_delta_prompt, shadow_delta_output
                FROM ai_jobs
                WHERE shadow_prompt_tokens IS NOT NULL
                   OR shadow_output_tokens IS NOT NULL
                """
            )
            errors = await conn.fetch(
                "SELECT detail FROM ai_audit_log WHERE event = 'tokenizer.shadow_error'"
            )
            skipped = await conn.fetch(
                "SELECT detail FROM ai_audit_log WHERE event = 'tokenizer.shadow_skipped'"
            )
        return _shadow_report(
            [dict(row) for row in rows],
            [{"detail": json.loads(row["detail"] or "{}")} for row in errors],
            [{"detail": json.loads(row["detail"] or "{}")} for row in skipped],
        )

    async def flag_job_for_review(self, job_id: str, reason: str) -> None:
        """Set the review flag on a billed job; status is left alone."""
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE ai_jobs SET dispute_reason = $2, updated_at = NOW()
                WHERE job_id = $1
                """,
                job_id,
                reason,
            )

    async def balance_micro(self, account_id: str) -> int:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                """
                SELECT COALESCE(SUM(CASE WHEN credit_account = $1 THEN amount_micro
                                         ELSE -amount_micro END), 0)
                FROM ai_ledger_entries
                WHERE $1 IN (debit_account, credit_account)
                """,
                account_credits(account_id),
            )
        return int(value or 0)

    async def credited_purchases_since(self, since_epoch: int) -> int:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COALESCE(SUM(amount_micro), 0) FROM ai_ledger_entries "
                "WHERE kind = 'credit_purchase' AND created_at >= $1",
                since_epoch,
            )
        return int(value or 0)

    async def ledger_has_entry(self, idempotency_key: str) -> bool:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT 1 FROM ai_ledger_entries WHERE idempotency_key = $1",
                idempotency_key,
            )
        return value is not None

    async def ledger_amount(self, idempotency_key: str) -> int | None:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT amount_micro FROM ai_ledger_entries WHERE idempotency_key = $1",
                idempotency_key,
            )
        return int(value) if value is not None else None

    async def save_checkout(
        self,
        *,
        reference: str,
        account_id: str,
        pack_id: str,
        credit_micro: int,
        currency: str,
        amount_minor: int,
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO ai_checkouts (reference, account_id, pack_id, "
                "credit_micro, currency, amount_minor) "
                "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (reference) DO NOTHING",
                reference,
                uuid.UUID(account_id),
                pack_id,
                int(credit_micro),
                currency.upper(),
                int(amount_minor),
            )

    async def get_checkout(self, reference: str) -> dict[str, Any] | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT reference, account_id, pack_id, credit_micro, currency, "
                "amount_minor, status, credited_micro FROM ai_checkouts "
                "WHERE reference = $1",
                reference,
            )
        if row is None:
            return None
        data = dict(row)
        data["account_id"] = str(data["account_id"])
        data["credit_micro"] = int(data["credit_micro"])
        data["amount_minor"] = int(data["amount_minor"])
        data["currency"] = str(data["currency"]).upper().strip()
        data["credited_micro"] = (
            int(data["credited_micro"]) if data["credited_micro"] is not None else None
        )
        return data

    async def mark_checkout_credited(
        self, reference: str, *, credited_micro: int
    ) -> bool:
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE ai_checkouts SET status = 'credited', credited_micro = $2, "
                "credited_at = NOW() WHERE reference = $1 AND status = 'pending'",
                reference,
                int(credited_micro),
            )
        return result.endswith("1")

    async def held_micro(self, account_id: str) -> int:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COALESCE(SUM(amount_micro), 0) FROM ai_holds "
                "WHERE account_id = $1 AND status = 'open'",
                _uuid(account_id),
            )
        return int(value or 0)

    async def credit(
        self,
        account_id: str,
        amount_micro: int,
        *,
        source: str,
        idempotency_key: str,
        kind: str,
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_ledger_entries (
                    debit_account, credit_account, amount_micro, idempotency_key, kind, created_at
                ) VALUES ($1,$2,$3,$4,$5,$6)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                source,
                account_credits(account_id),
                amount_micro,
                idempotency_key,
                kind,
                int(time.time()),
            )

    async def post_ledger(
        self,
        *,
        debit: str,
        credit: str,
        amount_micro: int,
        idempotency_key: str,
        kind: str,
        job_id: str | None = None,
    ) -> None:
        if amount_micro <= 0:
            raise ValidationError("post_ledger amount must be > 0")
        assert_credit_debit_is_inference(debit, kind)
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_ledger_entries (
                    debit_account, credit_account, amount_micro,
                    idempotency_key, kind, job_id, created_at
                ) VALUES ($1,$2,$3,$4,$5,$6,$7)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                debit,
                credit,
                amount_micro,
                idempotency_key,
                kind,
                job_id,
                int(time.time()),
            )

    async def list_models(self) -> list[ModelRecord]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT m.*, p.input_micro_per_mtok, p.output_micro_per_mtok,
                       p.effective_from, p.launch_pricing
                FROM ai_models m
                JOIN LATERAL (
                    SELECT * FROM ai_model_prices p
                    WHERE p.model_id = m.model_id ORDER BY p.effective_from DESC LIMIT 1
                ) p ON TRUE
                """
            )
        return [_row_to_model(row) for row in rows]

    async def get_model(self, model_id: str) -> ModelRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT m.*, p.input_micro_per_mtok, p.output_micro_per_mtok,
                       p.effective_from, p.launch_pricing
                FROM ai_models m
                JOIN LATERAL (
                    SELECT * FROM ai_model_prices p
                    WHERE p.model_id = m.model_id ORDER BY p.effective_from DESC LIMIT 1
                ) p ON TRUE
                WHERE m.model_id = $1
                """,
                model_id,
            )
            if row is None:
                return None
            history = await conn.fetch(
                """
                SELECT effective_from, input_micro_per_mtok, output_micro_per_mtok
                FROM ai_model_prices WHERE model_id = $1 ORDER BY effective_from
                """,
                model_id,
            )
        return _row_to_model(row, history)

    async def record_signup_grant(
        self,
        account_id: str,
        ip_hash: str,
        at: int,
        *,
        email_hash: str = "",
        device_hash: str = "",
        email_domain: str = "",
    ) -> bool:
        """Insert the grant, treating either unique identity as a duplicate.

        The partial unique index on ``email_hash`` is the authoritative
        one-identity-one-grant check: the pre-check in the service narrows the
        window, and this insert closes it even under concurrent signups.
        """
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                """
                INSERT INTO ai_signup_grants
                    (account_id, ip_hash, email_hash, device_hash, email_domain, granted_at)
                VALUES ($1,$2,$3,$4,$5,$6)
                -- Either unique identity (account, or canonical email) means
                -- this is not a new grant; the partial identity index only
                -- applies when an email hash is present.
                ON CONFLICT DO NOTHING
                """,
                _uuid(account_id),
                ip_hash,
                email_hash,
                device_hash,
                email_domain,
                at,
            )
        return result.endswith("1")

    async def count_grants_for_account(self, account_id: str) -> int:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COUNT(*) FROM ai_signup_grants WHERE account_id = $1",
                _uuid(account_id),
            )
        return int(value or 0)

    async def count_grants_for_ip(self, ip_hash: str, since: int = 0) -> int:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COUNT(*) FROM ai_signup_grants "
                "WHERE ip_hash = $1 AND granted_at >= $2",
                ip_hash,
                since,
            )
        return int(value or 0)

    async def count_grants_for_device(self, device_hash: str, since: int = 0) -> int:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COUNT(*) FROM ai_signup_grants "
                "WHERE device_hash = $1 AND granted_at >= $2",
                device_hash,
                since,
            )
        return int(value or 0)

    async def count_grants_for_domain(self, email_domain: str, since: int = 0) -> int:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COUNT(*) FROM ai_signup_grants "
                "WHERE email_domain = $1 AND granted_at >= $2",
                email_domain,
                since,
            )
        return int(value or 0)

    async def count_grants_for_identity(self, email_hash: str) -> int:
        if not email_hash:
            return 0
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COUNT(*) FROM ai_signup_grants WHERE email_hash = $1",
                email_hash,
            )
        return int(value or 0)

    async def count_signup_grants_since(self, since: int) -> int:
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COUNT(*) FROM ai_signup_grants WHERE granted_at >= $1", since
            )
        return int(value or 0)

    async def account_identity(self, account_id: str) -> tuple[bool, str]:
        """Read the CDN's own verification flag and address.

        ``users.verified`` is set by the email-verification flow (and by admin
        verification); the address is read here so the identity that owns a
        grant is the account's, not a caller-supplied string.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT verified, email FROM users WHERE id = $1",
                _uuid(account_id),
            )
        if row is None:
            return (False, "")
        return (bool(row["verified"]), str(row["email"] or ""))

    async def owner_verification_eligible(
        self, owner_id: str, *, min_age_seconds: int, at: int
    ) -> tuple[bool, str]:
        """C8/V4: may this owner's nodes vote in a verification verdict?

        Requires a verified email and an account at least ``min_age_seconds``
        old. The age is read from ``ai_accounts.created_at``, which exists even
        for accounts that never bought anything (it is written when the AI key
        is first minted), so a fresh inbox farm has no way to backdate it.
        """
        try:
            account = _uuid(owner_id)
        except Exception:
            return (False, "unknown_account")
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT u.verified, a.created_at
                   FROM ai_accounts a LEFT JOIN users u ON u.id = a.account_id
                   WHERE a.account_id = $1""",
                account,
            )
        if row is None:
            return (False, "unknown_account")
        if not bool(row["verified"]):
            return (False, "email_not_verified")
        created = row["created_at"]
        age = int(at) - int(created.timestamp()) if created is not None else 0
        if age < min_age_seconds:
            return (False, "account_too_new")
        return (True, "verified")

    async def save_transfer_receipt(self, record: dict[str, Any]) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_transfer_receipts (
                    downloader_id, seeder_id, shard_sha256, bytes,
                    downloader_signature, seeder_signature, verified
                ) VALUES ($1,$2,$3,$4,$5,$6,$7)
                ON CONFLICT (downloader_id, seeder_id, shard_sha256, bytes) DO NOTHING
                """,
                record["downloader_id"],
                record["seeder_id"],
                record["shard_sha256"],
                record["bytes"],
                record["downloader_signature"],
                record["seeder_signature"],
                record["verified"],
            )

    async def transfer_receipts(self, since: int) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM ai_transfer_receipts WHERE created_at >= to_timestamp($1)",
                since,
            )
        return [dict(row) for row in rows]

    async def save_payout(self, record: dict[str, Any]) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_payouts (
                    period_start, period_end, node_id, component, amount_micro, status
                ) VALUES ($1,$2,$3,$4,$5,$6)
                ON CONFLICT (period_start, period_end, node_id, component) DO NOTHING
                """,
                record["period_start"],
                record["period_end"],
                record["node_id"],
                record["component"],
                record["amount_micro"],
                record.get("status", "pending"),
            )

    async def set_control(
        self, name: str, value: dict[str, Any], *, actor: str
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_controls (name, value, updated_by, updated_at)
                VALUES ($1, $2::jsonb, $3, NOW())
                ON CONFLICT (name) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = NOW()
                """,
                name,
                json.dumps(value),
                actor,
            )

    async def get_control(self, name: str) -> dict[str, Any] | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT value FROM ai_controls WHERE name = $1", name
            )
        if row is None:
            return None
        value = row["value"]
        return json.loads(value) if isinstance(value, str) else dict(value)

    async def audit(
        self,
        event: str,
        *,
        actor: str = "",
        subject: str = "",
        detail: dict | None = None,
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO ai_audit_log (event, actor, subject, detail) VALUES ($1,$2,$3,$4::jsonb)",
                event,
                actor,
                subject,
                json.dumps(detail or {}),
            )


#: The decided shadow tolerance for completions: the engine counts one extra
#: token per response (EOS), so prompts must be exact and outputs may be +1.
OUTPUT_TOLERANCE_TOKENS = 1


def _shadow_report(
    rows: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    skipped: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Aggregate shadow rows into the distribution an operator reviews.

    Deliberately counts, not averages alone: the go/no-go bar is "99 % of
    requests within +1 token, and none off by more than 1 %", which a mean
    cannot answer. ``None`` values mean "not measured", never zero.
    """

    def numbers(key: str) -> list[int]:
        return [int(row[key]) for row in rows if row.get(key) is not None]

    prompt_deltas = numbers("shadow_delta_prompt")
    output_deltas = numbers("shadow_delta_output")
    prompt_tokens = numbers("shadow_prompt_tokens")
    output_tokens = numbers("shadow_output_tokens")

    distribution: dict[str, int] = {}
    for delta in output_deltas:
        distribution[str(delta)] = distribution.get(str(delta), 0) + 1

    # The bar has two parts: within an absolute +1 token, and never off by more
    # than 1 % of the canonical count *beyond* that tolerance. A +1 token on a
    # ten-token answer is 10 % but inside the tolerance, so it is not a failure.
    beyond_one_percent = [
        (delta, total)
        for delta, total in zip(output_deltas, output_tokens, strict=True)
        if abs(delta) > OUTPUT_TOLERANCE_TOKENS
        and total > 0
        and abs(delta) * 100 > total
    ]

    by_profile: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (
            str(row.get("tokenizer_id") or "unknown"),
            str(row.get("profile_hash") or ""),
        )
        bucket = by_profile.setdefault(
            key,
            {
                "tokenizer_id": key[0],
                "profile_hash": key[1],
                "jobs": 0,
                "prompt_exact": 0,
                "output_exact": 0,
            },
        )
        bucket["jobs"] += 1
        bucket["prompt_exact"] += 1 if row.get("shadow_delta_prompt") == 0 else 0
        bucket["output_exact"] += 1 if row.get("shadow_delta_output") == 0 else 0

    error_codes: dict[str, int] = {}
    for error in errors:
        code = str((error.get("detail") or {}).get("code") or "unknown")
        error_codes[code] = error_codes.get(code, 0) + 1

    skipped_codes: dict[str, int] = {}
    for entry in skipped:
        code = str((entry.get("detail") or {}).get("code") or "unknown")
        skipped_codes[code] = skipped_codes.get(code, 0) + 1

    return {
        "jobs": len({row.get("job_id") for row in rows}),
        "jobs_with_prompt": len(prompt_tokens),
        "jobs_with_output": len(output_tokens),
        "prompt": {
            "exact": sum(1 for delta in prompt_deltas if delta == 0),
            "nonzero": sum(1 for delta in prompt_deltas if delta != 0),
            "max_abs_delta": max((abs(delta) for delta in prompt_deltas), default=None),
            "mean_abs_delta": (
                round(
                    sum(abs(delta) for delta in prompt_deltas) / len(prompt_deltas), 3
                )
                if prompt_deltas
                else None
            ),
        },
        "output": {
            "exact": sum(1 for delta in output_deltas if delta == 0),
            "within_abs_1": sum(1 for delta in output_deltas if abs(delta) <= 1),
            "beyond_one_percent": len(beyond_one_percent),
            "max_abs_delta": max((abs(delta) for delta in output_deltas), default=None),
            "mean_abs_delta": (
                round(
                    sum(abs(delta) for delta in output_deltas) / len(output_deltas), 3
                )
                if output_deltas
                else None
            ),
            "distribution": dict(
                sorted(distribution.items(), key=lambda item: abs(int(item[0])))[:40]
            ),
        },
        "by_profile": sorted(
            by_profile.values(), key=lambda item: item["tokenizer_id"]
        ),
        "shadow_errors": len(errors),
        # K6: the same counts, in the shape an operator reads — reason, count
        # and share of all shadow errors, biggest first. ``shadow_error_codes``
        # stays for the exact-map consumers (tests, dashboards).
        "shadow_error_codes": error_codes,
        "shadow_error_by_reason": [
            {
                "reason": reason,
                "count": count,
                "share": round(count / len(errors), 4),
            }
            for reason, count in sorted(
                error_codes.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        # K3b: capacity refusals no longer fail the request, so they are not
        # errors. They are counted separately, by reason, so "fewer shadow rows"
        # can be explained from the report alone.
        "shadow_skipped": len(skipped),
        "shadow_skipped_by_reason": [
            {
                "reason": reason,
                "count": count,
                "share": round(count / len(skipped), 4),
            }
            for reason, count in sorted(
                skipped_codes.items(), key=lambda item: (-item[1], item[0])
            )
        ],
    }


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value) if not isinstance(value, uuid.UUID) else value
    except (ValueError, AttributeError) as exc:
        raise ValidationError("account id must be a UUID") from exc


def _row_to_model(row: Any, history: Any = None) -> ModelRecord:
    return ModelRecord(
        model_id=row["model_id"],
        name=row["name"],
        format=row["format"],
        manifest_hash=row["manifest_hash"],
        size_bytes=int(row["size_bytes"]),
        required_vram_gb=int(row["required_vram_gb"]),
        license_note=row["license_note"] or "",
        allowlisted=bool(row["allowlisted"]),
        price_class=row["price_class"],
        input_micro_per_mtok=int(row["input_micro_per_mtok"]),
        output_micro_per_mtok=int(row["output_micro_per_mtok"]),
        effective_from=int(row["effective_from"]),
        launch_pricing=bool(row["launch_pricing"]),
        history=[
            (
                int(item["effective_from"]),
                int(item["input_micro_per_mtok"]),
                int(item["output_micro_per_mtok"]),
            )
            for item in (history or [])
        ],
    )
