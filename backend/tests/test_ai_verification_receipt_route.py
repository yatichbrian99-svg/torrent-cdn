# ruff: noqa: F811 -- the ai_http fixture is imported for reuse.
"""C10/Z2: a verification run reports on the same receipt route as any job.

The pull soak logged ``receipt submission failed: HTTPStatusError`` on every
verification run. The worker reports its final receipt over HTTP to
``/api/ai/v1/jobs/{job_id}/receipt`` and cannot tell a verification run from a
customer job -- by design (C9: the run must be indistinguishable on the wire).
The coordinator, however, looked the id up in ``ai_jobs`` only, so a shadow job
id (which has no customer row) answered 404 ``not_found`` even though the run
was real and assigned. The gateway's own frame-path submission is what settled
those runs, which is why the sample still completed while the worker kept
seeing failures.

These tests pin the joint: a receipt for a known shadow job is accepted and
recorded exactly once; a receipt for an id nobody knows is still a 404.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from app.ai import crypto
from app.ai.errors import AIError, NotFoundError, ReceiptError
from app.ai.models import SignedEnvelope
from app.ai.receipts import RECEIPT_DOMAIN
from app.ai.store import JobRecord, Split, VerificationRecord
from app.ai.worker import RECEIPT_FAILURE_BODY_CHARS, receipt_failure_detail
from tests.test_ai_signed_inputs import ai_http  # noqa: F401


def test_receipt_failure_detail_keeps_the_status_and_the_code():
    request = httpx.Request("POST", "http://coordinator/api/ai/v1/jobs/x/receipt")
    response = httpx.Response(
        409,
        json={"error": {"code": "duplicate_receipt", "message": "already"}},
        request=request,
    )
    exc = httpx.HTTPStatusError("409", request=request, response=response)
    detail = receipt_failure_detail(exc)
    assert "status=409" in detail
    assert "duplicate_receipt" in detail


def test_receipt_failure_detail_is_bounded():
    request = httpx.Request("POST", "http://coordinator/api/ai/v1/jobs/x/receipt")
    response = httpx.Response(500, content=b"x" * 10_000, request=request)
    exc = httpx.HTTPStatusError("500", request=request, response=response)
    detail = receipt_failure_detail(exc)
    assert len(detail) < RECEIPT_FAILURE_BODY_CHARS + 64


def test_a_transport_failure_has_no_body_to_report():
    assert receipt_failure_detail(httpx.ConnectError("refused")) == ""


def _signed_receipt(agent, *, job_id: str, output_sha256: str) -> SignedEnvelope:
    payload = {
        "job_id": job_id,
        "node_id": agent.identity.node_id,
        "output_sha256": output_sha256,
        "input_tokens": 4,
        "output_tokens": 2,
        "finished_at": 1,
    }
    return SignedEnvelope(
        payload=payload,
        key_id=agent.identity.identity_key_id,
        alg="Ed25519",
        sig=crypto.sign(RECEIPT_DOMAIN, payload, agent.identity.identity_private_key),
    )


@pytest.mark.asyncio
async def test_a_verification_receipt_is_accepted_on_the_receipt_route(
    ai_env, ai_worker_factory
):
    primary = await ai_worker_factory()
    verifier = await ai_worker_factory()
    customer_job = uuid.uuid4().hex
    shadow_job = uuid.uuid4().hex
    await ai_env.store.save_verification(
        VerificationRecord(
            job_id=customer_job,
            account_id=ai_env.account_id,
            primary_node_id=primary.identity.node_id,
            verification_job_id=shadow_job,
            verification_node_id=verifier.identity.node_id,
            status="dispatched",
        )
    )

    await ai_env.coordinator.submit_receipt(
        _signed_receipt(verifier, job_id=shadow_job, output_sha256="a" * 64)
    )

    record = await ai_env.store.get_verification(customer_job)
    assert record is not None
    assert record.shadow_output_sha256 == "a" * 64


@pytest.mark.asyncio
async def test_the_same_verification_receipt_twice_is_recorded_once(
    ai_env, ai_worker_factory
):
    """The worker's HTTP report and the gateway's frame-path report both land."""
    primary = await ai_worker_factory()
    verifier = await ai_worker_factory()
    customer_job = uuid.uuid4().hex
    shadow_job = uuid.uuid4().hex
    await ai_env.store.save_verification(
        VerificationRecord(
            job_id=customer_job,
            account_id=ai_env.account_id,
            primary_node_id=primary.identity.node_id,
            verification_job_id=shadow_job,
            verification_node_id=verifier.identity.node_id,
            status="dispatched",
        )
    )
    envelope = _signed_receipt(verifier, job_id=shadow_job, output_sha256="b" * 64)
    await ai_env.coordinator.submit_receipt(envelope)
    await ai_env.coordinator.submit_receipt(envelope)
    record = await ai_env.store.get_verification(customer_job)
    assert record is not None and record.shadow_output_sha256 == "b" * 64
    paid = [e for e in ai_env.store.ledger.entries if e.kind == "verification_compute"]
    assert len(paid) <= 1


MODEL = "llama-3.1-8b-instruct"


async def _confirmed_probe(ai_env, probe_id: str, accepted: str) -> None:
    await ai_env.coordinator.register_canary_probe(
        model_id=MODEL,
        probe_id=probe_id,
        messages=[{"role": "user", "content": "Reply with exactly: blue"}],
    )
    for source in ("engine-a", "engine-b"):
        await ai_env.coordinator.record_canary_observation(
            model_id=MODEL,
            probe_id=probe_id,
            output_sha256=accepted * 64,
            source=source,
        )


@pytest.mark.asyncio
async def test_a_canary_receipt_is_accepted_and_a_replay_does_not_reprobe(
    ai_env, ai_worker_factory
):
    """The soak's remaining ``404 unknown_job`` lines were canary receipts."""
    agent = await ai_worker_factory()
    node_id = agent.identity.node_id
    ai_env.store.nodes[node_id].models = [MODEL]
    await _confirmed_probe(ai_env, "canary-1", "a")
    await _confirmed_probe(ai_env, "canary-2", "b")
    assignment = await ai_env.coordinator.schedule_canary(node_id, reason="test")
    assert assignment is not None
    run_id = assignment["job_id"]

    # A mismatch on a confirmed probe schedules one re-probe with another
    # canary. The worker's HTTP post and the gateway's frame-path read are the
    # same receipt, so the second delivery must not schedule a second one.
    envelope = _signed_receipt(agent, job_id=run_id, output_sha256="f" * 64)
    await ai_env.coordinator.submit_receipt(envelope)
    first_runs = await ai_env.store.list_canary_runs()
    replay = await ai_env.coordinator.submit_receipt(envelope)
    replay_runs = await ai_env.store.list_canary_runs()
    assert isinstance(replay, dict) and replay["status"] == "replay"
    assert len(replay_runs) == len(first_runs)


