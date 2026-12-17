"""T5: shadow counting records a measurement and changes no money.

Three properties are pinned here, in this order of importance:

* **zero billing effect** — the same job settles to the same numbers, with the
  same hold and the same ledger entries, whether or not shadow rows exist,
  overclaim path included;
* **never fatal** — a broken counter, a missing profile or a missing artifact is
  recorded as ``shadow_error`` and the request proceeds on the existing path;
  a saturated or hung tokenizer is recorded as ``shadow_skipped`` and the
  request also proceeds (K3b — the shadow count is optional, the completion is
  not);
* **one deliberate refusal** — an over-context prompt is refused before a hold
  is placed, which is the DoS bound the brief specifies, not a billing change.
"""

from __future__ import annotations

import asyncio
import hashlib

import pytest
import pytest_asyncio

from app.ai import routes as ai_routes
from app.ai.clock import now_unix
from app.ai.errors import ValidationError
from app.ai.gateway import ChatRequest, Gateway, estimate_tokens
from app.ai.models import GatewayMeasurement, PlacementRequest, SignedEnvelope
from app.ai.receipts import sign_receipt
from app.ai.tokenizer_count import TokenCounter, TokenizerArtifactStore
from app.ai.tokenizer_profiles import TokenProfile


def build_artifact(
    tmp_path, *, max_context: int = 4096, model_id: str = "llama-3.1-8b-instruct"
):
    """A tiny synthetic vocabulary; the real 7 MB tokenizer is never committed."""
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    vocab = {"<unk>": 0, "hi": 1, "there": 2, "hello": 3, "world": 4}
    tokenizer = Tokenizer(WordLevel(vocab=vocab, unk_token="<unk>"))
    tokenizer.pre_tokenizer = Whitespace()
    blob = tokenizer.to_str()
    sha = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    (tmp_path / f"{sha}.json").write_text(blob, encoding="utf-8")
    profile = TokenProfile(
        model_id=model_id,
        manifest_hash="a" * 64,
        tokenizer_id="synthetic-wordlevel",
        tokenizer_sha256=sha,
        chat_template_id="qwen2.5-chatml",
        chat_template_sha256="d" * 64,
        max_context=max_context,
    )
    return profile


@pytest_asyncio.fixture
async def shadow_env(ai_env, tmp_path, ai_worker_factory):
    """The AI fixture with a verified profile and a local artifact directory."""
    profile = build_artifact(tmp_path, model_id=ai_env.model.model_id)
    ai_env.coordinator.tokenizer_profiles.register(profile)
    ai_env.coordinator.tokenizers = TokenCounter(
        TokenizerArtifactStore(tmp_path), deadline_seconds=5.0
    )
    ai_env.profile = profile
    # A worker has to exist before a job can be placed; the transport is never
    # driven in these tests, only placement and recording.
    ai_env.agent = await ai_worker_factory()
    return ai_env


def chat_request(model: str, *, content: str = "hi there") -> ChatRequest:
    return ChatRequest(
        model=model,
        messages=[{"role": "user", "content": content}],
        max_tokens=64,
        temperature=0.0,
        top_p=1.0,
        stop=[],
        stream=False,
        include_usage=False,
    )


async def open_stream(env, **kwargs):
    gateway = Gateway(env.coordinator)
    stream = await gateway.open(env.auth, chat_request(env.model.model_id, **kwargs))
    # Nothing will consume the frames: the placement under test already happened.
    await stream.events.aclose()
    return stream


async def place_job(env):
    placement = await env.coordinator.place(
        env.auth,
        PlacementRequest(
            model=env.model.model_id, max_tokens=4_000, prompt_tokens_estimate=40
        ),
    )
    job = await env.store.get_job(placement.job_id)
    assert job is not None
    return job


