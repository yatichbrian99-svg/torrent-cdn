"""Mid-flight Redis failure must fail closed (architect ruling C3).

A deployment that booted against a shared store and then lost it has three
security paths whose state lived in Redis: the ticket replay cache, the
attestation nonce store, and the per-key rate limiter. None of them may quietly
continue on per-process state — that would make a ticket single-use per
instance, a nonce reusable across instances, and each instance's quota the
whole quota.

Each test also proves the *no-fallback* half: once Redis answers again the same
object accepts the operation, so nothing was written to a local dictionary while
it was down.
"""

from __future__ import annotations

import asyncio

import pytest

from app.ai.config import AISettings
from app.ai.crypto import generate_ed25519
from app.ai.errors import AttestationError, UnavailableError
from app.ai.keyring import KeyRing
from app.ai.models import Confidentiality
from app.ai.ratelimit import RedisRateLimiter
from app.ai.redis_cache import RedisNonceStore, RedisReplayCache
from app.ai.service import Coordinator
from app.ai.store import MemoryStore


class FlakyRedis:
    """A minimal async Redis that can be told to fail, then answer again.

    It has no ``connection_pool``, so the coordinator's Redis stores use their
    async path (the same path a real client takes when the event loop differs).
    """

    def __init__(self, *, failures: int = 10_000) -> None:
        self.failures = failures
        self.state: dict[str, object] = {}

    def _check(self) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("redis is down")

    async def set(self, key: str, value: str, *args, **kwargs):
        self._check()
        # Honour SET NX like Redis: the replay claim depends on it, and a fake
        # that always overwrites would let a replayed ticket through.
        if kwargs.get("nx") and key in self.state:
            return None
        # Real Redis returns bytes unless decode_responses is set; the nonce
        # store decodes explicitly, so the fake must behave the same way.
        self.state[key] = value.encode() if isinstance(value, str) else value
        return "OK"

    async def getdel(self, key: str):
        self._check()
        return self.state.pop(key, None)

    async def incr(self, key: str) -> int:
        self._check()
        return 1

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def ttl(self, key: str) -> int:
        return 60

    async def ping(self) -> bool:
        return True


def _settings() -> AISettings:
    return AISettings(
        environment="development",
        api_key_pepper="unit-test-pepper",
        rate_limit_per_minute=10_000,
    )


def _coordinator(redis: FlakyRedis) -> Coordinator:
    settings = _settings()
    return Coordinator(
        store=MemoryStore(settings),
        keyring=KeyRing.generate("fail-closed-test"),
        settings=settings,
        redis_client=redis,
    )


def _issue_ticket(coordinator: Coordinator):
    worker = generate_ed25519()
    document, _ticket = coordinator.tickets.issue(
        job_id="job-fail-closed",
        account_id="acc-fail-closed",
        node_id="node-fail-closed",
        model="llama-3.1-8b-instruct",
        worker_public_key=worker["public_key"],
        confidentiality=Confidentiality.NONE,
        max_tokens=16,
        max_price_micro=1_000_000,
    )
    return document


class TestTicketReplay:
    def test_a_broken_store_rejects_with_a_stable_code(self):
        redis = FlakyRedis()
        coordinator = _coordinator(redis)
        document = _issue_ticket(coordinator)
        redis.failures = 10_000

        with pytest.raises(UnavailableError) as excinfo:
            coordinator.tickets.verify(document)

        assert excinfo.value.code == "ticket_store_unavailable"
        assert excinfo.value.status_code == 503
        # No fallback: the live replay cache is still the Redis one.
        assert isinstance(coordinator.tickets.replay, RedisReplayCache)

    def test_recovery_is_used_without_a_restart(self):
        redis = FlakyRedis(failures=1)
        coordinator = _coordinator(redis)
        document = _issue_ticket(coordinator)

        with pytest.raises(UnavailableError):
            coordinator.tickets.verify(document)
        # Same objects, Redis answering again: the claim now succeeds, proving
        # the failure was never written to a per-process seen-set.
        assert coordinator.tickets.verify(document).job_id == "job-fail-closed"

    def test_a_claim_that_applied_then_failed_is_still_rejected_on_retry(self):
        """The ambiguous outcome (R2b): Redis stored the claim, then the reply
        was lost. The first attempt correctly reports an outage; the retry must
        find the claim already taken and be rejected as a replay — never treated
        as a first use, which is how one ticket executes a job twice."""
        from app.ai.errors import ReplayError

        redis = FlakyRedis(failures=0)
        coordinator = _coordinator(redis)
        document = _issue_ticket(coordinator)

        original = redis.set

        async def apply_then_lose_reply(*args, **kwargs):
            await original(*args, **kwargs)
            raise RuntimeError("connection lost after the write was applied")

        redis.set = apply_then_lose_reply  # type: ignore[method-assign]
        with pytest.raises(UnavailableError) as excinfo:
            coordinator.tickets.verify(document)
        assert excinfo.value.code == "ticket_store_unavailable"

        redis.set = original  # type: ignore[method-assign]
        with pytest.raises(ReplayError):
            coordinator.tickets.verify(document)


