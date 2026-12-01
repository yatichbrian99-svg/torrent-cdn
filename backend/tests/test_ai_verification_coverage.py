"""C6b/Part 3: verification coverage is measured, not assumed.

The 10-minute verification soak produced 78 scheduled and zero completed
comparisons: without a coverage figure that looked like a working feature. The
admin report must say sampled / completed / lost-by-reason, so a fleet that
cannot verify (one owner) is visible instead of silent.
"""

from __future__ import annotations

import uuid

import pytest

from app.ai.config import AISettings
from app.ai.store import VERIFICATION_LOST_STATUSES, MemoryStore, VerificationRecord


def _store() -> MemoryStore:
    return MemoryStore(
        AISettings(environment="development", api_key_pepper="coverage-test")
    )


def _record(status: str, reason: str | None = None) -> VerificationRecord:
    return VerificationRecord(
        job_id=uuid.uuid4().hex,
        account_id=str(uuid.uuid4()),
        primary_node_id="node_primary",
        verification_job_id=uuid.uuid4().hex,
        verification_node_id="node_secondary",
        status=status,
        reason=reason,
    )


@pytest.mark.asyncio
async def test_coverage_counts_completed_and_lost_by_reason():
    store = _store()
    for record in (
        _record("completed"),
        _record("completed"),
        _record("no_alternate_node"),
        _record("dispatch_failed", "verification_transport_failed"),
        _record("scheduled"),
    ):
        await store.save_verification(record)

    report = await store.verification_coverage()
    assert report["sampled"] == 5
    assert report["completed"] == 2
    assert report["lost_samples"] == 2
    assert report["in_flight"] == 1
    assert report["coverage"] == 0.4
    assert report["lost_sample_rate"] == 0.4
    assert report["by_status"]["scheduled"] == 1
    assert report["lost_by_reason"]["no_alternate_node"] == 1
    assert report["lost_by_reason"]["verification_transport_failed"] == 1


@pytest.mark.asyncio
async def test_an_empty_ledger_reports_none_not_one_hundred_percent():
    report = await _store().verification_coverage()
    assert report["sampled"] == 0
    # None, never 1.0: no samples is not perfect coverage.
    assert report["coverage"] is None
    assert report["lost_sample_rate"] is None


def test_every_terminal_failure_is_a_lost_sample():
    assert VERIFICATION_LOST_STATUSES == {
        "dispatch_failed",
        "no_alternate_node",
        "no_alternate_endpoint",
        "daily_cap_reached",
        "skipped_nondeterministic",
        # C9/L1: no slot in the verification lane is a lost sample too.
        "lost_sample",
    }