async def settle(env, job, agent, *, input_tokens: int, output_tokens: int):
    await env.coordinator.submit_gateway_measurement(
        job.job_id,
        GatewayMeasurement(
            job_id=job.job_id,
            prompt_tokens=input_tokens,
            completion_tokens=100,
            token_frames=100,
            output_sha256=hashlib.sha256(b"delivered").hexdigest(),
            measured_at=int(now_unix()),
        ),
    )
    payload = {
        "job_id": job.job_id,
        "node_id": job.node_id,
        "account_id": job.account_id,
        "model": job.model,
        "manifest_hash": job.manifest_hash,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "output_sha256": hashlib.sha256(b"delivered").hexdigest(),
        "started_at": job.created_at,
        "finished_at": job.created_at + 1,
    }
    document = sign_receipt(payload, agent.identity.identity_private_key)
    return await env.coordinator.submit_receipt(
        SignedEnvelope(
            payload=document["payload"],
            key_id=document["key_id"],
            alg=document["alg"],
            sig=document["sig"],
        )
    )


def ledger_shape(store, job_id: str) -> list[tuple[str, str, int, str]]:
    """Per-job ledger entries without the ids that always differ."""
    return sorted(
        (entry.debit, entry.credit, entry.amount_micro, entry.kind)
        for entry in store.ledger.entries
        if entry.job_id == job_id
    )


class TestShadowRecords:
    @pytest.mark.asyncio
    async def test_the_prompt_and_output_are_counted_and_stored(self, shadow_env):
        stream = await open_stream(shadow_env)
        shadow = shadow_env.store.shadow[stream.job_id]

        assert shadow["tokenizer_id"] == "synthetic-wordlevel"
        assert shadow["profile_hash"] == shadow_env.profile.profile_hash
        assert shadow["shadow_prompt_tokens"] > 0
        # The delta is against the *estimate the hold was priced from*, which is
        # the number an eventual enforcement decision would replace.
        assert shadow["shadow_delta_prompt"] == (
            shadow["shadow_prompt_tokens"] - estimate_tokens("hi there")
        )

        job = await shadow_env.store.get_job(stream.job_id)
        assert job.prompt_tokens_estimate == estimate_tokens("hi there")

        # Output: the canonical count of the text the gateway delivered.
        gateway = Gateway(shadow_env.coordinator)
        await gateway._record_shadow_output(stream, "hello world", 7)
        shadow = shadow_env.store.shadow[stream.job_id]
        assert shadow["shadow_output_tokens"] == 2
        assert shadow["shadow_delta_output"] == -5

    @pytest.mark.asyncio
    async def test_a_broken_counter_is_recorded_and_never_fails_the_request(
        self, shadow_env, monkeypatch, caplog
    ):
        async def explode(*args, **kwargs):
            raise RuntimeError("counter exploded on secret-prompt-text")

        monkeypatch.setattr(shadow_env.coordinator.tokenizers, "count_prompt", explode)
        stream = await open_stream(shadow_env)

        assert stream.job_id
        assert stream.shadow_prompt is None
        errors = [
            entry
            for entry in shadow_env.store.audit_log
            if entry["event"] == "tokenizer.shadow_error"
        ]
        assert errors and errors[-1]["detail"]["code"] == "RuntimeError"
        # No prompt text, and no exception text, in the audit detail.
        assert "secret-prompt-text" not in str(errors)

    @pytest.mark.asyncio
    async def test_an_unknown_profile_is_a_shadow_error_under_refuse(
        self, ai_env, tmp_path, ai_worker_factory
    ):
        # No profile registered: policy refuse must not fail the request in the
        # shadow phase, it must stop the counting and say so.
        await ai_worker_factory()
        ai_env.coordinator.tokenizers = TokenCounter(TokenizerArtifactStore(tmp_path))
        await open_stream(ai_env)
        codes = {
            entry["detail"]["code"]
            for entry in ai_env.store.audit_log
            if entry["event"] == "tokenizer.shadow_error"
        }
        assert "unknown_tokenizer_profile" in codes
        assert ai_env.store.shadow == {}

    @pytest.mark.asyncio
    async def test_experimental_policy_keeps_the_receipt_and_records_nothing(
        self, ai_env, tmp_path, ai_worker_factory
    ):
        await ai_worker_factory()
        ai_env.settings.gateway_unknown_tokenizer = "experimental"
        ai_env.coordinator.tokenizers = TokenCounter(TokenizerArtifactStore(tmp_path))
        stream = await open_stream(ai_env)
        assert stream.shadow_prompt is None
        assert not [
            entry
            for entry in ai_env.store.audit_log
            if entry["event"] == "tokenizer.shadow_error"
        ]

    @pytest.mark.asyncio
    async def test_an_over_context_prompt_is_refused_before_any_hold(
        self, shadow_env, tmp_path
    ):
        profile = build_artifact(
            tmp_path, max_context=2, model_id=shadow_env.model.model_id
        )
        shadow_env.coordinator.tokenizer_profiles.register(profile)
        with pytest.raises(ValidationError) as caught:
            await open_stream(shadow_env)
        assert caught.value.code == "prompt_too_long"
        # Refused before placement: no job, no hold, no ledger entry.
        assert shadow_env.store.jobs == {}
        assert [
            entry for entry in shadow_env.store.ledger.entries if entry.job_id
        ] == []
        assert shadow_env.store.ledger.held(f"account:{shadow_env.account_id}") == 0