class TestAttestationNonce:
    def test_a_broken_store_rejects_with_a_stable_code(self):
        redis = FlakyRedis(failures=0)
        coordinator = _coordinator(redis)
        nonce = coordinator.attestation.issue_nonce("node-fail-closed")
        redis.failures = 10_000

        with pytest.raises(AttestationError) as excinfo:
            coordinator.attestation.nonces.consume(nonce, "node-fail-closed")

        assert excinfo.value.code == "nonce_store_unavailable"
        assert isinstance(coordinator.attestation.nonces, RedisNonceStore)

    def test_recovery_is_used_without_a_restart(self):
        redis = FlakyRedis(failures=0)
        coordinator = _coordinator(redis)
        nonce = coordinator.attestation.issue_nonce("node-fail-closed")

        redis.failures = 1
        with pytest.raises(AttestationError):
            coordinator.attestation.nonces.consume(nonce, "node-fail-closed")
        # The nonce was never spent locally, so it is still usable once Redis
        # answers — the failure burnt nothing in process memory.
        coordinator.attestation.nonces.consume(nonce, "node-fail-closed")


class TestPlacementCleanup:
    """R2c: a failure between placement and dispatch must not hold money."""

    @pytest.mark.asyncio
    async def test_a_ticket_store_outage_at_placement_leaves_no_hold_or_job(
        self, ai_env, ai_worker_factory, monkeypatch
    ):
        await ai_worker_factory()
        from app.ai.gateway import ChatRequest, Gateway

        request = ChatRequest(
            model=ai_env.model.model_id,
            messages=[{"role": "user", "content": "hello"}],
            max_tokens=16,
            temperature=0.0,
            top_p=1.0,
            stop=[],
            stream=False,
            include_usage=False,
        )

        # ``verify`` is synchronous; an instance-level replacement is not bound,
        # so this must raise directly rather than return a coroutine.
        def store_is_down(*args, **kwargs):
            raise UnavailableError(
                "ticket replay store is unavailable",
                code="ticket_store_unavailable",
            )

        monkeypatch.setattr(ai_env.coordinator.tickets, "verify", store_is_down)

        with pytest.raises(UnavailableError):
            await Gateway(ai_env.coordinator).open(ai_env.auth, request)

        assert await ai_env.store.held_micro(ai_env.account_id) == 0
        jobs = await ai_env.store.list_jobs(ai_env.account_id)
        assert len(jobs) == 1
        assert jobs[0].status == "failed"

        # Idempotent: the cleanup cannot fail a settled job or double-release.
        assert (
            await ai_env.coordinator.abandon_placement(jobs[0].job_id, "again")
            is False
        )
        assert await ai_env.store.held_micro(ai_env.account_id) == 0


class TestRateLimitFailsClosed:
    def test_the_limiter_rejects_rather_than_allowing(self):
        redis = FlakyRedis(failures=10_000)
        limiter = RedisRateLimiter(redis, max_per_window=1, window_seconds=60)

        with pytest.raises(UnavailableError) as excinfo:
            asyncio.run(limiter.allow("placement:acc:model"))

        assert excinfo.value.code == "rate_limit_unavailable"
        assert excinfo.value.status_code == 503

    def test_nonce_issuance_refuses_through_the_coordinator(self):
        redis = FlakyRedis(failures=0)
        coordinator = _coordinator(redis)
        coordinator._rate_limiter = RedisRateLimiter(
            redis, max_per_window=100, window_seconds=60
        )
        redis.failures = 10_000

        with pytest.raises(UnavailableError) as excinfo:
            asyncio.run(coordinator.issue_attestation_nonce("node-fail-closed"))
        assert excinfo.value.code == "rate_limit_unavailable"

    def test_recovery_is_used_without_a_restart(self):
        redis = FlakyRedis()
        limiter = RedisRateLimiter(redis, max_per_window=100, window_seconds=60)

        redis.failures = 1
        with pytest.raises(UnavailableError):
            asyncio.run(limiter.allow("key"))
        assert asyncio.run(limiter.allow("key")).allowed is True
