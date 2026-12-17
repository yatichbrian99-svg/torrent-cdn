# ruff: noqa: F811 -- fixtures imported for reuse (pytest cannot see them).
"""C10/X1: hostile bytes at the boundary, and replays that must not move money.

Two properties, both about what a caller can make the coordinator do:

1. A hostile string in a field the coordinator accepts (``model``, the client
   address in ``X-Forwarded-For``, a prompt) must not reach a response header, a
   log line or a Redis key as anything but inert data. The edge of that is the
   rate limiter: its key is a Redis key, so text interpolated into it is a
   key-injection sink, and ``X-Forwarded-For`` is attacker-supplied.
2. Replaying a settlement must not pay twice: a second receipt, a second ack and
   a late pull failure on a really completed job all leave balances, the hold
   and the ledger exactly as they were.
"""

from __future__ import annotations

import os

import pytest
from redis.asyncio import Redis

from app.ai.errors import AIError
from app.ai.models import PlacementRequest
from app.ai.ratelimit import RedisRateLimiter
from app.ai.service import Coordinator
from tests.test_ai_service import run_encrypted_job, submit_receipt
from tests.test_ai_signed_inputs import ai_http  # noqa: F401

MARKER = "X-Injected"

#: Every hostile shape C10/X1 names, plus the two that only look odd.
HOSTILE_MODELS = {
    "crlf": f"llama-3.1-8b-instruct\r\n{MARKER}: 1",
    "nul": "llama-3.1\x00-8b-instruct",
    "bidi": "llama-3.1\u202e-8b-instruct",
    "ansi": "llama-3.1\x1b[31m-8b-instruct",
    "space": "llama 3.1 8b instruct",
    "traversal": "../../etc/passwd",
    "huge": "a" * 4096,
}

UNSAFE = ("\r", "\n", "\x00", "\u202e", "\x1b")


def _assert_clean_headers(response) -> None:
    for name, value in response.headers.items():
        lowered = name.lower()
        assert lowered != MARKER.lower(), (lowered, value)
        for bad in UNSAFE:
            assert bad not in name, (name, bad)
            assert bad not in value, (name, value, bad)


def _assert_no_echo(response) -> None:
    text = response.text
    assert MARKER not in text
    for bad in ("\u202e", "\x00"):
        assert bad not in text
    assert '"input"' not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(HOSTILE_MODELS))
async def test_a_hostile_model_is_refused_and_never_echoed(
    ai_env, ai_http, shape, caplog
):
    model = HOSTILE_MODELS[shape]
    async with ai_http() as client:
        response = await client.post(
            "/api/ai/v1/placements",
            json={"model": model, "max_tokens": 8},
            headers={"Authorization": f"Bearer {ai_env.api_key}"},
        )
    # A refusal, never a 500 and never a placement.
    assert 400 <= response.status_code < 500, (shape, response.status_code)
    _assert_clean_headers(response)
    _assert_no_echo(response)

    # Log lines are single lines of inert text: a CRLF in a field must not be
    # able to start a second line, and a NUL must not truncate one.
    for record in caplog.records:
        message = record.getMessage()
        assert len(message.splitlines()) == 1, (shape, message)
        for bad in UNSAFE:
            assert bad not in message, (shape, message, bad)

    # And the value never became a placement key.
    placed = await ai_env.store.list_jobs(ai_env.account_id)
    assert placed == []


@pytest.mark.asyncio
async def test_a_model_the_pattern_forbids_never_reaches_the_coordinator(ai_env):
    """The check is the model pattern, before placement and before any limiter."""
    for model in HOSTILE_MODELS.values():
        with pytest.raises(ValueError):
            PlacementRequest(model=model, max_tokens=8)


@pytest.mark.asyncio
async def test_a_hostile_forwarded_for_never_becomes_a_limiter_key(
    ai_env, ai_http, ai_worker_factory, monkeypatch
):
    """``X-Forwarded-For`` is attacker text; the rate-limit key is a Redis key."""
    from app import security
    from app.ai import routes

    recorded: list[str] = []

    class _Recorder:
        async def allow(self, key: str, *, cost: int = 1):
            recorded.append(key)

            class _Result:
                allowed = True
                retry_after_seconds = None

            return _Result()

    settings = type(
        "S",
        (),
        {
            "trusted_proxy_hops": 2,
            "edge_proxy_auth": None,
            "edge_proxy_auth_hops": 0,
        },
    )()
    monkeypatch.setattr(security, "get_settings", lambda: settings)

    # Below capacity with a free worker: the request must be able to place, so
    # a refusal here cannot be blamed on having no worker.
    await ai_worker_factory()
    hostile = f"1.1.1.1\r\n{MARKER}: 1, 2.2.2.2, 3.3.3.3"
    async with ai_http() as client:
        # The client fixture resets the module limiters on entry, so the spy is
        # installed inside the context to see the real call.
        monkeypatch.setattr(routes, "_ip_limiter", _Recorder())
        response = await client.post(
            "/api/ai/v1/placements",
            json={"model": ai_env.model.model_id, "max_tokens": 8},
            headers={
                "Authorization": f"Bearer {ai_env.api_key}",
                "X-Forwarded-For": hostile,
            },
        )
    assert response.status_code == 200, response.text
    _assert_clean_headers(response)
    assert recorded, "the ip limiter was not consulted"
    for key in recorded:
        assert MARKER not in key
        for bad in UNSAFE:
            assert bad not in key, key