class TestZeroBillingEffect:
    @pytest.mark.asyncio
    async def test_a_hung_tokenizer_skips_the_shadow_count(self, shadow_env, tmp_path):
        """K3b: shadow mode never turns a counting refusal into a customer error."""
        import threading

        unblock = threading.Event()

        class Hung:
            def encode(self, text, add_special_tokens=False):
                unblock.wait(5)
                return type("Ids", (), {"ids": [0]})()

        shadow_env.coordinator.tokenizers = TokenCounter(
            TokenizerArtifactStore(tmp_path), concurrency=1, deadline_seconds=0.05
        )
        shadow_env.coordinator.tokenizers.artifacts.load = (  # type: ignore[method-assign]
            lambda profile, tokenizers=None: Hung()
        )

        # The deadline passes, the count is skipped, the request completes.
        stream = await open_stream(shadow_env)
        assert stream.shadow_prompt is None
        assert shadow_env.store.shadow == {}

        # The thread is still hung, so the next request is refused as busy —
        # and that too is a skip, not a 503. The tokenizer still never queues.
        stream = await open_stream(shadow_env)
        assert stream.shadow_prompt is None

        skips = [
            entry["detail"]
            for entry in shadow_env.store.audit_log
            if entry["event"] == "tokenizer.shadow_skipped"
        ]
        assert [(skip["code"], skip["bound"]) for skip in skips] == [
            ("tokenizer_timeout", "bytes_within_context"),
            ("tokenizer_busy", "bytes_within_context"),
        ]

        # Two ordinary placements: a job row, the hold it always has, and the
        # dispatch marker set. Nothing is half-placed because counting failed.
        assert len(shadow_env.store.jobs) == 2
        assert all(
            job.dispatched_at is not None for job in shadow_env.store.jobs.values()
        )
        assert await shadow_env.store.held_micro(shadow_env.account_id) > 0

        unblock.set()
        for _ in range(100):
            if shadow_env.coordinator.tokenizers.in_flight == 0:
                break
            await asyncio.sleep(0.01)

    @pytest.mark.asyncio
    async def test_a_busy_counter_with_prompt_bytes_over_context_defers_to_limits(
        self, shadow_env, tmp_path
    ):
        """The UTF-8 bound only proves the safe direction.

        ``hi there`` renders to more bytes than a 2-token context, which proves
        nothing about the token count. With the counter unavailable the request
        proceeds on the max_prompt_chars/body limits that already ran, and the
        skip says which bound was used.
        """
        from app.ai.errors import UnavailableError

        profile = build_artifact(
            tmp_path, max_context=2, model_id=shadow_env.model.model_id
        )
        shadow_env.coordinator.tokenizer_profiles.register(profile)

        async def busy(*args, **kwargs):
            raise UnavailableError("busy", code="tokenizer_busy")

        shadow_env.coordinator.tokenizers.count_prompt = busy  # type: ignore[method-assign]

        stream = await open_stream(shadow_env)
        assert stream.shadow_prompt is None
        assert len(shadow_env.store.jobs) == 1
        skips = [
            entry["detail"]
            for entry in shadow_env.store.audit_log
            if entry["event"] == "tokenizer.shadow_skipped"
        ]
        assert skips == [
            {"code": "tokenizer_busy", "bound": "bytes_over_context_char_limit"}
        ]

    @pytest.mark.asyncio
    async def test_shadow_rows_do_not_change_settlement_hold_or_ledger(
        self, shadow_env
    ):
        agent = shadow_env.agent

        control = await place_job(shadow_env)
        control_settled = await settle(
            shadow_env, control, agent, input_tokens=40, output_tokens=3_000
        )

        measured = await place_job(shadow_env)
        await shadow_env.store.record_shadow_prompt(
            measured.job_id,
            tokenizer_id="synthetic-wordlevel",
            profile_hash="f" * 64,
            prompt_tokens=9_999,
            delta_prompt=9_959,
        )
        await shadow_env.store.record_shadow_output(
            measured.job_id, output_tokens=12_345, delta_output=12_245
        )
        measured_settled = await settle(
            shadow_env, measured, agent, input_tokens=40, output_tokens=3_000
        )

        # Same overclaim decision, same billed numbers, same split.
        assert measured_settled.status == control_settled.status
        assert (
            measured_settled.billable_output_tokens
            == control_settled.billable_output_tokens
        )
        assert measured_settled.total_micro == control_settled.total_micro
        assert (
            measured_settled.compute_micro,
            measured_settled.seeder_micro,
            measured_settled.platform_micro,
        ) == (
            control_settled.compute_micro,
            control_settled.seeder_micro,
            control_settled.platform_micro,
        )
        assert measured_settled.reason == control_settled.reason

        control_row = await shadow_env.store.get_job(control.job_id)
        measured_row = await shadow_env.store.get_job(measured.job_id)
        assert (measured_row.input_tokens, measured_row.output_tokens) == (
            control_row.input_tokens,
            control_row.output_tokens,
        )
        assert measured_row.total_micro == control_row.total_micro
        assert measured_row.hold_micro == control_row.hold_micro
        assert measured_row.dispute_reason == control_row.dispute_reason

        # Ledger: identical per-job entries, so nothing was posted twice or at a
        # different amount because a shadow row existed.
        assert ledger_shape(shadow_env.store, measured.job_id) == ledger_shape(
            shadow_env.store, control.job_id
        )

        # And the shadow row is still only a measurement.
        shadow = shadow_env.store.shadow[measured.job_id]
        assert shadow["shadow_output_tokens"] == 12_345


