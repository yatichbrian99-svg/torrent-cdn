"""V2/V3: verification over both transports, escalation, and its blast radius.

The rules these tests pin down:

* only an exact-reproduction request is sampled, and a skipped sample says why;
* the verifier differs from the primary by node id **and** owner id, with a
  NULL-owner node flagged instead of silently trusted;
* a disagreement escalates to a third execution on a third operator and the
  existing majority rule decides — nobody is penalised on two-way evidence;
* a pull node is a verification executor like any other, and its envelope is
  indistinguishable from a customer job's;
* no verification run ever touches the customer's ledger or holds.

The escalation tests use real in-process workers over the real encrypted
transport, with distinct operators, so the third run travels exactly the path a
customer's job does.
"""

from __future__ import annotations

import asyncio
import json
import os
import re

import pytest
import pytest_asyncio

from app.ai import crypto
from app.ai.gateway import ChatRequest, Gateway
from app.ai.pull import PullStore
from app.ai.pull_frames import PullFrameStream
from app.ai.verification import VerificationSampler
from app.ai.worker import EchoBackend
from tcdn_ai_sdk.protocol import FINAL_FRAME, decode_frames
from tests.test_ai_redundant_execution import (
    _envelope,
    _own,
    _three_nodes,
    _two_nodes,
)

REDIS_URL = os.environ.get("TEST_POSTGRES_URL") and os.environ.get("TEST_REDIS_URL")
BASE_URL = (REDIS_URL or "").rstrip("/").rpartition("/")[0]
LIVE_URL = f"{BASE_URL}/13"
JOB_ID = re.compile(r"^[0-9a-f]{32}$")


def _request(*, temperature: float = 0.0, max_tokens: int = 16) -> ChatRequest:
    return ChatRequest(
        model="llama-3.1-8b-instruct",
        messages=[{"role": "user", "content": "name three colours"}],
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=1.0,
        stop=[],
        stream=False,
        include_usage=False,
    )


class _Divergent(EchoBackend):
    """An operator that answers differently from everyone else."""

    def __init__(self, words: list[str], *, allow: bool = True) -> None:
        super().__init__(allow=allow)
        self.words = words

    async def stream(self, **kwargs):
        self.last_usage = {"input_tokens": 5, "output_tokens": 3}
        self.last_transcript = ()
        for index, word in enumerate(self.words):
            yield word if index == 0 else f" {word}"


def _transport(agents: dict[str, object], sent: list[dict], receipts: list[dict]):
    """Route each outbound job to the agent named in its signed ticket."""

    async def transport(url: str, payload: dict):
        sent.append(payload)
        node_id = payload["ticket"]["payload"]["node_id"]
        frames = await agents[node_id].process(payload)  # type: ignore[attr-defined]
        parsed, _ = decode_frames(frames)
        for frame in parsed:
            if frame.kind == FINAL_FRAME:
                receipts.append(json.loads(frame.body.decode("utf-8")))
        yield frames

    return transport


async def _four_nodes(ai_env, ai_worker_factory) -> dict[str, object]:
    """Four operators: enough for a three-owner majority after a 2-1 split."""
    agents = await _three_nodes(ai_env, ai_worker_factory)
    fourth = await ai_worker_factory()
    ai_env.store.nodes[fourth.identity.node_id].endpoint = "http://worker-d"
    _own(ai_env, fourth.identity.node_id, "owner-d")
    agents[fourth.identity.node_id] = fourth
    return agents


def _sample_everything(ai_env) -> None:
    ai_env.coordinator.verification = VerificationSampler(
        100, secret=b"verification-escalation-key"
    )


def _rank(ai_env, high: str, others: list[str]) -> None:
    """Make the primary deterministic: reputation dominates the score."""

    ai_env.store.nodes[high].reputation = 90
    for node_id in others:
        ai_env.store.nodes[node_id].reputation = 60


async def _run(ai_env, agents, *, request: ChatRequest | None = None):
    sent: list[dict] = []
    receipts: list[dict] = []
    gateway = Gateway(ai_env.coordinator, transport=_transport(agents, sent, receipts))
    stream = await gateway.open(ai_env.auth, request or _request())
    await gateway.complete(ai_env.auth, stream)
    # The worker posts its own receipt on its own request; that is what lets
    # the gateway task settle the pair and escalate on a mismatch.
    if receipts:
        await ai_env.coordinator.submit_receipt(_envelope(receipts[0]))
    if stream.verification_task is not None:
        await stream.verification_task
    return stream, sent