@pytest.mark.asyncio
async def test_the_redis_key_the_limiter_writes_is_clean():
    """Same key on the real store: a Redis key, asserted byte-clean."""
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("needs TEST_REDIS_URL")
    base = url.rsplit("/", 1)[0]
    redis = Redis.from_url(f"{base}/9", decode_responses=True)
    try:
        await redis.flushdb()
        limiter = RedisRateLimiter(redis, max_per_window=5, key_prefix="ratelimit")
        for key in ("ip:127.0.0.1", "key:0123456789ab"):
            result = await limiter.allow(key)
            assert result.allowed
        keys = await redis.keys("*")
        assert len(keys) == 2, keys
        for key in keys:
            assert MARKER not in key
            for bad in UNSAFE:
                assert bad not in key, key
            assert all(ch.isprintable() for ch in key)
    finally:
        await redis.aclose()


@pytest.mark.asyncio
async def test_replaying_a_settled_job_moves_no_money(ai_env, ai_worker_factory):
    """Second receipt, second ack, late pull failure: balances and ledger equal."""
    agent = await ai_worker_factory()
    placement, _text, receipt = await run_encrypted_job(ai_env, agent)
    settled = await submit_receipt(ai_env, receipt)
    assert settled.status.value == "settled"
    job_id = placement.job_id

    async def snapshot() -> tuple[int, int, list[tuple[str, str, int]]]:
        job = await ai_env.store.get_job(job_id)
        assert job is not None
        return (
            await ai_env.store.balance_micro(ai_env.account_id),
            await ai_env.store.held_micro(ai_env.account_id),
            [
                (entry.job_id or "", entry.kind, entry.amount_micro)
                for entry in ai_env.store.ledger.entries
                if entry.job_id == job_id
            ],
        )

    before = await snapshot()
    assert before[2], "a settled job must have postings"

    replay = await submit_receipt(ai_env, receipt)
    assert replay.status.value == "settled"

    import hashlib

    from app.ai.models import AckPayload

    ack = AckPayload(
        job_id=job_id,
        tokens_received=receipt["payload"]["output_tokens"],
        output_sha256=hashlib.sha256(b"hello world").hexdigest(),
        acked_at=1_000,
    )
    await ai_env.coordinator.submit_ack(ai_env.auth, job_id, ack)
    await ai_env.coordinator.submit_ack(ai_env.auth, job_id, ack)

    # A pull failure that arrives after settlement must not fail (or bill) it.
    assert await ai_env.coordinator.fail_pull_job(job_id, "pull_start_timeout") is False

    assert await snapshot() == before
    assert ai_env.store.ledger.invariant_ok()
    job = await ai_env.store.get_job(job_id)
    assert job is not None and job.status == "settled"


@pytest.mark.asyncio
async def test_a_receipt_for_a_failed_job_cannot_settle_it(ai_env, ai_worker_factory):
    """The other replay direction: money must not appear after a terminal fail."""
    agent = await ai_worker_factory()
    placement, _text, receipt = await run_encrypted_job(ai_env, agent)
    job = await ai_env.store.get_job(placement.job_id)
    assert job is not None
    before_balance = await ai_env.store.balance_micro(ai_env.account_id)
    await ai_env.store.mark_job(placement.job_id, status="failed")
    with pytest.raises(AIError):
        await submit_receipt(ai_env, receipt)
    assert await ai_env.store.balance_micro(ai_env.account_id) == before_balance
    assert [
        entry
        for entry in ai_env.store.ledger.entries
        if entry.job_id == placement.job_id
    ] == []
    assert ai_env.store.ledger.invariant_ok()


def test_the_coordinator_is_constructible_for_the_key_assertions(ai_env):
    """Guard: the class imported for type reference is the one in use."""
    assert isinstance(ai_env.coordinator, Coordinator)