class TestAdminSurface:
    def test_the_report_is_admin_only_and_carries_the_bar(
        self,
        client,
        ai_env,
        mock_conn,
        admin_headers,
        monkeypatch,
        ai_surface_mounted,
    ):
        ai_routes.set_coordinator_for_tests(ai_env.coordinator)
        try:
            mock_conn.fetchrow.return_value = {"is_admin": True}
            unauthorized = client.get("/api/ai/v1/admin/tokenizer-shadow")
            assert unauthorized.status_code in {401, 403}

            response = client.get(
                "/api/ai/v1/admin/tokenizer-shadow", headers=admin_headers
            )
        finally:
            ai_routes.set_coordinator_for_tests(None)
            ai_routes.reset_for_tests()

        assert response.status_code == 200, response.text
        report = response.json()
        assert report["go_bar"]["output_tolerance_tokens"] == 1
        assert report["go_bar"]["min_requests"] == 2000
        assert report["jobs"] == 0
        assert "distribution" in report["output"]


def test_the_report_aggregates_deltas_and_errors():
    from app.ai.store import _shadow_report

    rows = [
        {
            "job_id": "a",
            "tokenizer_id": "t",
            "profile_hash": "p",
            "shadow_prompt_tokens": 10,
            "shadow_output_tokens": 100,
            "shadow_delta_prompt": 0,
            "shadow_delta_output": 1,
        },
        {
            "job_id": "b",
            "tokenizer_id": "t",
            "profile_hash": "p",
            "shadow_prompt_tokens": 10,
            "shadow_output_tokens": 50,
            "shadow_delta_prompt": 2,
            "shadow_delta_output": -5,
        },
    ]
    report = _shadow_report(rows, [{"detail": {"code": "tokenizer_timeout"}}])

    assert report["jobs"] == 2
    assert report["prompt"]["nonzero"] == 1
    assert report["output"]["within_abs_1"] == 1
    # -5 tokens on 50 is 10 %, past the 1 % bar.
    assert report["output"]["beyond_one_percent"] == 1
    assert report["output"]["distribution"] == {"-5": 1, "1": 1}
    assert report["shadow_error_codes"] == {"tokenizer_timeout": 1}
    assert report["by_profile"][0]["prompt_exact"] == 1