async def _reputations(ai_env, node_ids) -> dict[str, int]:
    result = {}
    for node_id in node_ids:
        node = await ai_env.store.get_node(node_id)
        assert node is not None
        result[node_id] = node.reputation
    return result


class TestEscalation:
    @pytest.mark.asyncio
    async def test_a_mismatch_runs_a_third_execution_and_penalises_the_minority(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _four_nodes(ai_env, ai_worker_factory)
        primary, second, third, fourth = list(agents)
        _rank(ai_env, primary, [second, third])
        # Rank the alternates apart so the second node verifies first, the third
        # ties the pair, and the fourth supplies the third agreeing owner.
        # Well apart: selection adds 0..0.01 of jitter to near-equal scores, so
        # a one-point reputation gap made the tie-breaker a coin flip.
        ai_env.store.nodes[third].reputation = 58
        ai_env.store.nodes[fourth].reputation = 40
        # The verifier is the liar, so the others agree with the primary.
        agents[second].backend = _Divergent(["red", "green", "blue"])

        stream, sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.primary_node_id == primary
        assert record.verification_node_id == second
        assert record.tertiary_node_id == third
        assert len(record.extra_runs) == 1
        assert record.extra_runs[0]["node_id"] == fourth
        assert record.outcome == "majority"
        assert record.faulty_node_id == second
        assert len({payload["job_id"] for payload in sent}) == 4
        assert sent[0]["job_id"] == stream.job_id

        assert (await _reputations(ai_env, [primary, second, third, fourth])) == {
            primary: 90,
            second: 40,
            third: 58,
            fourth: 40,
        }
        events = [entry["event"] for entry in ai_env.store.audit_log]
        assert "job.verification_third_scheduled" in events
        assert "job.verification_third_dispatched" in events
        assert "job.verification_extra_scheduled" in events
        assert "node.verification_failed" in events

    @pytest.mark.asyncio
    async def test_a_cheating_primary_is_penalised_by_the_two_verifiers(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _four_nodes(ai_env, ai_worker_factory)
        primary, second, third, fourth = list(agents)
        _rank(ai_env, primary, [second, third])
        agents[primary].backend = _Divergent(["not", "the", "answer"])

        stream, _sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.outcome == "majority"
        assert record.faulty_node_id == primary
        assert (await _reputations(ai_env, [primary, second, third, fourth])) == {
            primary: 70,
            second: 60,
            third: 60,
            fourth: 50,
        }

    @pytest.mark.asyncio
    async def test_three_different_answers_are_inconclusive_and_penalise_nobody(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _four_nodes(ai_env, ai_worker_factory)
        primary, second, third, fourth = list(agents)
        _rank(ai_env, primary, [second, third])
        agents[primary].backend = _Divergent(["one"])
        agents[second].backend = _Divergent(["two"])
        agents[third].backend = _Divergent(["three"])
        agents[fourth].backend = _Divergent(["four"])

        stream, _sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.outcome == "inconclusive"
        # Nothing reached three agreeing owners; the fifth execution had no
        # eligible node left, so the record ends with a named reason.
        assert record.reason == "owner_majority_not_reached"
        assert record.faulty_node_id is None
        assert (await _reputations(ai_env, [primary, second, third, fourth])) == {
            primary: 90,
            second: 60,
            third: 60,
            fourth: 50,
        }

    @pytest.mark.asyncio
    async def test_no_eligible_third_node_is_inconclusive_and_costs_nobody(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _two_nodes(ai_env, ai_worker_factory)
        primary, second = list(agents)
        _rank(ai_env, primary, [second])
        agents[second].backend = _Divergent(["blue", "red", "green"])

        stream, _sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.outcome == "inconclusive"
        assert record.reason == "no_eligible_third_node"
        assert (await _reputations(ai_env, [primary, second])) == {
            primary: 90,
            second: 60,
        }

    @pytest.mark.asyncio
    async def test_the_third_execution_counts_against_the_daily_cap(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        # One dispatch left in the day: the second run spends it, so the
        # tie-breaker is refused and the evidence stays inconclusive.
        ai_env.settings.verification_daily_cap = 1
        agents = await _three_nodes(ai_env, ai_worker_factory)
        primary, second, third = list(agents)
        _rank(ai_env, primary, [second, third])
        ai_env.store.nodes[third].reputation = 55
        # The verifier disagrees, so a tie-breaker is wanted and refused.
        agents[second].backend = _Divergent(["red", "green", "blue"])

        stream, sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.outcome == "inconclusive"
        assert record.reason == "daily_cap_reached"
        assert record.tertiary_job_id is None
        assert len(sent) == 2
        assert (await _reputations(ai_env, [primary, second, third]))[third] == 55


class TestPairing:
    @pytest.mark.asyncio
    async def test_a_verifier_owned_by_the_primary_operator_is_refused(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _two_nodes(ai_env, ai_worker_factory)
        _first, second = list(agents)
        # Same account runs both nodes: one operator cannot verify itself.
        # C11/B2: with no candidate of a different owner the reason is
        # ``no_distinct_owner`` -- the design rule, not a capacity problem.
        _own(ai_env, second, "owner-a")

        stream, sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.status == "lost_sample"
        assert record.reason == "no_distinct_owner"
        assert len(sent) == 1  # only the primary ever ran

    @pytest.mark.asyncio
    async def test_a_node_with_no_owner_is_flagged_not_trusted(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _two_nodes(ai_env, ai_worker_factory)
        primary, second = list(agents)
        _rank(ai_env, primary, [second])
        ai_env.store.nodes[second].owner_id = None

        stream, _sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        # Exclusion fell back to node id only, and the record says so.
        assert record.owner_unknown is True
        assert record.primary_node_id == primary
        assert record.verification_node_id == second

    @pytest.mark.asyncio
    async def test_a_deterministic_request_pairs_with_a_node_distinct_by_both(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _two_nodes(ai_env, ai_worker_factory)

        stream, _sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.owner_unknown is False
        assert record.status == "completed"
        assert record.outcome == "agreed"


class TestSamplingGate:
    @pytest.mark.asyncio
    async def test_a_non_deterministic_request_is_skipped_with_its_reason(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _two_nodes(ai_env, ai_worker_factory)

        stream, sent = await _run(ai_env, agents, request=_request(temperature=1.0))

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.status == "skipped_nondeterministic"
        assert record.reason == "nondeterministic_request"
        assert record.outcome == "not_sampled"
        # The customer's completion ran; nothing was verified.
        assert len(sent) == 1

    @pytest.mark.asyncio
    async def test_a_verification_run_creates_no_customer_ledger_entry(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _four_nodes(ai_env, ai_worker_factory)
        primary, second, third, fourth = list(agents)
        _rank(ai_env, primary, [second, third])
        # Well apart: selection adds 0..0.01 of jitter to near-equal scores, so
        # a one-point reputation gap made the tie-breaker a coin flip.
        ai_env.store.nodes[third].reputation = 58
        ai_env.store.nodes[fourth].reputation = 40
        agents[second].backend = _Divergent(["red", "green", "blue"])

        stream, _sent = await _run(ai_env, agents)

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        # One settlement for the one job the customer placed.
        job_entries = [
            entry
            for entry in ai_env.store.ledger.entries
            if entry.job_id == stream.job_id and entry.kind == "job_compute"
        ]
        assert len(job_entries) == 1
        # A verification run is an execution, not a job: no row, no hold, and
        # no ledger entry of its own.
        assert record.tertiary_job_id is not None
        assert len(record.extra_runs) == 1
        for verification_job_id in (
            record.verification_job_id,
            record.tertiary_job_id,
            record.extra_runs[0]["job_id"],
        ):
            assert await ai_env.store.get_job(verification_job_id) is None
            assert not [
                entry
                for entry in ai_env.store.ledger.entries
                if entry.job_id == verification_job_id
            ]
        paid = [
            entry
            for entry in ai_env.store.ledger.entries
            if entry.kind == "verification_compute"
        ]
        assert len(paid) == 3  # the second, third and fourth runs, platform-funded
        customer_entry_keys = {
            entry.idempotency_key
            for entry in paid
            if entry.credit.startswith("account:")
        }
        assert customer_entry_keys == set()
        assert ai_env.store.ledger.invariant_ok()


class TestEnvelopeIndistinguishability:
    @pytest.mark.asyncio
    async def test_a_verification_envelope_looks_like_a_customer_job(
        self, ai_env, ai_worker_factory
    ):
        _sample_everything(ai_env)
        agents = await _two_nodes(ai_env, ai_worker_factory)

        _stream, sent = await _run(ai_env, agents)

        assert len(sent) == 2
        primary, verification = sent
        assert (
            set(primary)
            == set(verification)
            == {
                "job_id",
                "ticket",
                "client_public_key",
                "salt",
                "ciphertext",
            }
        )
        for payload in sent:
            assert JOB_ID.match(payload["job_id"]), payload["job_id"]
            assert set(payload["ticket"]) == set(primary["ticket"])
            assert set(payload["ticket"]["payload"]) == set(
                primary["ticket"]["payload"]
            )
            for field in ("client_public_key", "salt", "ciphertext"):
                assert isinstance(payload[field], str) and payload[field]
                assert crypto.b64d(payload[field])
        # A job id carries no "v" prefix, so the two are indistinguishable.
        assert not verification["job_id"].startswith("v")
        assert primary["job_id"] != verification["job_id"]


@pytest.mark.skipif(
    not REDIS_URL, reason="TEST_REDIS_URL/REDIS_URL not set — real-Redis lane only"
)
class TestPullVerifier:
    @pytest_asyncio.fixture
    async def live(self, ai_env):
        from redis.asyncio import Redis

        redis = Redis.from_url(LIVE_URL, decode_responses=False, socket_timeout=30)
        await redis.flushdb()
        settings = ai_env.settings.model_copy(
            update={
                "pull_transport_enabled": True,
                "pull_park_pool_size": 4,
                "pull_max_parked_per_instance": 10,
                "pull_wait_max_seconds": 10,
                "pull_gateway_idle_timeout_seconds": 5,
            }
        )
        ai_env.settings = settings
        ai_env.coordinator.settings = settings
        store = PullStore(redis, settings)
        ai_env.coordinator.pull = store
        ai_env.coordinator.pull_frames = PullFrameStream(redis, settings)
        try:
            yield redis, store
        finally:
            await redis.flushdb()
            await redis.aclose()

    @staticmethod
    async def _park_and_serve(ai_env, store, agent, node_id):
        """A listener-less worker: park, take the sealed job, upload its frames."""

        parked = asyncio.create_task(store.open_park(node_id, 6))
        for _ in range(300):
            if await store.is_parked(node_id):
                break
            await asyncio.sleep(0.01)
        else:  # pragma: no cover - the park is written before this returns
            raise AssertionError("the worker never parked")

        async def serve():
            received = await parked
            assert received is not None
            frames = await agent.process(received["sealed"])
            await ai_env.coordinator.pull_frames.append(received["job_id"], frames)
            # A real worker also posts its own receipt. A verification id has
            # no job row, so only a customer job is reported this way.
            if await ai_env.store.get_job(received["job_id"]) is not None:
                parsed, _ = decode_frames(frames)
                for frame in parsed:
                    if frame.kind == FINAL_FRAME:
                        await ai_env.coordinator.submit_receipt(
                            _envelope(json.loads(frame.body.decode("utf-8")))
                        )

        return parked, asyncio.create_task(serve())

    @pytest.mark.asyncio
    async def test_a_pull_node_verifies_a_push_primary(
        self, ai_env, ai_worker_factory, live
    ):
        _redis, store = live
        _sample_everything(ai_env)
        agents = await _two_nodes(ai_env, ai_worker_factory)
        primary, verifier = list(agents)
        # The push node wins the primary on reputation; the parked pull node is
        # then the only alternate, so it must receive the verification run.
        _rank(ai_env, primary, [verifier])
        node = ai_env.store.nodes[verifier]
        node.transport = "pull"
        node.endpoint = ""

        parked, worker = await self._park_and_serve(
            ai_env, store, agents[verifier], verifier
        )
        try:
            stream, sent = await _run(ai_env, agents)
            await worker
        finally:
            parked.cancel()
            worker.cancel()

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.primary_node_id == primary
        assert record.verification_node_id == verifier
        assert record.status == "completed"
        assert record.outcome == "agreed"
        # The verification run never touched the push transport: its envelope
        # went through the park, and its job id has the customer shape.
        assert len(sent) == 1
        assert JOB_ID.match(record.verification_job_id)
        frames_store = ai_env.coordinator.pull_frames
        assert await frames_store.exists(record.verification_job_id) is False

    @pytest.mark.asyncio
    async def test_a_push_node_verifies_a_pull_primary(
        self, ai_env, ai_worker_factory, live
    ):
        _redis, store = live
        _sample_everything(ai_env)
        agents = await _two_nodes(ai_env, ai_worker_factory)
        pull_node, push_verifier = list(agents)
        _rank(ai_env, pull_node, [push_verifier])
        node = ai_env.store.nodes[pull_node]
        node.transport = "pull"
        node.endpoint = ""

        parked, worker = await self._park_and_serve(
            ai_env, store, agents[pull_node], pull_node
        )
        try:
            stream, _sent = await _run(ai_env, agents)
            await worker
        finally:
            parked.cancel()
            worker.cancel()

        record = await ai_env.store.get_verification(stream.job_id)
        assert record is not None
        assert record.primary_node_id == pull_node
        assert record.verification_node_id == push_verifier
        assert record.outcome == "agreed"
