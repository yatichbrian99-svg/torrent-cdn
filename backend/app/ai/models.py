"""Strict request/response models.

Every model forbids unknown fields: a typo such as ``confidental`` must be a 422,
never a silently ignored security flag. All money is ``int`` micro-credits and
``bool`` is rejected where an amount is expected (``bool`` is an ``int``
subclass in Python, so ``True`` would otherwise pass as 1).

The coordinator's placement request deliberately carries **no messages** — the
prompt never leaves the SDK/worker pair (see THREAT_MODEL.md TB1).
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from pydantic import (
    ValidationError as PydanticValidationError,
)

from .errors import InvalidPayload

MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Confidentiality(str, Enum):
    NONE = "none"
    ATTESTED_TEE = "attested-tee"


class NodeType(str, Enum):
    COMPUTE = "compute"
    SEEDER = "seeder"
    BOTH = "both"


class JobStatus(str, Enum):
    PLACED = "placed"
    RUNNING = "running"
    SETTLED = "settled"
    DISPUTED = "disputed"
    FAILED = "failed"
    EXPIRED = "expired"


class AttestationPlatform(str, Enum):
    SEV_SNP = "sev-snp"
    TDX = "tdx"
    NVIDIA_GPU = "nvidia-gpu"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


_Payload = TypeVar("_Payload", bound=_Strict)


def _validate_model_name(value: str) -> str:
    if not MODEL_NAME_RE.match(value):
        raise ValueError("model name must match the allowlist pattern")
    return value


def _validate_money(value: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer number of micro-credits")
    if value < 0:
        raise ValueError(f"{field} must be >= 0")
    if value > 2**63 - 1:
        # The ledger column is BIGINT. Without this the insert failed inside
        # the store and an admin's oversized amount surfaced as a 500 (C10/X2)
        # instead of a refusal naming the field.
        raise ValueError(f"{field} must fit a signed 64-bit integer")
    return value


# ── SDK / coordinator placement ─────────────────────────────────────────────


class PlacementRequest(_Strict):
    """What the coordinator is allowed to know before placement."""

    model: str
    max_tokens: int = Field(default=512, ge=1, le=32768)
    stream: bool = False
    confidential: bool = False
    prompt_tokens_estimate: int = Field(default=0, ge=0, le=1_000_000)
    region: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]*$")
    latency_target_ms: int | None = Field(default=None, ge=1, le=60_000)
    vram_gb: int | None = Field(default=None, ge=1, le=2048)
    max_price_micro: int | None = None

    @field_validator("model")
    @classmethod
    def _model(cls, value: str) -> str:
        return _validate_model_name(value)

    @field_validator("max_price_micro")
    @classmethod
    def _price(cls, value: int | None) -> int | None:
        return value if value is None else _validate_money(value, "max_price_micro")


class PlacementTicket(_Strict):
    """The signed payload inside a placement ticket (what the SDK relies on)."""

    job_id: str
    account_id: str
    node_id: str
    model: str
    confidentiality: Confidentiality
    worker_public_key: str
    max_tokens: int
    max_price_micro: int
    tier: Literal["standard", "confidential"]
    jti: str
    issued_at: int
    expires_at: int

    @field_validator("job_id", "node_id", "jti", "account_id")
    @classmethod
    def _ids(cls, value: str) -> str:
        if not SAFE_ID_RE.match(value):
            raise ValueError("identifier contains invalid characters")
        return value


class TicketResponse(_Strict):
    job_id: str
    model: str
    confidentiality: Confidentiality
    confidentiality_notice: str
    worker_endpoint: str
    worker_public_key: str
    key_attestation_ref: str | None = None
    expires_at: int
    tier: Literal["standard", "confidential"]
    ticket: dict[str, Any]
    coordinator_key_id: str


# ── node registry ───────────────────────────────────────────────────────────


class WorkerRegistrationPayload(_Strict):
    identity_public_key: str = Field(min_length=32, max_length=64)
    session_public_key: str = Field(min_length=32, max_length=64)
    node_type: NodeType = NodeType.COMPUTE
    models: list[str] = Field(default_factory=list, max_length=64)
    gpu_model: str = Field(default="unknown", max_length=64)
    vram_gb: int = Field(default=0, ge=0, le=2048)
    region: str = Field(default="unknown", max_length=64, pattern=r"^[A-Za-z0-9_-]*$")
    price_micro_per_mtok: int = Field(default=0, ge=0, le=10**12)
    confidentiality: Confidentiality = Confidentiality.NONE
    software_version: str = Field(default="0.1.0", max_length=32)
    endpoint: str = Field(default="", max_length=255)
    #: How the coordinator reaches this node. `push` means the worker serves an
    #: endpoint the coordinator dials (everything that works today). `pull` is
    #: the outbound mode: the worker parks a request and the coordinator answers
    #: it (C3). Defaulting to `push` keeps existing workers working unchanged.
    transport: Literal["push", "pull"] = "push"

    @field_validator("models")
    @classmethod
    def _models(cls, values: list[str]) -> list[str]:
        for value in values:
            _validate_model_name(value)
        if len(set(values)) != len(values):
            raise ValueError("models must be unique")
        return values

    @field_validator("price_micro_per_mtok")
    @classmethod
    def _price(cls, value: int) -> int:
        return _validate_money(value, "price_micro_per_mtok")


class HeartbeatPayload(_Strict):
    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    free_vram_gb: int = Field(default=0, ge=0, le=2048)
    loaded_models: list[str] = Field(default_factory=list, max_length=64)
    queue_depth: int = Field(default=0, ge=0, le=1024)
    relay_reachable: bool = True
    sent_at: int


class PullRequestPayload(_Strict):
    """Signed park request (Phase C3). Domain ``tcdn-ai/pull/v1``.

    ``park_nonce`` is single-use: it is spent in Redis after the signature is
    verified, so a replayed body is refused before a park key exists. The node
    id here must match both the path and the authenticated key's node owner.
    """

    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    park_nonce: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    wait_seconds: int = Field(default=25, ge=1, le=60)
    sent_at: int


class PullStartPayload(_Strict):
    """Signed proof for a pull handoff (Phase C4, G3).

    ``claim_id`` is the coordinator's random id for this specific handoff; both
    the start-ack and the later frame upload prove possession of it with the
    node's identity key, so a bare API key cannot act for a node and a node
    cannot act on another node's claim. Domain ``tcdn-ai/pull-start/v1``.
    """

    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    job_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    claim_id: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    sent_at: int


class SignedEnvelope(_Strict):
    """Self-signed request body (registration, heartbeat, receipts).

    ``payload`` is verified as an opaque dict first, then validated against the
    concrete model by the route — signature verification must not depend on the
    parser accepting attacker-shaped fields.

    Use :func:`parse_signed_payload` for that second step. ``Model(**payload)``
    must not be used: pydantic's ``ValidationError`` is not an ``AIError``, so it
    escapes the error handler as a 500, and a non-string key raises ``TypeError``
    before validation even starts.
    """

    payload: dict[str, Any]
    key_id: str = Field(min_length=1, max_length=64)
    alg: Literal["Ed25519"] = "Ed25519"
    sig: str = Field(min_length=16, max_length=256)


def parse_signed_payload(model: type[_Payload], envelope: SignedEnvelope) -> _Payload:
    """Validate an envelope's inner payload, or fail with a clean 422.

    Call this as the **first** statement of the handler: a rejected payload must
    not reach a store lookup, a signature check or any other logic, so the
    rejection is identical whether or not the node exists and nothing is read.

    ``details.fields`` lists ``<path>: <error type>`` for at most ten fields.
    Values are never included — pydantic's raw ``errors()`` echoes the input,
    which for a 100 kB prompt-shaped field would both bloat the response and copy
    attacker data into the client's logs.
    """
    try:
        return model.model_validate(envelope.payload)
    except PydanticValidationError as exc:
        fields: list[str] = []
        for error in exc.errors(include_url=False, include_input=False)[:10]:
            location = ".".join(str(part) for part in error.get("loc", ())) or "payload"
            fields.append(f"{location}: {error.get('type', 'invalid')}")
        raise InvalidPayload(
            f"{model.__name__} payload is invalid",
            details={"fields": fields},
        ) from None


class NodeRegistrationResponse(_Strict):
    node_id: str
    identity_key_id: str
    session_key_id: str
    confidentiality: Confidentiality
    confidentiality_notice: str
    attestation_required: bool
    registered_at: int


# ── execution receipts ──────────────────────────────────────────────────────


class ReceiptPayload(_Strict):
    job_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    node_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    account_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    model: str
    manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    #: ``strict``: a receipt is a signed claim about money. "10" or True is not
    #: 10, and coercing it here made the value the coordinator billed differ in
    #: type from the value the worker signed (C10/X2).
    input_tokens: int = Field(ge=0, le=10**9, strict=True)
    output_tokens: int = Field(ge=0, le=10**9, strict=True)
    output_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    started_at: int
    finished_at: int
    verification: VerificationReceipt | None = None

    @model_validator(mode="after")
    def _times(self) -> ReceiptPayload:
        if self.finished_at < self.started_at:
            raise ValueError("finished_at must not precede started_at")
        return self


class VerificationReceipt(_Strict):
    """Part 3 transcript commitment carried inside an execution receipt.

    Optional: receipts from workers or engines without logprob support remain
    valid, but they carry no verification evidence. ``transcript_source``
    distinguishes real engine logprobs from the development stub's synthetic
    records so a simulated transcript is never mistaken for evidence.
    """

    receipt_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    transcript_root: str = Field(pattern=r"^[0-9a-f]{64}$")
    token_count: int = Field(ge=1, le=10**9)
    engine: str = Field(min_length=1, max_length=32)
    engine_version: str = Field(default="unknown", max_length=64)
    dtype: str = Field(default="unknown", max_length=32)
    quantization: str = Field(default="unknown", max_length=32)
    gpu_class: str = Field(default="unknown", max_length=64)
    model_version: str | None = Field(default=None, max_length=64)
    sampling_params: dict[str, Any] = Field(default_factory=dict)
    prompt_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    transcript_source: Literal["engine", "simulated"] = "engine"
    attestation_ref: str | None = Field(default=None, max_length=128)
    instance_key_id: str | None = Field(default=None, max_length=64)


class AckPayload(_Strict):
    job_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    tokens_received: int = Field(ge=0, le=10**9)
    output_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    acked_at: int


class GatewayMeasurement(_Strict):
    """What the coordinator's own gateway observed, in gateway mode.

    The gateway holds the plaintext completion, so it can count the tokens it
    actually received instead of accepting the worker's claim. This is an
    **internal** record: it is written by ``Coordinator.submit_gateway_measurement``
    and has no HTTP route, so a customer can never assert it (that would let the
    payer price their own job — exactly the bug the ack-as-authority design had).
    """

    job_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    prompt_tokens: int = Field(ge=0, le=10**9)
    completion_tokens: int = Field(ge=0, le=10**9)
    #: Token frames the worker streamed. A lower bound on the real count: it is
    #: kept as evidence that the gateway saw a stream, not just a transcript.
    token_frames: int = Field(ge=0, le=10**9)
    output_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    measured_at: int


class SettlementResponse(_Strict):
    job_id: str
    status: JobStatus
    billable_input_tokens: int
    billable_output_tokens: int
    total_micro: int
    compute_micro: int
    seeder_micro: int
    platform_micro: int
    reason: str | None = None


class VerificationReceiptResponse(_Strict):
    """What a receipt for a verification run gets back.

    A verification run reports on the customer receipt route because the wire
    must not tell the run apart from a customer job (C9/X4). Nothing settles
    and no customer money moves, so the answer carries the comparison state
    and the verifier's payout instead of a settlement.
    """

    status: str
    outcome: str | None = None
    faulty_nodes: list[str] = Field(default_factory=list)
    payout_micro: int = 0
    reason: str | None = None


# ── attestation ─────────────────────────────────────────────────────────────


class AttestationEvidencePayload(_Strict):
    node_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    platform: AttestationPlatform
    nonce: str = Field(min_length=16, max_length=128)
    session_key_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    report_b64: str = Field(min_length=16, max_length=1_000_000)
    cert_chain_pem: list[str] = Field(default_factory=list, max_length=8)
    issued_at: int


class AttestationVerdict(_Strict):
    node_id: str
    platform: AttestationPlatform
    status: Literal["verified", "rejected", "simulated"]
    confidentiality: Confidentiality
    nonce: str
    session_key_sha256: str
    measurement: str | None = None
    tcb: str | None = None
    verifier: str
    issued_at: int
    expires_at: int
    reason: str | None = None


# ── catalogue / account ─────────────────────────────────────────────────────


class ModelInfo(_Strict):
    model_id: str
    name: str
    format: str
    manifest_hash: str
    size_bytes: int
    required_vram_gb: int
    license_note: str
    allowlisted: bool
    input_micro_per_mtok: int
    output_micro_per_mtok: int
    confidential_input_micro_per_mtok: int
    confidential_output_micro_per_mtok: int
    launch_pricing_until: str


class BalanceResponse(_Strict):
    account_id: str
    credits: float
    micro_credits: int
    held_micro: int
    available_micro: int


class UsageRecord(_Strict):
    job_id: str
    model: str
    status: str
    input_tokens: int
    output_tokens: int
    total_micro: int
    created_at: int


class UsageResponse(_Strict):
    account_id: str
    jobs: list[UsageRecord]
    total_micro: int


class CoordinatorKeyResponse(_Strict):
    bundle: dict[str, Any]
    revocations: dict[str, Any]


class KillSwitchRequest(_Strict):
    """Flip the money-out switch (checklist 5.9). A reason is mandatory: an
    unexplained stop on refunds and payouts is unreviewable afterwards."""

    paused: bool
    reason: str = Field(min_length=3, max_length=300)


class RefundRequest(_Strict):
    """An admin credit adjustment. Money only moves as a ledger entry (4.6)."""

    account_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    amount_micro: int = Field(strict=True)
    reason: str = Field(min_length=3, max_length=500)
    #: Operator reference (ticket id). Required because it is the idempotency
    #: key: a retried refund must not credit the account twice.
    reference: str = Field(min_length=1, max_length=128)

    @field_validator("amount_micro")
    @classmethod
    def _amount(cls, value: int) -> int:
        value = _validate_money(value, "amount_micro")
        if value == 0:
            raise ValueError("amount_micro must be greater than zero")
        return value