def test_the_report_breaks_shadow_errors_down_by_reason():
    """K6: a count an operator can act on, not just a total."""
    from app.ai.store import _shadow_report

    errors = [
        {"detail": {"code": "tokenizer_timeout"}},
        {"detail": {"code": "tokenizer_timeout"}},
        {"detail": {"code": "tokenizer_unavailable"}},
        {"detail": {}},
    ]
    report = _shadow_report([], errors)

    assert report["shadow_errors"] == 4
    assert report["shadow_error_by_reason"] == [
        {"reason": "tokenizer_timeout", "count": 2, "share": 0.5},
        {"reason": "tokenizer_unavailable", "count": 1, "share": 0.25},
        {"reason": "unknown", "count": 1, "share": 0.25},
    ]
    assert sum(item["share"] for item in report["shadow_error_by_reason"]) == 1.0

    # No errors is an empty breakdown, not a missing key and not a zero row.
    empty = _shadow_report([], [])
    assert empty["shadow_errors"] == 0
    assert empty["shadow_error_by_reason"] == []


@pytest.mark.asyncio
async def test_an_output_count_capacity_refusal_is_also_a_skip(shadow_env):
    """The completion is already delivered; losing its shadow count is not fatal."""
    from types import SimpleNamespace

    from app.ai.errors import UnavailableError
    from app.ai.gateway import ShadowPrompt

    async def busy(*args, **kwargs):
        raise UnavailableError("busy", code="tokenizer_busy")

    shadow_env.coordinator.tokenizers.count_text = busy  # type: ignore[method-assign]
    stream = SimpleNamespace(
        shadow_prompt=ShadowPrompt(profile=shadow_env.profile, tokens=1, delta=0),
        job_id="job_output_skip",
        model=shadow_env.model.model_id,
    )
    await Gateway(shadow_env.coordinator)._record_shadow_output(stream, "hi", 1)

    skips = [
        entry["detail"]
        for entry in shadow_env.store.audit_log
        if entry["event"] == "tokenizer.shadow_skipped"
    ]
    assert skips == [{"code": "tokenizer_busy", "bound": "output"}]


def test_the_report_counts_skipped_counts_by_reason():
    """K3b: skips are their own total, never mixed into shadow errors."""
    from app.ai.store import _shadow_report

    skipped = [
        {"detail": {"code": "tokenizer_timeout"}},
        {"detail": {"code": "tokenizer_busy"}},
        {"detail": {"code": "tokenizer_busy"}},
    ]
    report = _shadow_report([], [], skipped)

    assert report["shadow_errors"] == 0
    assert report["shadow_error_by_reason"] == []
    assert report["shadow_skipped"] == 3
    assert report["shadow_skipped_by_reason"] == [
        {"reason": "tokenizer_busy", "count": 2, "share": 0.6667},
        {"reason": "tokenizer_timeout", "count": 1, "share": 0.3333},
    ]
