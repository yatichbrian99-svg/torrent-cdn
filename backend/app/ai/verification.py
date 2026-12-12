"""Result verification — deterministic sampling entry point.

The coordinator-side sampler here is the *job selection* layer. Its bucket is
``HMAC-SHA-256(coordinator_secret, domain || job_id)``, not ``sha256(salt ||
job_id)``: the job id alone is not enough to recompute it, and the operator
always knows the job id (it has to run the job). A fixed public salt let a node
predict which jobs would be checked and behave honestly only for those.

The Part 3 commitment protocol, tolerance re-scoring and verdict shapes live in
:mod:`app.ai.verification2`; placement still calls this sampler (checklist 6.1),
whose remaining limits — the decision is taken at placement rather than after a
commitment, and the sample only covers gateway-mode jobs — are stated in
``LIMITATIONS.md`` where a buyer reads them.

This module is retained so existing coordinator paths and audit tooling that
already import ``VerificationSampler`` / ``VerificationOutcome`` keep working.
New code should import from :mod:`app.ai.verification2` for the transcript
commitment / challenge / tolerance verifier path.

Honest limitation, stated in the docs as well: verification gives
**probabilistic** assurance through spot-checking. Receipts prove which code ran
and what it claimed; they cannot prove an output is correct.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass

#: Domain separation: the same secret may also key other coordinator functions,
#: so the sample MAC is bound to its own label (and to nothing else).
SAMPLE_DOMAIN = b"tcdn-ai/verification/sample/v1"
#: Bucket resolution. ``sample_pct`` is expressed in percent, so each percent is
#: 100 buckets; 3 % is 300 of 10,000.
BUCKETS = 10_000


@dataclass(frozen=True)
class VerificationDecision:
    sampled: bool
    bucket: int
    reason: str


@dataclass(frozen=True)
class VerificationOutcome:
    status: str  # agreed | majority | inconclusive | not_sampled
    faulty_nodes: tuple[str, ...]
    detail: str


class VerificationSampler:
    """Keyed sample selection.

    ``secret`` is coordinator-side and never sent to a worker, so two
    coordinators with different secrets sample different jobs and a node cannot
    derive the decision from the job id it was handed.
    """

    def __init__(self, sample_pct: int, *, secret: bytes) -> None:
        if not 0 <= sample_pct <= 100:
            raise ValueError("sample_pct must be between 0 and 100")
        if not secret:
            raise ValueError("sampling secret must be non-empty")
        self.sample_pct = sample_pct
        self._secret = bytes(secret)

    def decide(self, job_id: str) -> VerificationDecision:
        mac = hmac.new(
            self._secret,
            SAMPLE_DOMAIN + b":" + job_id.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        bucket = int.from_bytes(mac[:8], "big") % BUCKETS
        sampled = bucket < self.sample_pct * 100
        return VerificationDecision(
            sampled=sampled,
            bucket=bucket,
            reason="keyed_sample" if sampled else "outside_sample",
        )


def resolve_executions(
    *,
    job_id: str,
    outputs: dict[str, str],
    owners: dict[str, str] | None = None,
    majority_owners: int = 3,
    eligible_owners: set[str] | None = None,
) -> VerificationOutcome:
    """Compare output hashes from independent workers.

    ``outputs`` maps worker node id → output SHA-256, and ``owners`` maps node id
    → owner id. **An owner is one vote.** Two rules decide whether the evidence
    is strong enough to penalise anyone (C8/V2):

    * the agreeing hash must be held by at least ``majority_owners`` distinct
      owners (default 3), and the owners holding every other hash together must
      be strictly fewer; and
    * any hash whose owners contradict themselves (one owner, two nodes, two
      different outputs) is thrown away before counting, because such an owner
      is not a reliable vote in either direction.

    Two independent cheaters forging the same text therefore do **not** make a
    majority against one honest execution: that shape is inconclusive. This is
    the C7/C1 finding -- the owner-collapse rule stopped a same-owner pair, but
    two owners were still enough to take 20 reputation from an honest node 103
    times in one 15-minute soak.

    ``eligible_owners`` is the Sybil gate (C8/V4): when given, votes from an
    owner outside the set are dropped entirely, in both directions. A fresh
    unverified account can therefore neither help form a majority nor be
    penalised by one -- its node is simply not part of this verdict, and the
    canary path is what can still stop it.

    When ``owners`` is omitted every node counts as its own owner, which is what
    the pure resolver tests ask for.
    """
    if len(outputs) < 2:
        return VerificationOutcome("not_sampled", (), "fewer than two executions")
    hashes = list(outputs.values())
    if len(set(hashes)) == 1:
        return VerificationOutcome("agreed", (), "all executions agree")
    identity: dict[str, str] = owners or {}
    by_owner: dict[str, set[str]] = {}
    for node, digest in outputs.items():
        owner = identity.get(node, node)
        if eligible_owners is not None and owner not in eligible_owners:
            continue
        by_owner.setdefault(owner, set()).add(digest)
    counts: dict[str, int] = {}
    for digests in by_owner.values():
        if len(digests) == 1:
            digest = next(iter(digests))
            counts[digest] = counts.get(digest, 0) + 1
    if not counts:
        # Every owner contradicted itself (or only one owner is involved), so
        # no hash has an independent voice: nothing to attribute.
        return VerificationOutcome(
            "inconclusive",
            (),
            "no eligible owner cast a consistent vote"
            if eligible_owners is not None
            else "no hash is supported by a consistent owner",
        )
    ranked = sorted(counts.values(), reverse=True)
    best_hash, best_count = max(counts.items(), key=lambda kv: kv[1])
    if len(ranked) > 1 and ranked[0] == ranked[1]:
        return VerificationOutcome(
            "inconclusive",
            (),
            f"top hashes are tied at {best_count} owner(s)",
        )
    minority_owners = sum(
        count for digest, count in counts.items() if digest != best_hash
    )
    if best_count >= majority_owners and minority_owners < best_count:
        faulty = tuple(
            node
            for node, digest in outputs.items()
            if digest != best_hash
            and (eligible_owners is None or identity.get(node, node) in eligible_owners)
        )
        return VerificationOutcome(
            "majority",
            faulty,
            f"majority hash {best_hash[:12]}… agreed by {best_count} owners, "
            f"minority {minority_owners}",
        )
    return VerificationOutcome(
        "inconclusive",
        (),
        f"needs {majority_owners} independent owners; best hash has {best_count}",
    )
