"""Worker placement.

Hard filters first (a rejected candidate is never scored), then a weighted score
with a small random jitter so equally good workers do not become a hot spot.
The confidential filter is absolute: if no candidate has a live, verified
attestation the placement fails with ``no_attested_worker`` — there is no
downgrade path anywhere in this module.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from .clock import now_unix
from .errors import NoEligibleWorker
from .models import Confidentiality, NodeType


@dataclass(frozen=True)
class WorkerCandidate:
    node_id: str
    owner_id: str
    node_type: NodeType
    models: frozenset[str]
    vram_gb: int
    region: str
    price_micro_per_mtok: int
    reputation: int = 50
    load: float = 0.0
    latency_ms_p95: int = 200
    healthy: bool = True
    suspended: bool = False
    confidentiality: Confidentiality = Confidentiality.NONE
    attestation_expires_at: int | None = None
    attestation_verdict: str | None = None
    #: The worker's published HTTPS endpoint; empty means a push node the
    #: coordinator cannot dial, which is a hard rejection rather than a job that
    #: fails after the hold exists.
    endpoint: str = ""
    #: `push` (coordinator dials ``endpoint``) or `pull` (the node parks a
    #: request; C3). C2 records it and filters on it, but no node is parked yet.
    transport: str = "push"
    #: True only while a pull node has a live parked request.
    parked: bool = False
    #: Measured enqueue->pop p95 for a pull node, or None before the first
    #: samples. ``parked`` and this field are filled at selection time.
    dispatch_ms_p95: int | None = None

    @property
    def attested(self) -> bool:
        return (
            self.confidentiality is Confidentiality.ATTESTED_TEE
            and self.attestation_verdict == "verified"
            and self.attestation_expires_at is not None
        )


@dataclass(frozen=True)
class Requirements:
    model: str
    vram_gb: int | None = None
    region: str | None = None
    latency_target_ms: int | None = None
    max_price_micro: int | None = None
    confidential: bool = False
    #: Development only: a *simulated* attestation verdict may satisfy the
    #: confidential gate. Production sets this False (config.py enforces that
    #: simulated attestation itself is off there), so a simulated verdict can
    #: never route a real confidential job.
    allow_simulated_attestation: bool = False
    #: True for the gateway's own placement, which can dispatch a pull job
    #: through the parked-request path. False for SDK/direct placements: the
    #: client dials the worker itself, which cannot work for a pull node.
    via_gateway: bool = False
    #: True for the redundant-execution placement. A pull node carries one over
    #: the pull transport exactly like any other job (V2), so this no longer
    #: excludes a transport.
    verification: bool = False


@dataclass
class Selection:
    worker: WorkerCandidate
    score: float
    considered: int
    rejected: dict[str, int] = field(default_factory=dict)
    #: True when a candidate with no ``owner_id`` was eligible while owners were
    #: being excluded: the exclusion fell back to node ids only for that node,
    #: and the verification record has to say so.
    owner_unknown: bool = False


def _reject_reason(node: WorkerCandidate, req: Requirements, now: int) -> str | None:
    if node.suspended:
        return "suspended"
    if not node.healthy:
        return "unhealthy"
    if node.node_type is NodeType.SEEDER:
        return "not_a_compute_node"
    # Transport is a hard filter, before scoring. A pull node only makes sense
    # for a placement the coordinator itself dispatches (the gateway), and only
    # while it is parked; a push node must have an endpoint to dial. Rejecting
    # these here means the gateway's `no_worker_endpoint` is a defence in depth
    # rather than the first place a missing endpoint is noticed.
    if node.transport == "pull":
        if not req.via_gateway:
            return "pull_requires_gateway"
        if not node.parked:
            return "pull_not_parked"
    elif node.transport != "push":
        return "unknown_transport"
    elif not node.endpoint:
        return "no_endpoint"
    if req.model not in node.models:
        return "model_not_loaded"
    if req.vram_gb is not None and node.vram_gb < req.vram_gb:
        return "insufficient_vram"
    if req.region is not None and node.region != req.region:
        return "region_mismatch"
    if (
        req.latency_target_ms is not None
        and node.latency_ms_p95 > req.latency_target_ms
    ):
        return "latency_target_missed"
    if (
        req.max_price_micro is not None
        and node.price_micro_per_mtok > req.max_price_micro
    ):
        return "price_above_cap"
    if node.load >= 0.99:
        return "at_capacity"
    if req.confidential:
        if node.confidentiality is not Confidentiality.ATTESTED_TEE:
            return "not_confidential_capable"
        acceptable = {"verified"}
        if req.allow_simulated_attestation:
            acceptable.add("simulated")
        if node.attestation_verdict not in acceptable:
            return "attestation_not_verified"
        if node.attestation_expires_at is None or node.attestation_expires_at <= now:
            return "attestation_expired"
    return None


def score(node: WorkerCandidate, req: Requirements) -> float:
    """Higher is better. Reputation dominates, then price, latency, and load."""
    price_penalty = min(
        1.0, node.price_micro_per_mtok / 50_000_000
    )  # 50 credits/1M = max
    # Pull nodes have no dial latency; use the measured enqueue->pop p95 (or
    # the flagged 250 ms default) instead of the heartbeat's dial figure.
    latency_ms = node.latency_ms_p95
    if node.transport == "pull" and node.dispatch_ms_p95 is not None:
        latency_ms = node.dispatch_ms_p95
    latency_penalty = min(1.0, latency_ms / 2000.0)
    region_bonus = 0.15 if req.region and node.region == req.region else 0.0
    return round(
        (node.reputation / 100.0) * 0.55
        + (1.0 - price_penalty) * 0.20
        + (1.0 - latency_penalty) * 0.15
        + (1.0 - node.load) * 0.10
        + region_bonus,
        6,
    )


def select_worker(
    candidates: list[WorkerCandidate],
    req: Requirements,
    *,
    now: int | None = None,
    rng: random.Random | None = None,
    exclude: frozenset[str] = frozenset(),
    exclude_owners: frozenset[str] = frozenset(),
) -> Selection:
    """Pick the best eligible worker.

    ``exclude`` and ``exclude_owners`` exist for redundant execution: a
    verification run must land on a different *operator*, and filtering after
    selection would silently fall back to the same one when it is the only
    candidate. A node whose ``owner_id`` is unknown (NULL) cannot be matched
    against the owner set; it is excluded only by node id and the selection is
    flagged ``owner_unknown`` so the caller can record that the pairing was
    weaker than it looks.
    """
    now_ts = int(now if now is not None else now_unix())
    rng = rng or random.SystemRandom()

    eligible: list[WorkerCandidate] = []
    rejected: dict[str, int] = {}
    owner_unknown = False
    for node in candidates:
        if node.node_id in exclude:
            rejected["excluded"] = rejected.get("excluded", 0) + 1
            continue
        if node.owner_id and node.owner_id in exclude_owners:
            rejected["same_owner"] = rejected.get("same_owner", 0) + 1
            continue
        reason = _reject_reason(node, req, now_ts)
        if reason is None:
            if exclude_owners and not node.owner_id:
                owner_unknown = True
            eligible.append(node)
        else:
            rejected[reason] = rejected.get(reason, 0) + 1

    if not eligible:
        code = "no_attested_worker" if req.confidential else "no_eligible_worker"
        raise NoEligibleWorker(
            "no worker satisfies this request",
            code=code,
            details={"rejected": rejected},
        )

    scored = [(score(node, req) + rng.random() * 0.01, node) for node in eligible]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best = scored[0]
    return Selection(
        worker=best,
        score=best_score,
        considered=len(candidates),
        rejected=rejected,
        # Only meaningful for the node actually chosen: the flag is about the
        # pairing, not about some other candidate that was considered.
        owner_unknown=owner_unknown and not best.owner_id,
    )
