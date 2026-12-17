"""C5/L3: the push path may not relay unbounded decoded output.

The protocol caps one sealed frame at 8 MiB. Nothing capped the sum, so a
worker that keeps streaming token frames and never sends its receipt made the
gateway buffer an unbounded completion for a request that asked for a handful
of tokens. These tests drive the real gateway against a real in-process worker,
over the same encrypted frames a push worker produces, so the cap is measured
where it has to hold: inside the relay.
"""

from __future__ import annotations

import json

import pytest

from app.ai.errors import UnavailableError
from app.ai.gateway import ChatRequest, Gateway
from app.ai.worker import EchoBackend
from tcdn_ai_sdk.protocol import FINAL_FRAME, decode_frames


def _request(*, max_tokens: int = 16, stream: bool = False) -> ChatRequest:
    return ChatRequest(
        model="llama-3.1-8b-instruct",
        messages=[{"role": "user", "content": "say something long"}],
        max_tokens=max_tokens,
        temperature=0.0,
        top_p=1.0,
        stop=[],
        stream=stream,
        include_usage=False,
    )


class _Runaway(EchoBackend):
    """A worker that keeps producing output and never finishes honestly."""

    def __init__(self, *, chunk: str = "x" * 400, chunks: int = 12) -> None:
        super().__init__(allow=True)
        self.chunk = chunk
        self.chunks = chunks

    async def stream(self, **kwargs):
        self.last_usage = {"input_tokens": 5, "output_tokens": self.chunks}
        self.last_transcript = ()
        for _ in range(self.chunks):
            yield self.chunk


def _transport(agent, receipts: list[dict]):
    async def transport(url: str, payload: dict):
        frames = await agent.process(payload)
        parsed, _ = decode_frames(frames)
        for frame in parsed:
            if frame.kind == FINAL_FRAME:
                receipts.append(json.loads(frame.body.decode("utf-8")))
        yield frames

    return transport


async def _one_node(ai_env, ai_worker_factory, backend: EchoBackend):
    agent = await ai_worker_factory()
    agent.backend = backend
    ai_env.store.nodes[agent.identity.node_id].endpoint = "http://worker-a"
    return agent


class TestTheCap:
    def test_the_effective_cap_is_the_smaller_of_the_two_bounds(self, ai_env):
        gateway = Gateway(ai_env.coordinator)
        settings = ai_env.settings
        # A short request cannot decode to the deployment ceiling...
        assert gateway._output_cap(4) == max(
            1024, 4 * settings.gateway_output_bytes_per_token
        )
        # ...and a long one is still bounded by it.
        settings.gateway_output_cap_bytes = 4096
        assert gateway._output_cap(1_000_000) == 4096

    def test_the_default_matches_the_pull_upload_cap(self, ai_env):
        settings = ai_env.settings
        assert settings.gateway_output_cap_bytes == settings.pull_upload_max_bytes

    @pytest.mark.asyncio
    async def test_a_runaway_worker_fails_with_a_stable_code(
        self, ai_env, ai_worker_factory
    ):
        agent = await _one_node(ai_env, ai_worker_factory, _Runaway())
        receipts: list[dict] = []
        gateway = Gateway(ai_env.coordinator, transport=_transport(agent, receipts))

        stream = await gateway.open(ai_env.auth, _request(max_tokens=8))
        with pytest.raises(UnavailableError) as caught:
            await gateway.complete(ai_env.auth, stream)

        assert caught.value.code == "worker_output_too_large"
        assert caught.value.status_code == 503
        # The worker produced a receipt, but the gateway stopped reading before
        # it: nothing settled and nothing is billed.
        job = await ai_env.store.get_job(stream.job_id)
        assert job is not None
        # Never settled: the hold is left to the existing sweep semantics, not
        # released early and not billed.
        assert job.status in {"placed", "dispatched"}

    @pytest.mark.asyncio
    async def test_the_customer_is_not_charged_for_a_capped_stream(
        self, ai_env, ai_worker_factory
    ):
        agent = await _one_node(ai_env, ai_worker_factory, _Runaway())
        receipts: list[dict] = []
        gateway = Gateway(ai_env.coordinator, transport=_transport(agent, receipts))
        before = ai_env.store.ledger.balance(f"account:{ai_env.account_id}:credits")

        stream = await gateway.open(ai_env.auth, _request(max_tokens=8))
        with pytest.raises(UnavailableError):
            await gateway.complete(ai_env.auth, stream)

        assert (
            ai_env.store.ledger.balance(f"account:{ai_env.account_id}:credits")
            == before
        )
        assert not [
            entry
            for entry in ai_env.store.ledger.entries
            if entry.kind == "job_compute"
        ]
        assert ai_env.store.ledger.invariant_ok()

    @pytest.mark.asyncio
    async def test_the_streaming_consumer_hits_the_same_cap(
        self, ai_env, ai_worker_factory
    ):
        agent = await _one_node(ai_env, ai_worker_factory, _Runaway())
        receipts: list[dict] = []
        gateway = Gateway(ai_env.coordinator, transport=_transport(agent, receipts))

        stream = await gateway.open(ai_env.auth, _request(max_tokens=8, stream=True))
        delivered = 0
        with pytest.raises(UnavailableError) as caught:
            async for kind, value in stream.events:
                if kind == "token":
                    delivered += len(value)
        assert caught.value.code == "worker_output_too_large"
        # It delivered only what fit under the cap before refusing.
        assert delivered <= gateway._output_cap(8)

    @pytest.mark.asyncio
    async def test_a_stream_under_the_cap_is_untouched(self, ai_env, ai_worker_factory):
        agent = await _one_node(
            ai_env, ai_worker_factory, _Runaway(chunk="hi", chunks=3)
        )
        receipts: list[dict] = []
        gateway = Gateway(ai_env.coordinator, transport=_transport(agent, receipts))

        stream = await gateway.open(ai_env.auth, _request(max_tokens=64))
        result = await gateway.complete(ai_env.auth, stream)
        assert result.text == "hi" * 3
