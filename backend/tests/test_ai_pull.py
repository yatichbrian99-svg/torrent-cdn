"""C3: park, claim, zombie parks, early failure and the transport filters.

Uses the real ``PullStore`` against a small in-memory Redis double, so the key
grammar, park replacement and claim order are exercised without a server. The
live server lane repeats the cross-instance assertions.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import secrets
import time
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.ai import crypto
from app.ai.clock import now_unix
from app.ai.errors import (
    AuthorizationError,
    ConflictError,
    ReceiptError,
    UnavailableError,
    ValidationError,
)
from app.ai.models import (
    PlacementRequest,
    PullRequestPayload,
    SignedEnvelope,
)
from app.ai.pull import PARK_KEY, PullStore
from app.ai.service import (
    PULL_DOMAIN,
    RECEIPT_DOMAIN,
    AuthContext,
)


class FakeRedis:
    """The subset PullStore uses, with a real blocking BLPOP."""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.lists: dict[str, list[bytes]] = {}
        self.events: dict[str, asyncio.Event] = {}
        self.expiry: dict[str, int | None] = {}

    async def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.values:
            return None
        self.values[key] = value if isinstance(value, bytes) else str(value).encode()
        self.expiry[key] = ex
        return True

    async def incr(self, key):
        current = int(self.values.get(key, b"0") or 0) + 1
        self.values[key] = str(current).encode()
        return current

    async def ttl(self, key):
        if key not in self.values:
            return -2
        return int(self.expiry.get(key) or -1)

    async def get(self, key):
        return self.values.get(key)

    async def exists(self, key):
        return 1 if key in self.values or self.lists.get(key) else 0

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            removed += 1 if self.values.pop(key, None) is not None else 0
            removed += 1 if self.lists.pop(key, None) is not None else 0
        return removed

    async def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)
        event = self.events.setdefault(key, asyncio.Event())
        event.set()
        return len(self.lists[key])

    async def expire(self, key, seconds):
        return 1

    async def lrem(self, key, count, value):
        items = self.lists.get(key) or []
        removed = 0
        while value in items:
            items.remove(value)
            removed += 1
        return removed

    async def blpop(self, key, timeout=0):
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if self.lists.get(key):
                return key, self.lists[key].pop(0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            event = self.events.setdefault(key, asyncio.Event())
            try:
                await asyncio.wait_for(event.wait(), remaining)
            except TimeoutError:
                return None
            event.clear()

    async def blmove(self, queue_key, inflight_key, timeout=0):
        """BLMOVE: move the next item to the inflight list, as Redis does."""
        pair = await self.blpop(queue_key, timeout=timeout)
        if pair is None:
            return None
        item = pair[1]
        self.lists.setdefault(inflight_key, []).append(item)
        return item

    async def eval(self, script, numkeys, *args):
        if "rpush" in script:
            # _PUSH_IF_PARK: enqueue only while this exact park owns the key.
            park_key, queue_key, park_id, payload, ttl = args[:5]
            current = self.values.get(park_key)
            if current is None:
                return 0
            try:
                data = json.loads(current.decode())
            except (TypeError, ValueError):
                return 0
            if data.get("park_id") != park_id:
                return 0
            await self.rpush(queue_key, payload)
            self.expiry[queue_key] = int(ttl)
            return 1
        if "lrange" in script:
            # _DRAIN_ORPHANS: take both lists and delete them atomically.
            items: list[bytes] = []
            for key in args[:numkeys]:
                items.extend(self.lists.get(key) or [])
                self.lists.pop(key, None)
            return items
        # _DELETE_IF_VALUE compares the park id the document names, not the raw
        # bytes (the value is refreshed while its reader waits).
        key, _value, park_id = args
        current = self.values.get(key)
        if current is None:
            return 0
        try:
            names = json.loads(current.decode()).get("park_id")
        except (TypeError, ValueError):
            names = None
        if names is not None and names == park_id:
            self.values.pop(key, None)
            return 1
        return 0

    async def scan_iter(self, match="*"):
        for key in list(self.values) + list(self.lists):
            if fnmatch.fnmatch(key, match):
                yield key.encode()

    async def aclose(self):
        return None


@pytest_asyncio.fixture
async def pull_env(ai_env, ai_worker_factory):
    agent = await ai_worker_factory()
    node = await ai_env.store.get_node(agent.identity.node_id)
    assert node is not None
    node.transport = "pull"
    settings = ai_env.settings.model_copy(
        update={
            "pull_transport_enabled": True,
            "pull_park_pool_size": 4,
            "pull_max_parked_per_instance": 10,
            "pull_start_timeout_seconds": 0.15,
            "pull_wait_max_seconds": 25,
        }
    )
    ai_env.settings = settings
    ai_env.coordinator.settings = settings
    store = PullStore(FakeRedis(), settings)
    ai_env.coordinator.pull = store
    return SimpleNamespace(
        ai=ai_env, agent=agent, node=node, node_id=node.node_id, pull=store
    )


def _envelope(agent, *, sent_at=None, wait_seconds=5, nonce=None) -> SignedEnvelope:
    payload = PullRequestPayload(
        node_id=agent.identity.node_id,
        park_nonce=nonce or secrets.token_hex(16),
        wait_seconds=wait_seconds,
        sent_at=int(now_unix()) if sent_at is None else sent_at,
    ).model_dump(mode="json")
    return SignedEnvelope(
        payload=payload,
        key_id=agent.identity.identity_key_id,
        sig=crypto.sign(PULL_DOMAIN, payload, agent.identity.identity_private_key),
    )


async def _wait(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


async def _place(env):
    return await env.ai.coordinator.place(
        env.ai.auth,
        PlacementRequest(
            model=env.ai.model.model_id, max_tokens=8, prompt_tokens_estimate=5
        ),
        via_gateway=True,
    )


async def _put_park(env, *, park_id="p1"):
    await env.pull._set_park(
        PARK_KEY.format(node_id=env.node_id),
        json.dumps({"park_id": park_id, "instance_id": "test", "parked_at": 1}),
    )


async def _claim(env, job_id, sealed=None):
    return await env.ai.coordinator.claim_pull_job(
        env.node_id, job_id, sealed or {"ciphertext": "sealed"}
    )


@pytest.mark.asyncio
async def test_a_re_park_replaces_the_key_and_the_zombie_never_receives(pull_env):
    env = pull_env
    zombie = asyncio.create_task(env.pull.open_park(env.node_id, 0.3))
    await _wait(lambda: env.pull.is_parked(env.node_id))
    zombie_park = await env.pull.current_park(env.node_id)
    assert zombie_park is not None

    fresh = asyncio.create_task(env.pull.open_park(env.node_id, 2))
    await _wait(lambda: _park_id(env, exclude=zombie_park["park_id"]))

    # The older request is a zombie: it times out on its own queue, and its
    # cleanup cannot delete the replacement key while the new park waits.
    assert await asyncio.wait_for(zombie, 2) is None
    current = await env.pull.current_park(env.node_id)
    assert current is not None and current["park_id"] != zombie_park["park_id"]

    placement = await _place(env)
    assert await _claim(env, placement.job_id) is True
    received = await asyncio.wait_for(fresh, 2)
    assert received is not None and received["job_id"] == placement.job_id


async def _park_id(env, *, exclude):
    park = await env.pull.current_park(env.node_id)
    return park is not None and park["park_id"] != exclude


@pytest.mark.asyncio
async def test_claim_sets_dispatched_and_abandon_refuses(pull_env):
    env = pull_env
    await _put_park(env)
    placement = await _place(env)
    assert await _claim(env, placement.job_id) is True

    job = await env.ai.store.get_job(placement.job_id)
    assert job is not None and job.dispatched_at is not None
    assert await env.ai.coordinator.abandon_placement(placement.job_id, "late") is False


@pytest.mark.asyncio
async def test_a_claim_miss_is_recorded_when_the_park_is_gone(pull_env):
    env = pull_env
    await _put_park(env)
    placement = await _place(env)
    await env.pull.redis.delete(PARK_KEY.format(node_id=env.node_id))
    assert await _claim(env, placement.job_id) is False
    assert env.pull.metrics.snapshot()["claim_misses"] == 1


@pytest.mark.asyncio
async def test_lpush_failure_fails_early_and_releases_the_hold(pull_env, monkeypatch):
    env = pull_env
    await _put_park(env)
    placement = await _place(env)
    before = await env.ai.store.held_micro(env.ai.account_id)
    assert before > 0

    async def broken(*args, **kwargs):
        raise UnavailableError("queue down", code="pull_handoff_failed")

    monkeypatch.setattr(env.pull, "push", broken)
    with pytest.raises(UnavailableError) as caught:
        await _claim(env, placement.job_id, {"ciphertext": "sealed"})
    assert caught.value.code == "pull_handoff_failed"

    job = await env.ai.store.get_job(placement.job_id)
    assert job is not None and job.status == "failed"
    assert await env.ai.store.held_micro(env.ai.account_id) == 0
    assert env.pull.metrics.snapshot()["early_failed_handoffs"] == 1


@pytest.mark.asyncio
async def test_no_start_times_out_early_and_rejects_a_late_receipt(pull_env):
    env = pull_env
    await _put_park(env)
    placement = await _place(env)
    assert await _claim(env, placement.job_id) is True

    await asyncio.sleep(0.3)
    job = await env.ai.store.get_job(placement.job_id)
    assert job is not None and job.status == "failed"
    assert await env.ai.store.held_micro(env.ai.account_id) == 0

    payload = {
        "node_id": env.node_id,
        "job_id": placement.job_id,
        "input_tokens": 1,
        "output_tokens": 1,
        "token_frames": 1,
        "output_sha256": "a" * 64,
        "completed_at": int(now_unix()),
    }
    envelope = SignedEnvelope(
        payload=payload,
        key_id=env.agent.identity.identity_key_id,
        sig=crypto.sign(
            RECEIPT_DOMAIN, payload, env.agent.identity.identity_private_key
        ),
    )
    with pytest.raises(ReceiptError) as caught:
        await env.ai.coordinator.submit_receipt(envelope)
    assert caught.value.code == "job_failed"


@pytest.mark.asyncio
async def test_park_nonce_is_single_use(pull_env):
    env = pull_env
    envelope = _envelope(env.agent)
    await env.ai.coordinator.authorize_pull(env.ai.auth, envelope)
    with pytest.raises(ConflictError) as caught:
        await env.ai.coordinator.authorize_pull(env.ai.auth, envelope)
    assert caught.value.code == "pull_nonce_replayed"


@pytest.mark.asyncio
async def test_a_leaked_key_cannot_park_for_another_account(pull_env):
    env = pull_env
    other = AuthContext(
        account_id=str(uuid.uuid4()), scopes=("worker",), key_prefix="leak"
    )
    with pytest.raises(AuthorizationError):
        await env.ai.coordinator.authorize_pull(other, _envelope(env.agent))


@pytest.mark.asyncio
async def test_wrong_scope_stale_time_and_wait_cap_are_refused(pull_env):
    env = pull_env
    inference_only = AuthContext(
        account_id=env.ai.auth.account_id,
        scopes=("inference",),
        key_prefix="no-worker",
    )
    with pytest.raises(AuthorizationError):
        await env.ai.coordinator.authorize_pull(inference_only, _envelope(env.agent))

    stale = _envelope(env.agent, sent_at=int(now_unix()) - 3600)
    with pytest.raises(ValidationError) as caught:
        await env.ai.coordinator.authorize_pull(env.ai.auth, stale)
    assert caught.value.code == "stale_pull_request"

    too_long = _envelope(env.agent, wait_seconds=26)
    with pytest.raises(ValidationError) as caught:
        await env.ai.coordinator.authorize_pull(env.ai.auth, too_long)
    assert caught.value.code == "invalid_wait"


def test_capacity_is_the_smaller_of_the_cap_and_the_pool(ai_env):
    settings = ai_env.settings.model_copy(
        update={"pull_park_pool_size": 2, "pull_max_parked_per_instance": 10}
    )
    store = PullStore(FakeRedis(), settings)
    assert store.capacity == 2
    assert store.try_acquire_park() and store.try_acquire_park()
    assert store.try_acquire_park() is False
    assert store.metrics.snapshot()["skipped_parks"] == 1


def test_parked_pull_node_is_selectable_including_for_verification():
    from app.ai.models import Confidentiality, NodeType
    from app.ai.scheduler import Requirements, WorkerCandidate, select_worker

    base = {
        "node_id": "node_pull",
        "owner_id": "o",
        "node_type": NodeType.COMPUTE,
        "models": frozenset({"m"}),
        "vram_gb": 24,
        "region": "eu-west",
        "price_micro_per_mtok": 1_000_000,
        "reputation": 80,
        "load": 0.1,
        "latency_ms_p95": 100,
        "healthy": True,
        "confidentiality": Confidentiality.NONE,
        "endpoint": "",
        "transport": "pull",
        "parked": True,
        "dispatch_ms_p95": 100,
    }
    node = WorkerCandidate(**base)
    assert (
        select_worker(
            [node], Requirements(model="m", via_gateway=True), now=1000
        ).worker.node_id
        == "node_pull"
    )
    # V2: a verification run travels the pull transport too, so a parked pull
    # node is a valid verification executor.
    assert (
        select_worker(
            [node],
            Requirements(model="m", via_gateway=True, verification=True),
            now=1000,
        ).worker.node_id
        == "node_pull"
    )


@pytest.mark.asyncio
async def test_admin_reports_pull_runtime_and_unverified(pull_env):
    env = pull_env
    await env.pull._set_park(
        PARK_KEY.format(node_id=env.node_id),
        json.dumps({"park_id": "p", "instance_id": "i", "parked_at": 1}),
    )
    from app.ai.status import admin_worker_health

    report = await admin_worker_health(env.ai.coordinator)
    assert report["pull_unverified"] == 0
    assert report["pull_runtime"]["parked"] == 1
    assert report["pull_runtime"]["capacity"] == 4
    assert report["pull_runtime"]["frames_in_flight"] == 0
    dispatch = report["pull_runtime"]["dispatch"]
    assert dispatch["default_in_use"] is True
    assert dispatch["backpressure_aborts"] == 0
    assert dispatch["idle_timeouts"] == 0


def test_pull_routes_are_mounted_only_when_the_flag_is_on(ai_env):
    from fastapi import FastAPI

    from app.ai import routes as ai_routes

    pull_path = "/api/ai/v1/nodes/{node_id}/pull"
    off = FastAPI()
    assert ai_routes.include_pull_routes(off, ai_env.settings) is False
    assert pull_path not in off.openapi()["paths"]

    on_settings = ai_env.settings.model_copy(update={"pull_transport_enabled": True})
    on = FastAPI()
    assert ai_routes.include_pull_routes(on, on_settings) is True
    paths = on.openapi()["paths"]
    assert pull_path in paths
    # G3: the proof routes are part of the pull surface, not the main API.
    assert "/api/ai/v1/jobs/{job_id}/pull-start" in paths
    assert "/api/ai/v1/jobs/{job_id}/pull-fail" in paths


def test_mount_refuses_pull_without_shared_redis():
    from app.ai.config import AISettings
    from app.ai.mount import decide_ai_mount

    settings = AISettings(
        environment="development",
        pull_transport_enabled=True,
        api_key_pepper="dev",
    )
    decision = decide_ai_mount(
        "development",
        env={"ENABLE_TCDN_AI": "true", "REDIS_URL": ""},
        settings_getter=lambda: settings,
    )
    assert decision.enabled is False
    assert "TCDN_AI_PULL_TRANSPORT" in decision.settings
    assert "REDIS_URL" in decision.settings


@pytest.mark.asyncio
async def test_a_park_restored_with_a_stale_lease_is_not_live(pull_env):
    """C10: a park key restored from a Redis snapshot is not a live reader.

    The Redis-restart consume test failed 1 in 20: the container's shutdown
    snapshot restored a park key whose blocking pop had already died. Placement
    selected it, pushed the job into a queue nobody read, the dead request's
    cleanup drained it as ``pull_park_cancelled``, and the caller saw a 5 s
    ``worker_stream_incomplete``. The key alone cannot prove a reader is
    waiting; the reader refreshes its lease between pop slices, and a lease
    older than the bound means no one is there.
    """
    from app.ai.pull import PARK_LEASE_SECONDS

    env = pull_env
    stale = time.time() - (PARK_LEASE_SECONDS + 5)
    await env.pull._set_park(
        PARK_KEY.format(node_id=env.node_id),
        json.dumps(
            {
                "park_id": "restored",
                "instance_id": "test",
                "parked_at": int(stale),
                "lease": stale,
            }
        ),
    )
    assert await env.pull.current_park(env.node_id) is None
    assert await env.pull.is_parked(env.node_id) is False

    # A reader that is actually waiting refreshes its lease; that park is live
    # even though the two documents look identical to a key-only check.
    await env.pull._set_park(
        PARK_KEY.format(node_id=env.node_id),
        json.dumps(
            {
                "park_id": "live",
                "instance_id": "test",
                "parked_at": int(time.time()),
                "lease": time.time(),
            }
        ),
    )
    park = await env.pull.current_park(env.node_id)
    assert park is not None and park["park_id"] == "live"


@pytest.mark.asyncio
async def test_a_delivered_handoff_is_not_failed_by_its_park_cleanup(pull_env):
    """C10: a transient inflight-clear failure must not fail a delivered job.

    The Redis-restart test failed about 1 in 20 with this sequence in the app
    log: ``draining 1 orphaned handoff(s)`` -> ``pull job ... failed early
    (pull_park_cancelled)`` -> ``pull-start rejected ... job_failed``. The
    worker had received the job, but ``_clear_inflight`` (which silently
    swallows errors) failed on the just-restarted store, the delivered copy
    stayed in the inflight list, and the park's own cleanup drained it as an
    orphan. A park must never fail the one handoff it actually delivered.
    """
    env = pull_env
    failed: list[str] = []
    env.pull.on_lost_handoff = lambda job_id: failed.append(job_id) or None
    task = asyncio.create_task(env.pull.open_park(env.node_id, 1.0))
    await _wait(lambda: env.pull.is_parked(env.node_id))

    # What a Redis restart does to the next command on a pooled connection.
    broken = env.pull.shared.lrem

    async def failing_lrem(key, count, value):
        raise ConnectionError("Connection closed by server")

    env.pull.shared.lrem = failing_lrem
    try:
        placement = await _place(env)
        assert await _claim(env, placement.job_id) is True
        received = await asyncio.wait_for(task, 3)
    finally:
        env.pull.shared.lrem = broken
    assert received is not None and received["job_id"] == placement.job_id
    assert failed == []


@pytest.mark.asyncio
async def test_a_failed_placement_gives_the_park_reservation_back(
    pull_env, monkeypatch
):
    """Z1b: a coordinator-side DB shed after reserve_park must not leak the slot.

    At 50 clients the request budget can run out inside ``place_hold`` (or the
    placement audit) after ``reserve_park`` already took the worker's single
    slot. The reservation stayed for ``JOB_TTL_SECONDS`` with no job to claim
    it; with 20 nodes a handful of sheds removed every worker from the pool
    and the run collapsed into ``no_eligible_worker``.
    """
    env = pull_env
    await _put_park(env)
    original = env.ai.store.place_hold

    async def starved(job_id, account_id, amount):
        raise TimeoutError("db pool wait budget exhausted for this request")

    monkeypatch.setattr(env.ai.store, "place_hold", starved)
    with pytest.raises(TimeoutError):
        await _place(env)
    assert await env.pull.park_reservation(env.node_id) is None

    monkeypatch.setattr(env.ai.store, "place_hold", original)
    placement = await _place(env)
    assert await _claim(env, placement.job_id) is True


@pytest.mark.asyncio
async def test_a_failed_placement_audit_does_not_strand_a_placed_job(
    pull_env, monkeypatch
):
    """Z1b: an audit timeout after create_job must not fail the placement."""
    env = pull_env
    await _put_park(env)
    original = env.ai.store.audit

    async def flaky(event, **kwargs):
        if event == "job.placed":
            raise TimeoutError("db pool wait budget exhausted for this request")
        return await original(event, **kwargs)

    monkeypatch.setattr(env.ai.store, "audit", flaky)
    placement = await _place(env)
    assert await env.pull.park_reservation(env.node_id) is not None
    assert await _claim(env, placement.job_id) is True


@pytest.mark.asyncio
async def test_a_transient_pull_start_failure_is_retried_not_dropped():
    """Z1b: the 5 start-timeout strikes were a worker dropping a handed-off job.

    The worker got the job, its ``pull-start`` ack hit the coordinator restart
    / pool shed, ``raise_for_status`` escaped into ``run``, and the loop parked
    again without ever acking. The server's delivery marker was already set,
    so 30 s later ``_watch_pull_start`` failed and struck the node. A 503 or
    connection error on the ack must be retried inside the start window.
    """
    import httpx

    from app.ai.pull_worker import PullWorker
    from app.ai.worker import WorkerIdentity

    identity = WorkerIdentity.generate("pending")
    identity.node_id = "node_retry_test"
    agent = SimpleNamespace(identity=identity, stream_frames=lambda sealed: iter(()))
    worker = PullWorker(
        agent=agent,
        coordinator_url="http://coordinator.test",
        api_key="k",
        backoff_base=0.01,
        start_ack_timeout_seconds=2.0,
    )
    uploaded: list[str] = []

    async def fake_upload(client, job_id, claim_id, sealed):
        uploaded.append(job_id)

    worker.upload = fake_upload  # type: ignore[method-assign]
    attempts: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) <= 2:
            return httpx.Response(503, json={"error": {"code": "db_pool_exhausted"}})
        return httpx.Response(200, json={"started": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await worker.handle(
            client,
            {"job_id": "j_retry", "claim_id": "c_retry_0123456789", "sealed": {}},
        )
    assert len(attempts) == 3
    assert uploaded == ["j_retry"]


@pytest.mark.asyncio
async def test_a_refused_pull_start_is_not_retried():
    """A revoked claim (4xx) is final; retrying would just burn the window."""
    import httpx

    from app.ai.pull_worker import PullWorker
    from app.ai.worker import WorkerIdentity

    identity = WorkerIdentity.generate("pending")
    identity.node_id = "node_retry_test2"
    agent = SimpleNamespace(identity=identity, stream_frames=lambda sealed: iter(()))
    worker = PullWorker(
        agent=agent,
        coordinator_url="http://coordinator.test",
        api_key="k",
        backoff_base=0.01,
        start_ack_timeout_seconds=2.0,
    )
    attempts: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(409, json={"error": {"code": "claim_revoked"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await worker.handle(
                client,
                {
                    "job_id": "j_refused",
                    "claim_id": "c_refused_0123456789",
                    "sealed": {},
                },
            )
    assert len(attempts) == 1