@pytest.mark.asyncio
async def test_a_canary_run_can_only_be_acknowledged_by_its_own_node(
    ai_env, ai_worker_factory
):
    """The canary branch runs before any existence check on the job.

    It must still tie the run to the node it was scheduled on: otherwise any
    registered worker can mark another node's probe ``http_acknowledged``, and
    the real node's delivery is then reported as a replay and never consumed.
    """
    victim = await ai_worker_factory()
    attacker = await ai_worker_factory()
    ai_env.store.nodes[victim.identity.node_id].models.append(MODEL)
    await _confirmed_probe(ai_env, "canary-own-1", "a")
    await _confirmed_probe(ai_env, "canary-own-2", "b")
    assignment = await ai_env.coordinator.schedule_canary(
        victim.identity.node_id, reason="test"
    )
    assert assignment is not None
    run_id = assignment["job_id"]

    with pytest.raises(ReceiptError) as excinfo:
        await ai_env.coordinator.submit_receipt(
            _signed_receipt(attacker, job_id=run_id, output_sha256="0" * 64)
        )
    assert excinfo.value.code == "receipt_node_mismatch"
    run = await ai_env.store.get_canary_run(run_id)
    assert run is not None and run.reason != "http_acknowledged"


@pytest.mark.asyncio
async def test_the_http_route_answers_200_with_the_comparison_state(
    ai_env, ai_worker_factory, ai_http
):
    """The response model must accept the verification shape, not only 4xx paths."""
    primary = await ai_worker_factory()
    verifier = await ai_worker_factory()
    customer_job = uuid.uuid4().hex
    shadow_job = uuid.uuid4().hex
    await ai_env.store.save_verification(
        VerificationRecord(
            job_id=customer_job,
            account_id=ai_env.account_id,
            primary_node_id=primary.identity.node_id,
            verification_job_id=shadow_job,
            verification_node_id=verifier.identity.node_id,
            status="dispatched",
        )
    )
    envelope = _signed_receipt(verifier, job_id=shadow_job, output_sha256="d" * 64)
    async with ai_http() as client:
        response = await client.post(
            f"/api/ai/v1/jobs/{shadow_job}/receipt",
            json=envelope.model_dump(),
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "awaiting_primary"
    assert "payout_micro" in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "expected_reason"),
    [
        (
            {
                "status": "awaiting_extra",
                "executions": 3,
                "detail": "needs 3 independent owners; best hash has 2",
            },
            "needs 3 independent owners; best hash has 2",
        ),
        (
            {
                "status": "completed",
                "outcome": "inconclusive",
                "faulty_nodes": [],
                "detail": "owner_majority_not_reached",
            },
            "owner_majority_not_reached",
        ),
    ],
)
async def test_a_comparison_shape_with_extra_keys_does_not_500_the_route(
    ai_env, ai_worker_factory, ai_http, monkeypatch, result, expected_reason
):
    """C10/S-a: every verification receipt of the run got ``500 unknown``.

    ``_reconcile_verification`` answers ``awaiting_extra`` with ``executions``
    and ``detail``, and ``completed`` with ``detail``. Neither key is a field of
    the strict ``VerificationReceiptResponse``, so the wrap
    ``VerificationReceiptResponse(**result)`` raised a pydantic ValidationError
    inside the request: the worker saw a 500 with no stable code (52 of 52
    verification receipts in S-a) while the frame path settled the run anyway.
    The response is built from the model's own fields, and the reconciler's
    diagnostic is carried in ``reason`` -- the one free-text field the model
    has -- rather than crashing on it.
    """
    primary = await ai_worker_factory()
    verifier = await ai_worker_factory()
    customer_job = uuid.uuid4().hex
    shadow_job = uuid.uuid4().hex
    await ai_env.store.save_verification(
        VerificationRecord(
            job_id=customer_job,
            account_id=ai_env.account_id,
            primary_node_id=primary.identity.node_id,
            verification_job_id=shadow_job,
            verification_node_id=verifier.identity.node_id,
            status="dispatched",
        )
    )

    async def reconciler(job_id: str) -> dict:
        assert job_id == customer_job
        return dict(result)

    monkeypatch.setattr(ai_env.coordinator, "_reconcile_verification", reconciler)
    envelope = _signed_receipt(verifier, job_id=shadow_job, output_sha256="e" * 64)
    async with ai_http() as client:
        response = await client.post(
            f"/api/ai/v1/jobs/{shadow_job}/receipt",
            json=envelope.model_dump(),
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == result["status"]
    assert body["reason"] == expected_reason
    assert "payout_micro" in body
    assert "executions" not in body


@pytest.mark.asyncio
async def test_an_unknown_job_is_still_not_found(ai_env, ai_worker_factory):
    """Accepting shadow receipts must not turn the route into a wildcard."""
    verifier = await ai_worker_factory()
    with pytest.raises(NotFoundError):
        await ai_env.coordinator.submit_receipt(
            _signed_receipt(verifier, job_id=uuid.uuid4().hex, output_sha256="c" * 64)
        )


# ── Z2: what the route-merge must not have opened ───────────────────────────
#
# The route now accepts two document shapes on one path. The dispatch below is
# by *content*: a known customer job never becomes a verification or canary
# record just because the payload carries receipt fields, and a shadow/canary
# run only ever pays the node it was assigned to. These four tests are the
# attacks that mixture makes thinkable.


async def _customer_job(ai_env, node_id: str, *, account_id: str | None = None) -> str:
    job_id = uuid.uuid4().hex
    await ai_env.store.create_job(
        JobRecord(
            job_id=job_id,
            account_id=account_id or ai_env.account_id,
            node_id=node_id,
            model=MODEL,
            manifest_hash="a" * 64,
            status="dispatched",
            tier="standard",
            confidentiality="none",
            max_tokens=8,
            max_price_micro=1_000,
            prompt_tokens_estimate=2,
            hold_micro=100,
            ticket_hash="b" * 64,
            price_effective_from=0,
            split=Split(compute_pct=70, seeder_pct=10, platform_pct=20),
            created_at=int(ai_env.coordinator.clock()),
            dispatched_at=int(ai_env.coordinator.clock()),
        )
    )
    return job_id


async def _ledger_rows(ai_env, job_id: str) -> list:
    return [e for e in ai_env.store.ledger.entries if e.job_id == job_id]


@pytest.mark.asyncio
async def test_a_verification_receipt_cannot_settle_a_customer_job(
    ai_env, ai_worker_factory
):
    """A receipt that carries verification fields does not make the job a run."""
    primary = await ai_worker_factory()
    verifier = await ai_worker_factory()
    job_id = await _customer_job(ai_env, primary.identity.node_id)
    balance = await ai_env.store.balance_micro(ai_env.account_id)

    with pytest.raises(ReceiptError) as excinfo:
        await ai_env.coordinator.submit_receipt(
            _signed_receipt(verifier, job_id=job_id, output_sha256="e" * 64)
        )
    assert excinfo.value.code == "receipt_node_mismatch"
    job = await ai_env.store.get_job(job_id)
    assert job is not None and job.status == "dispatched"
    assert await _ledger_rows(ai_env, job_id) == []
    assert await ai_env.store.balance_micro(ai_env.account_id) == balance


@pytest.mark.asyncio
async def test_a_receipt_from_a_node_that_was_not_assigned_is_refused(
    ai_env, ai_worker_factory
):
    """Same shape, no verification record anywhere: the assignment is the check."""
    assigned = await ai_worker_factory()
    other = await ai_worker_factory()
    job_id = await _customer_job(ai_env, assigned.identity.node_id)

    with pytest.raises(ReceiptError) as excinfo:
        await ai_env.coordinator.submit_receipt(
            _signed_receipt(other, job_id=job_id, output_sha256="7" * 64)
        )
    assert excinfo.value.code == "receipt_node_mismatch"
    job = await ai_env.store.get_job(job_id)
    assert job is not None and job.status == "dispatched"
    assert await _ledger_rows(ai_env, job_id) == []


@pytest.mark.asyncio
async def test_a_receipt_cannot_reach_another_accounts_job(ai_env, ai_worker_factory):
    """A node assigned in one account cannot settle an id belonging to another."""
    theirs = await ai_worker_factory()
    ours = await ai_worker_factory()
    other_account = "22222222-2222-4222-8222-222222222222"
    await ai_env.store.credit(
        other_account,
        500_000,
        source="gateway:test",
        idempotency_key="other-account-credits",
        kind="credit_purchase",
    )
    job_id = await _customer_job(
        ai_env, theirs.identity.node_id, account_id=other_account
    )
    before = await ai_env.store.balance_micro(other_account)

    with pytest.raises(ReceiptError) as excinfo:
        await ai_env.coordinator.submit_receipt(
            _signed_receipt(ours, job_id=job_id, output_sha256="9" * 64)
        )
    assert excinfo.value.code == "receipt_node_mismatch"
    assert await ai_env.store.balance_micro(other_account) == before
    job = await ai_env.store.get_job(job_id)
    assert job is not None and job.status == "dispatched"


@pytest.mark.asyncio
async def test_only_the_assigned_verifier_can_report_a_verification_run(
    ai_env, ai_worker_factory
):
    """A shadow id is not a capability: the record's node signs for it."""
    primary = await ai_worker_factory()
    verifier = await ai_worker_factory()
    impostor = await ai_worker_factory()
    customer_job = uuid.uuid4().hex
    shadow_job = uuid.uuid4().hex
    await ai_env.store.save_verification(
        VerificationRecord(
            job_id=customer_job,
            account_id=ai_env.account_id,
            primary_node_id=primary.identity.node_id,
            verification_job_id=shadow_job,
            verification_node_id=verifier.identity.node_id,
            status="dispatched",
        )
    )

    with pytest.raises(AIError):
        await ai_env.coordinator.submit_receipt(
            _signed_receipt(impostor, job_id=shadow_job, output_sha256="3" * 64)
        )
    record = await ai_env.store.get_verification(customer_job)
    assert record is not None and record.shadow_output_sha256 is None
    assert await _ledger_rows(ai_env, shadow_job) == []
