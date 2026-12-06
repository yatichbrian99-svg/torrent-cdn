"""Pull transport state: park keys, per-park queues, claim bookkeeping (C3).

Everything here is cross-instance state in Redis. Three rules shape it:

* **No ``SET NX`` on the park key.** A worker that reconnects must be able to
  park immediately, even when its previous request is still blocked somewhere.
  Each park gets a random ``park_id`` and its own queue; the newest park
  replaces the key, so the old request is a zombie listening on a queue that
  will never receive a job again.
* **The park connection is separate from the rest of the coordinator's Redis.**
  A blocking pop holds a connection for the whole long-poll. Tickets, nonces and
  rate limits keep using the shared client, so a full park pool cannot starve
  them.
* **Only opaque ids and already-sealed payloads are written.** No prompt text,
  no completion text, no key derived from text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from .errors import UnavailableError

logger = logging.getLogger(__name__)

PARK_KEY = "ai:pull:park:{node_id}"
QUEUE_KEY = "ai:pull:queue:{node_id}:{park_id}"
#: Where a pop lands the item before the client has seen it. A cancelled
#: blocking pop may already have removed the job from the queue, so the item is
#: moved here atomically instead of being popped: on cancellation this list is
#: the only evidence the job existed, and the recovery path fails every job it
#: finds (G1).
INFLIGHT_KEY = "ai:pull:inflight:{node_id}:{park_id}"
NONCE_KEY = "ai:pull:nonce:{node_id}:{nonce}"
CLAIM_KEY = "ai:pull:claimed:{job_id}"
#: One parked worker serves one job (C7/B3). Placement takes this reservation
#: with a plain ``SET NX``: the value is ``<job_id>|<park_id>``, so a reservation
#: can only ever name the exact park it was taken for.
RESERVE_KEY = "ai:pull:reserve:{node_id}"
#: What the reservation was taken for, keyed by job, so every terminal path can
#: give the slot back knowing only the job id.
PLACE_KEY = "ai:pull:place:{job_id}"
START_KEY = "ai:pull:started:{job_id}"
#: The worker actually popped this handoff from its park queue. Written by the
#: park that delivered the job, so a start-window timeout can tell a worker that
#: accepted the claim and then went silent from a handoff that was never picked
#: up (C8/W2). The value is ``node_id|claim_id``.
DELIVERED_KEY = "ai:pull:delivered:{job_id}"


#: Consecutive start-window failures. Redis (not the process) because a strike
#: on one replica must suppress the node on every replica.
STRIKES_KEY = "ai:pull:strikes:{node_id}"
#: While this key exists the node is not offered pull work (exponential
#: backoff, G4). TTL is the suppression itself, so no reader has to clock it.
BACKOFF_KEY = "ai:pull:backoff:{node_id}"
#: How long a non-blocking pull command may wait for a shared-pool connection
#: before the pool is declared wedged. A shared-pool operation holds its
#: connection for milliseconds, so a wait anywhere near this is already an
#: outage; the bound keeps a broken pool from holding an HTTP request open.
SHARED_POOL_WAIT_SECONDS = 10.0

#: Delete the park key only if it still belongs to this park. Without the
#: compare, a disconnecting zombie park could delete the *new* park's key.
#: A park value is refreshed while its reader waits, so the raw string is not
#: stable across slices: delete by the park id it names, never by byte equality.
_DELETE_IF_VALUE = """
local current = redis.call('get', KEYS[1])
if not current then return 0 end
local ok, data = pcall(cjson.decode, current)
if ok and data['park_id'] == ARGV[2] then
  return redis.call('del', KEYS[1])
end
return 0
"""

#: Enqueue only while this exact park still owns the key, and take the whole
#: queue and inflight list in the same atomic step a cancelled park uses to
#: close. Together they make cancellation lossless: once the key is gone no
#: push can land, and everything already enqueued is returned for early
#: failure rather than deleted (G1).
_PUSH_IF_PARK = """
local current = redis.call('get', KEYS[1])
if not current then return 0 end
local ok, data = pcall(cjson.decode, current)
if not ok or data['park_id'] ~= ARGV[1] then return 0 end
redis.call('rpush', KEYS[2], ARGV[2])
redis.call('expire', KEYS[2], ARGV[3])
return 1
"""

#: A park key alone cannot prove a reader is waiting: after a Redis restart the
#: shutdown snapshot can restore a key whose blocking pop is already dead, and
#: placement would push a customer job into a queue nobody reads. The waiting
#: request refreshes ``lease`` between pop slices; a lease older than this bound
#: means no one is there (C10).
PARK_LEASE_SECONDS = 5.0
#: BLMOVE slice. Long enough not to spin, short enough that a dead connection is
#: detected -- and a live one's lease refreshed -- well inside the lease bound.
PARK_SLICE_SECONDS = 1.0


def park_is_live(data: Any, now: float) -> bool:
    """Is this park document a reader that is still waiting (C10)?

    A document written before this field existed has no lease and is treated
    as live, so an in-flight park across an upgrade still works. A number is
    authoritative: older than the bound means the blocking pop that wrote it
    is gone, whatever the key still says.
    """
    if not isinstance(data, dict):
        return False
    lease = data.get("lease")
    if isinstance(lease, (int, float)):
        try:
            return float(now) - float(lease) <= PARK_LEASE_SECONDS
        except (TypeError, ValueError):  # pragma: no cover - NaN lease
            return False
    return True


#: Collect and delete both the queue and the inflight list in one step, so a
#: concurrently completing BLMOVE cannot move an item between the read and the
#: delete.
_DRAIN_ORPHANS = """
local result = {}
for i, key in ipairs(KEYS) do
  local items = redis.call('lrange', key, 0, -1)
  for j, item in ipairs(items) do result[#result + 1] = item end
  redis.call('del', key)
end
return result
"""


class PullMetrics:
    """Per-instance counters and a measured dispatch histogram.

    ``default_ms`` is deliberately flagged: the scheduler must not treat an
    unmeasured pull node as instant. Until ``min_samples`` dispatches exist,
    every pull node is scored at 250 ms, and the admin report says so.
    """

    def __init__(self, *, default_ms: int = 250, min_samples: int = 20) -> None:
        self.default_ms = default_ms
        self.min_samples = min_samples
        self._lock = threading.Lock()
        self._samples: deque[float] = deque(maxlen=2000)
        self._by_node: dict[str, deque[float]] = {}
        self.skipped_parks = 0
        self.early_failed_handoffs = 0
        self.claim_misses = 0
        self.cancelled_parks = 0
        self.recovered_handoffs = 0
        self.strikes_recorded = 0
        self.backpressure_aborts = 0
        self.idle_timeouts = 0
        #: Placements that found no parked worker and waited, by design, for the
        #: bounded dispatch window instead of failing at once (C6b/A5).
        self.dispatch_waits = 0

    def record_dispatch(self, node_id: str, milliseconds: float) -> None:
        value = max(0.0, float(milliseconds))
        with self._lock:
            self._samples.append(value)
            self._by_node.setdefault(node_id, deque(maxlen=500)).append(value)

    def record_skip(self) -> None:
        with self._lock:
            self.skipped_parks += 1

    def record_early_fail(self) -> None:
        with self._lock:
            self.early_failed_handoffs += 1

    def record_claim_miss(self) -> None:
        with self._lock:
            self.claim_misses += 1

    def record_cancelled_park(self) -> None:
        with self._lock:
            self.cancelled_parks += 1

    def record_recovered_handoff(self) -> None:
        with self._lock:
            self.recovered_handoffs += 1

    def record_strike(self) -> None:
        with self._lock:
            self.strikes_recorded += 1

    def record_backpressure(self) -> None:
        with self._lock:
            self.backpressure_aborts += 1

    def record_idle_timeout(self) -> None:
        with self._lock:
            self.idle_timeouts += 1

    def record_dispatch_wait(self) -> None:
        with self._lock:
            self.dispatch_waits += 1

    def dispatch_p95(self, node_id: str) -> tuple[int, bool]:
        """(p95 milliseconds, measured?). Unmeasured means the default is used."""
        with self._lock:
            values = sorted(self._by_node.get(node_id, ()))
            if len(values) < self.min_samples:
                return self.default_ms, False
            index = min(len(values) - 1, round(0.95 * (len(values) - 1)))
            return round(values[index]), True

    @staticmethod
    def _percentile(values: list[float], fraction: float) -> int | None:
        if not values:
            return None
        index = min(len(values) - 1, round(fraction * (len(values) - 1)))
        return round(values[index])

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            values = sorted(self._samples)
            return {
                "samples": len(values),
                "p50_ms": self._percentile(values, 0.50),
                "p95_ms": self._percentile(values, 0.95),
                "default_ms": self.default_ms,
                "default_in_use": len(values) < self.min_samples,
                "skipped_parks": self.skipped_parks,
                "early_failed_handoffs": self.early_failed_handoffs,
                "claim_misses": self.claim_misses,
                "cancelled_parks": self.cancelled_parks,
                "recovered_handoffs": self.recovered_handoffs,
                "strikes_recorded": self.strikes_recorded,
                "backpressure_aborts": self.backpressure_aborts,
                "idle_timeouts": self.idle_timeouts,
                "dispatch_waits": self.dispatch_waits,
            }


class PullStore:
    """The Redis side of the pull channel, with a bounded park budget."""

    def __init__(
        self,
        redis: Any,
        settings: Any,
        *,
        instance_id: str | None = None,
        metrics: PullMetrics | None = None,
        shared: Any = None,
        clock=time.time,
    ) -> None:
        self.redis = redis
        #: The coordinator's normal client for every non-blocking operation
        #: (nonce, park key, queue, claim, strikes). Only the blocking pop uses
        #: ``redis``, because a full park pool must never starve auth: the 41st
        #: park has to be refused ``pull_capacity``, not fail its nonce with a
        #: pool-wait error (G6).
        self.shared = shared if shared is not None else redis
        #: The frame stream's own client. Assigned by ``from_url``; a store built
        #: by hand (tests, replicas) falls back to ``redis`` in ``Coordinator``.
        self.frames: Any = redis
        self.settings = settings
        self.instance_id = instance_id or uuid.uuid4().hex
        self.metrics = metrics or PullMetrics()
        self._clock = clock
        self._pool = getattr(redis, "connection_pool", None)
        self._parked = 0
        self._gate = threading.Lock()
        #: Set by ``Coordinator``: a job that reached the inflight list but was
        #: cancelled before delivery must be failed (hold released), not left
        #: for the 900 s sweep.
        self.on_lost_handoff: Callable[[str], Awaitable[Any]] | None = None
        # A park above the pool size would queue for a connection, not park.
        self.capacity = max(
            1, min(settings.pull_max_parked_per_instance, settings.pull_park_pool_size)
        )

    @classmethod
    def from_url(cls, url: str, settings: Any) -> PullStore:
        """Three bounded pools on the pull database, nothing borrowed from the CDN.

        ``url`` is the pull store's own database (``TCDN_AI_REDIS_URL``). Parks
        hold a connection for the whole long-poll, so they get a pool of their
        own; every non-blocking pull operation (nonce, park key, queue, claim,
        strikes) uses a second pool on the SAME database. The second pool used
        to be the coordinator's shared client, which was harmless while both
        URLs happened to be the same database and wrong the moment the pull
        store became its own: the park key was written to one database and
        BLOCKING-popped from another, so a woken park never woke (C5/L2).
        """
        return cls._build(url, settings)

    @classmethod
    def _build(cls, url: str, settings: Any) -> PullStore:
        """Build the three named pools (park, shared, frames).

        Every pool carries a hard ``max_connections`` and a ``CLIENT SETNAME``
        role (C6b/A2). The name is how an operator — and the soak's CLIENT LIST
        sampler — can attribute a connection to the process and pool that owns
        it, instead of inferring it from a total.
        """
        from redis.asyncio import BlockingConnectionPool, ConnectionPool, Redis

        pid = os.getpid()
        pool = ConnectionPool.from_url(
            url,
            max_connections=settings.pull_park_pool_size,
            client_name=f"pull-park:{pid}",
            decode_responses=False,
            socket_connect_timeout=5,
            # BLPOP waits up to 25 s; a shorter read timeout would abort a park.
            socket_timeout=settings.pull_wait_max_seconds + 10,
            health_check_interval=30,
        )
        # As large as the park pool, deliberately: every park also uses this
        # pool before and after its blocking pop, so a smaller side pool
        # serialised the fleet behind itself — measured at 36 of 40 parks
        # reaching the nonce stage with a 10-connection side pool.
        #
        # A *waiting* pool, unlike the park pool. ``ConnectionPool``'s
        # ``get_available_connection`` is synchronous: it raises
        # ``MaxConnectionsError`` the instant the last connection is out
        # rather than waiting, which a soak with fifty clients against one
        # pool turned into ``pull_store_unavailable`` on parks and an
        # unhandled 500 on claims. A burst above the pool size is normal
        # traffic, so it queues here — bounded, so a wedged pool still fails
        # instead of holding the request forever. The park pool stays a normal
        # pool on purpose: a park above the fleet's capacity must be refused
        # ``pull_capacity`` (G6), not queued behind itself.
        shared_pool = BlockingConnectionPool.from_url(
            url,
            max_connections=max(1, settings.pull_park_pool_size),
            timeout=SHARED_POOL_WAIT_SECONDS,
            client_name=f"pull-shared:{pid}",
            decode_responses=False,
            socket_connect_timeout=5,
            socket_timeout=settings.pull_wait_max_seconds + 10,
            health_check_interval=30,
        )
        # Frames are binary, so they need a non-decoding client; they also need
        # a pool that parks cannot occupy. This pool is small because reads poll
        # (``pull_frame_poll_seconds``) and never hold a connection in a block.
        frame_pool = BlockingConnectionPool.from_url(
            url,
            max_connections=settings.pull_frame_pool_size,
            timeout=SHARED_POOL_WAIT_SECONDS,
            client_name=f"pull-frames:{pid}",
            decode_responses=False,
            socket_connect_timeout=5,
            socket_timeout=settings.pull_wait_max_seconds + 10,
            health_check_interval=30,
        )
        store = cls(
            Redis(connection_pool=pool),
            settings,
            shared=Redis(connection_pool=shared_pool),
        )
        store.frames = Redis(connection_pool=frame_pool)
        logger.info("tcdn-ai pull redis roles (hard caps): %s", store.redis_roles)
        return store

    @property
    def redis_roles(self) -> dict[str, int]:
        """The hard cap of every pool this store owns, by role.

        Exposed so the soak and the startup log can state the budget rather
        than assert it: the sum of these plus the coordinator's own clients is
        what the mount decision compared with ``TCDN_AI_REDIS_MAX_CONNECTIONS``.
        """
        out: dict[str, int] = {}
        for role, client in (
            ("pull-park", self.redis),
            ("pull-shared", self.shared),
            ("pull-frames", self.frames),
        ):
            pool = getattr(client, "connection_pool", None)
            cap = getattr(pool, "max_connections", None)
            if isinstance(cap, int):
                out[role] = cap
        return out

    @property
    def active_parks(self) -> int:
        with self._gate:
            return self._parked

    @property
    def pool_in_use(self) -> int:
        """Connections currently checked out of the dedicated park pool.

        Exposed because a cancelled blocking pop that returns a desynchronised
        connection to the pool is invisible until a later command reads the
        wrong reply; the count is how a test proves nothing was left behind.
        """
        pool = self._pool
        if pool is None:
            return 0
        return len(getattr(pool, "_in_use_connections", ()))

    def try_acquire_park(self) -> bool:
        with self._gate:
            if self._parked >= self.capacity:
                self.metrics.record_skip()
                return False
            self._parked += 1
            return True

    def release_park(self) -> None:
        with self._gate:
            self._parked = max(0, self._parked - 1)

    # ── nonce and park keys ────────────────────────────────────────────────

    async def consume_nonce(self, node_id: str, nonce: str) -> bool:
        try:
            stored = await self.shared.set(
                NONCE_KEY.format(node_id=node_id, nonce=nonce),
                b"1",
                nx=True,
                ex=self.settings.pull_nonce_ttl_seconds,
            )
        except Exception as exc:  # fail closed: no shared replay cache, no park
            logger.warning(
                "pull nonce consume failed (%s): %s",
                type(exc).__name__,
                str(exc)[:160],
            )
            raise UnavailableError(
                "the pull replay cache is unavailable",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            ) from exc
        return bool(stored)

    async def current_park(
        self, node_id: str, *, raise_on_error: bool = False
    ) -> dict[str, Any] | None:
        try:
            raw = await self.shared.get(PARK_KEY.format(node_id=node_id))
        except Exception as exc:
            if raise_on_error:
                raise UnavailableError(
                    "the pull park store is unavailable",
                    code="pull_store_unavailable",
                    details={"retry_after": 2},
                ) from exc
            return None
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("park_id"), str):
            return None
        # C10: a park is live only while its reader proves it. The lease is
        # refreshed between pop slices by the request that is actually waiting;
        # a restored snapshot value has an old one and must not be selectable.
        if not park_is_live(data, self._clock()):
            return None
        data["node_id"] = node_id
        return data

    async def is_parked(self, node_id: str) -> bool:
        return await self.current_park(node_id) is not None

    async def reserve_park(
        self, node_id: str, park_id: str, job_id: str, ttl_seconds: int
    ) -> bool:
        """Claim this node's single park slot for one job, atomically.

        ``SET NX`` is the whole guarantee: of two placements that saw the same
        park, exactly one wins. The value carries the park id, so a reservation
        can never be mistaken for one belonging to a later park of the same
        node, and both keys expire on their own if the coordinator dies.
        """
        ttl = max(1, int(ttl_seconds))
        try:
            reserved = await self.shared.set(
                RESERVE_KEY.format(node_id=node_id),
                f"{job_id}|{park_id}",
                nx=True,
                ex=ttl,
            )
            if not reserved:
                return False
            await self.shared.set(
                PLACE_KEY.format(job_id=job_id), f"{node_id}|{park_id}", ex=ttl
            )
        except Exception as exc:
            raise UnavailableError(
                "the pull park store is unavailable",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            ) from exc
        return True

    async def release_park_reservation(self, job_id: str) -> bool:
        """Give the slot back, without deleting a newer job's reservation."""
        try:
            raw = await self.shared.get(PLACE_KEY.format(job_id=job_id))
            if not raw:
                return False
            node_id, _, park_id = _text(raw).partition("|")
            key = RESERVE_KEY.format(node_id=node_id)
            current = await self.shared.get(key)
            released = False
            if _text(current) == f"{job_id}|{park_id}":
                released = bool(await self.shared.delete(key))
            await self.shared.delete(PLACE_KEY.format(job_id=job_id))
            return released
        except Exception:
            # The TTL is the backstop; a failed release must not fail a
            # settlement or an early failure that already released the hold.
            return False

    async def park_reservation(self, node_id: str) -> tuple[str, str] | None:
        """``(job_id, park_id)`` holding this node's slot, if any."""
        try:
            raw = await self.shared.get(RESERVE_KEY.format(node_id=node_id))
        except Exception:
            return None
        if not raw:
            return None
        job_id, _, park_id = _text(raw).partition("|")
        return (job_id, park_id) if job_id and park_id else None

    async def is_ready(self, node_id: str) -> bool:
        """Parked *and* not in strike backoff: what the scheduler may pick."""
        if await self.in_backoff(node_id):
            return False
        return await self.is_parked(node_id)

    # ── strikes and backoff (G4) ────────────────────────────────────

    async def register_strike(self, node_id: str) -> int:
        """Count one start-window failure and return the new consecutive count."""
        try:
            count = int(await self.shared.incr(STRIKES_KEY.format(node_id=node_id)))
            await self.shared.expire(
                STRIKES_KEY.format(node_id=node_id),
                self.settings.pull_strike_decay_seconds,
            )
        except Exception:
            return 0
        self.metrics.record_strike()
        return count

    async def strike_count(self, node_id: str) -> int:
        try:
            raw = await self.shared.get(STRIKES_KEY.format(node_id=node_id))
        except Exception:
            return 0
        if raw is None:
            return 0
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    async def begin_backoff(self, node_id: str, seconds: float) -> None:
        try:
            await self.shared.set(
                BACKOFF_KEY.format(node_id=node_id),
                b"1",
                ex=max(1, int(seconds)),
            )
        except Exception:
            pass

    async def in_backoff(self, node_id: str) -> bool:
        try:
            return bool(await self.shared.exists(BACKOFF_KEY.format(node_id=node_id)))
        except Exception:
            return False

    async def strike_report(self, node_ids: list[str]) -> dict[str, Any]:
        """Per-node strikes and remaining backoff for the admin report (G4)."""
        strikes: dict[str, int] = {}
        backoff: dict[str, int] = {}
        for node_id in node_ids:
            count = await self.strike_count(node_id)
            if count:
                strikes[node_id] = count
            try:
                ttl = int(await self.shared.ttl(BACKOFF_KEY.format(node_id=node_id)))
            except Exception:
                ttl = -2
            if ttl > 0:
                backoff[node_id] = ttl
        return {"strikes": strikes, "backoff_seconds": backoff}

    async def parked_count(self) -> int | None:
        try:
            count = 0
            async for _key in self.shared.scan_iter(match="ai:pull:park:*"):
                count += 1
            return count
        except Exception:
            return None

    # ── park and claim ─────────────────────────────────────────────────────

    async def open_park(self, node_id: str, wait_seconds: int) -> dict[str, Any] | None:
        """Write the park key, block on this park's own queue, then clean up.

        The queue is per park_id, so a newer park overwriting the key makes this
        one a zombie: it keeps waiting on a queue nobody will push to, and its
        cleanup cannot delete the newer park key.
        """
        park_id = secrets.token_hex(16)
        value = self._park_value(park_id)
        park_key = PARK_KEY.format(node_id=node_id)
        queue_key = QUEUE_KEY.format(node_id=node_id, park_id=park_id)
        inflight_key = INFLIGHT_KEY.format(node_id=node_id, park_id=park_id)
        raw: bytes | None = None
        delivered: bytes | None = None
        try:
            # Shielded: a cancel can otherwise land after the SET was sent but
            # before its reply was read, leaving a park key with no owner.
            await _finish_cleanup(self._set_park(park_key, value))
            deadline = self._clock() + max(0.0, float(wait_seconds))
            while True:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return None
                slice_seconds = max(0.1, min(PARK_SLICE_SECONDS, remaining))
                try:
                    raw = await self._blocking_pop(
                        queue_key, inflight_key, slice_seconds
                    )
                except UnavailableError:
                    raise
                except Exception as exc:
                    # A blocking pop can fail after the park key was written.
                    # That is a store outage, not a timeout: answer 503, never
                    # 204.
                    raise UnavailableError(
                        "the pull park store is unavailable",
                        code="pull_store_unavailable",
                        details={"retry_after": 2},
                    ) from exc
                if raw is not None:
                    break
                # The slice timed out on a connection that is alive, so this
                # reader really is waiting: refresh the lease (and the key's
                # TTL) before the next slice. A park restored from a snapshot
                # after a store restart never gets here, so its stale lease
                # keeps it out of every claim (C10).
                value = self._park_value(park_id)
                touched = await _finish_cleanup(
                    self._touch_park(park_key, park_id, value)
                )
                if not touched:
                    # A newer park owns the key now: this one is a zombie and
                    # must not refresh (and clobber) the replacement's value.
                    return None
            # A cancel arriving here would otherwise discard an item that was
            # already read; the cleanup below finishes under a shield instead.
            await _finish_cleanup(self._clear_inflight(inflight_key, raw))
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not isinstance(
                payload.get("job_id"), str
            ):
                return None
            # Proof of delivery for the start watchdog: this park accepted the
            # handoff, so a later missing start-ack is a worker fault, not a
            # coordinator race (C8/W2).
            if isinstance(payload.get("claim_id"), str):
                await self.mark_delivered(
                    payload["job_id"], node_id, payload["claim_id"]
                )
            # This handoff is now the worker's. A transient failure to clear it
            # from the inflight list (a just-restarted store) must never let
            # this park's cleanup fail it as an orphan (C10).
            delivered = raw
            return payload
        except asyncio.CancelledError:
            # The server may already have moved the item, a push may have
            # landed just before the cancel, or the cancel may have arrived
            # after the item was read but before it was returned. Close the
            # park key first (no further push can succeed), fail a job we did
            # read, then fail everything still queued or inflight (G1): a
            # claimed job must never sit in a queue nobody reads until the
            # sweep, and never hold its reservation for 900 s.
            self.metrics.record_cancelled_park()
            await self._delete_if_value(park_key, value)
            if raw is not None:
                await self._fail_orphan(raw)
            await self._drain_orphans(queue_key, inflight_key)
            raise
        finally:
            # Cleanup runs to completion even when this task was cancelled: a
            # cancel landing in a cleanup await used to discard the return
            # value of an already-read job, losing it (G1). If the cancel
            # landed here, the handler that would have failed the job never
            # ran, so fail it now and still report the cancellation.
            cancelled_here = False
            try:
                await _finish_cleanup(self._delete_if_value(park_key, value))
                await _finish_cleanup(
                    self._drain_orphans(queue_key, inflight_key, delivered=delivered)
                )
            except asyncio.CancelledError:
                cancelled_here = True
                try:
                    await _finish_cleanup(
                        self._drain_orphans(
                            queue_key, inflight_key, delivered=delivered
                        )
                    )
                except Exception:
                    pass
            except Exception:
                pass
            if cancelled_here and raw is not None:
                try:
                    await _finish_cleanup(self._fail_orphan(raw))
                except Exception:
                    pass
                raise asyncio.CancelledError

    async def _blocking_pop(
        self, queue_key: str, inflight_key: str, wait_seconds: int
    ) -> bytes | None:
        """BLMOVE the next job to the inflight list, or None on timeout.

        The move is atomic on the server, which is what makes cancellation
        safe: a cancelled ``read_response`` may lose the reply, but the job is
        in ``inflight_key`` and ``_recover_inflight`` can still fail it.

        The connection is taken from the pool explicitly. ``Redis.blpop``
        returns it to the pool in a ``finally`` even when the read is
        cancelled, leaving an unread reply (or a half-sent command) on the
        socket: the next command on that connection would read the stale
        answer. On cancellation this connection is disconnected instead, so the
        pool reconnects a fresh one on next use.
        """
        pool = self._pool
        if pool is None:
            # Small test doubles: no pool to manage, and cancellation safety is
            # covered by the live-Redis lane above. A double that implements
            # BLMOVE gets the real move-to-inflight semantics (the cleanup
            # regression test depends on it).
            if hasattr(self.redis, "blmove"):
                return await self.redis.blmove(
                    queue_key, inflight_key, timeout=wait_seconds
                )
            pair = await self.redis.blpop(queue_key, timeout=wait_seconds)
            return None if pair is None else pair[1]
        connection = await pool.get_connection()
        try:
            await connection.send_command(
                "BLMOVE", queue_key, inflight_key, "LEFT", "RIGHT", str(wait_seconds)
            )
            reply = await connection.read_response()
        except BaseException:
            await connection.disconnect()
            raise
        finally:
            await pool.release(connection)
        if reply is None:
            return None
        return reply if isinstance(reply, bytes) else str(reply).encode()

    async def _clear_inflight(self, inflight_key: str, raw: bytes) -> None:
        try:
            await self.shared.lrem(inflight_key, 0, raw)
        except Exception:
            pass

    async def _drain_orphans(
        self, queue_key: str, inflight_key: str, *, delivered: bytes | None = None
    ) -> None:
        """Atomically take both lists, then fail every job in them.

        Only a park that has ended drains: normal delivery removes its own item
        from the inflight list before returning, and a queue is per park, so
        anything left belongs to a handoff that will never be read.

        ``delivered`` is the one item this park *did* hand to its worker. A
        failed inflight clear (a transient error on a just-restarted store)
        leaves a copy behind; failing it would revoke a job the worker already
        holds, and its start-ack would then be refused as ``job_failed`` (C10:
        measured 1 in 20 Redis-restart runs). The copy is dropped, never failed.
        """
        try:
            items = await self.shared.eval(_DRAIN_ORPHANS, 2, queue_key, inflight_key)
        except (AttributeError, NotImplementedError, TypeError):
            items = []
            for key in (queue_key, inflight_key):
                found = await self.shared.lrange(key, 0, -1)
                items.extend(found or [])
                await self.shared.delete(key)
        except Exception:
            return
        orphans = [
            raw for raw in (items or []) if delivered is None or raw != delivered
        ]
        if orphans:
            logger.warning(
                "draining %d orphaned handoff(s) from %s", len(orphans), queue_key
            )
        for raw in orphans:
            await self._fail_orphan(raw)

    async def _fail_orphan(self, raw: Any) -> None:
        job_id = _job_from_payload(raw)
        if job_id is None or self.on_lost_handoff is None:
            return
        try:
            await self.on_lost_handoff(job_id)
            self.metrics.record_recovered_handoff()
        except Exception:
            logger.warning("could not fail orphaned pull job %s", job_id)

    def _park_value(self, park_id: str) -> str:
        return json.dumps(
            {
                "park_id": park_id,
                "instance_id": self.instance_id,
                "parked_at": int(self._clock()),
                "lease": self._clock(),
            }
        )

    async def _touch_park(self, key: str, park_id: str, value: str) -> bool:
        """Refresh a waiting park's lease, only while it still owns the key."""
        try:
            current = await self.shared.get(key)
        except Exception as exc:
            raise UnavailableError(
                "the pull park store is unavailable",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            ) from exc
        if current is None:
            return False
        try:
            data = json.loads(
                current.decode() if isinstance(current, bytes) else current
            )
        except (TypeError, ValueError):
            return False
        if not isinstance(data, dict) or data.get("park_id") != park_id:
            return False
        await self._set_park(key, value)
        return True

    async def _set_park(self, key: str, value: str) -> None:
        try:
            await self.shared.set(key, value, ex=self.settings.pull_park_ttl_seconds)
        except Exception as exc:
            raise UnavailableError(
                "the pull park store is unavailable",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            ) from exc

    async def _delete_if_value(self, key: str, value: str) -> None:
        # A cancelled park's blocking connection is disconnected, and the pool
        # may hand the replacement a socket that is still settling. The delete
        # is the only thing standing between a dead park key and a claim that
        # pushes into a queue nobody reads, so it is retried (TTL is the last
        # resort, not the cleanup).
        try:
            park_id = json.loads(value).get("park_id")
        except (TypeError, ValueError):
            park_id = None
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                await self.shared.eval(_DELETE_IF_VALUE, 1, key, value, str(park_id))
                return
            except (AttributeError, NotImplementedError):
                # Small test doubles need not implement Lua; this is still
                # correct under the test's single-threaded usage.
                current = await self.shared.get(key)
                if current is not None:
                    decoded = (
                        current.decode() if isinstance(current, bytes) else current
                    )
                    try:
                        names = json.loads(decoded).get("park_id")
                    except (TypeError, ValueError):
                        names = None
                    if names is not None and names == park_id:
                        await self.shared.delete(key)
                return
            except Exception as exc:
                last_error = exc
                await asyncio.sleep(0.01 * (attempt + 1))
        logger.warning(
            "could not delete pull park key %s (%s); its TTL will clear it",
            key,
            type(last_error).__name__,
        )

    async def push(
        self,
        park: dict[str, Any],
        job_id: str,
        sealed: dict[str, Any],
        claim_id: str | None = None,
    ) -> bool:
        """Enqueue on the queue of the park the claim read, if it still exists.

        False means the park ended between the read and the push (the key is
        gone or replaced). The caller fails the job early: enqueueing into a
        queue nobody will read would strand the hold until the sweep.
        """
        claim_id = claim_id or secrets.token_hex(16)
        node_id = str(park["node_id"])
        park_id = str(park["park_id"])
        park_key = PARK_KEY.format(node_id=node_id)
        queue_key = QUEUE_KEY.format(node_id=node_id, park_id=park_id)
        enqueued_at = self._clock()
        payload = {
            "job_id": job_id,
            "claim_id": claim_id,
            "enqueued_at": enqueued_at,
            "sealed": sealed,
        }
        try:
            pushed = await self.shared.eval(
                _PUSH_IF_PARK,
                2,
                park_key,
                queue_key,
                park_id,
                json.dumps(payload).encode(),
                self.settings.pull_queue_ttl_seconds,
            )
            if pushed == 0:
                return False
            await self.shared.set(
                CLAIM_KEY.format(job_id=job_id),
                json.dumps(
                    {
                        "enqueued_at": enqueued_at,
                        "node_id": node_id,
                        "claim_id": claim_id,
                    }
                ),
                ex=self.settings.pull_claim_ttl_seconds,
            )
        except (AttributeError, NotImplementedError, TypeError):
            # Small test doubles: the park dict was read from the current key a
            # moment ago, so the plain push is correct single-threaded.
            await self.shared.rpush(queue_key, json.dumps(payload).encode())
            await self.shared.expire(queue_key, self.settings.pull_queue_ttl_seconds)
            await self.shared.set(
                CLAIM_KEY.format(job_id=job_id),
                json.dumps(
                    {
                        "enqueued_at": enqueued_at,
                        "node_id": node_id,
                        "claim_id": claim_id,
                    }
                ),
                ex=self.settings.pull_claim_ttl_seconds,
            )
        except Exception as exc:
            raise UnavailableError(
                "the pull queue is unavailable",
                code="pull_handoff_failed",
                details={"retry_after": 2},
            ) from exc
        return True

    async def mark_delivered(self, job_id: str, node_id: str, claim_id: str) -> None:
        """Record that a worker's park popped this handoff.

        Best effort: the marker only feeds the strike decision, and a Redis
        failure there must never be mistaken for a worker fault.
        """
        try:
            await self.shared.set(
                DELIVERED_KEY.format(job_id=job_id),
                f"{node_id}|{claim_id}".encode(),
                ex=self.settings.pull_claim_ttl_seconds,
            )
        except Exception:
            pass

    async def delivery(self, job_id: str) -> dict[str, Any] | None:
        try:
            raw = await self.shared.get(DELIVERED_KEY.format(job_id=job_id))
        except Exception:
            return None
        if not raw:
            return None
        node_id, _, claim_id = _text(raw).partition("|")
        if not node_id or not claim_id:
            return None
        return {"node_id": node_id, "claim_id": claim_id}

    async def claim_record(self, job_id: str) -> dict[str, Any] | None:
        """The coordinator's record of this handoff (node, claim id, enqueue)."""
        try:
            raw = await self.shared.get(CLAIM_KEY.format(job_id=job_id))
        except Exception:
            return None
        if raw is None:
            return None
        try:
            record = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    async def mark_started(
        self, job_id: str, *, claim_id: str | None = None
    ) -> str | None:
        """Record start and the measured dispatch for a proven claim.

        ``claim_id`` is the node's proof that it owns this handoff. A missing or
        mismatched id returns None and writes nothing: a bare API key cannot
        acknowledge work it did not receive.
        """
        claim = await self.claim_record(job_id)
        if claim is None:
            return None
        if claim_id is not None and claim.get("claim_id") != claim_id:
            return None
        raw_enqueued = claim.get("enqueued_at")
        try:
            enqueued_at: float | None = (
                float(raw_enqueued) if raw_enqueued is not None else None
            )
        except (TypeError, ValueError):
            enqueued_at = None
        node_id = str(claim.get("node_id") or "") or None
        try:
            already = bool(await self.shared.exists(START_KEY.format(job_id=job_id)))
            await self.shared.set(
                START_KEY.format(job_id=job_id),
                b"1",
                ex=self.settings.pull_queue_ttl_seconds,
            )
        except Exception:
            return node_id
        if not already and enqueued_at is not None and node_id is not None:
            self.metrics.record_dispatch(
                node_id, (self._clock() - enqueued_at) * 1000.0
            )
        return node_id

    async def started(self, job_id: str) -> bool:
        try:
            return bool(await self.shared.exists(START_KEY.format(job_id=job_id)))
        except Exception:
            # Unknown is treated as started here: the TTL sweep, not this
            # best-effort check, is the durable authority.
            return True

    async def stale_unstarted(self, timeout_seconds: float) -> list[str]:
        """Claimed jobs older than the window with no start marker."""
        stale: list[str] = []
        now = self._clock()
        try:
            async for key in self.shared.scan_iter(match="ai:pull:claimed:*"):
                raw = await self.shared.get(key)
                if raw is None:
                    continue
                try:
                    claim = json.loads(raw)
                    enqueued = float(claim["enqueued_at"])
                except (KeyError, TypeError, ValueError):
                    continue
                if now - enqueued <= timeout_seconds:
                    continue
                job_id = _job_from_claim_key(key)
                if job_id and not await self.started(job_id):
                    stale.append(job_id)
        except Exception:
            return []
        return sorted(set(stale))

    async def forget(self, job_id: str) -> None:
        try:
            await self.shared.delete(
                CLAIM_KEY.format(job_id=job_id), START_KEY.format(job_id=job_id)
            )
        except Exception:
            pass


def _text(value: Any) -> str:
    """A stored value as text, whether the pool decodes responses or not."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


async def _finish_cleanup(coro: Awaitable[Any]) -> Any:
    """Run ``coro`` to completion, then report whether a cancel arrived.

    ``finally`` blocks still run when a task is cancelled; awaiting there can
    raise a second ``CancelledError`` at exactly the moment the result is
    already decided. Shield the work and keep waiting so the cleanup always
    finishes, then re-raise the cancellation to the caller (never swallow it:
    a delivered job with a disconnected client must be failed, not reported).
    """
    task = asyncio.ensure_future(coro)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
            continue
    if task.exception() is not None:
        raise task.exception()  # type: ignore[misc]
    if interrupted:
        raise asyncio.CancelledError
    return task.result()


def _job_from_payload(raw: Any) -> str | None:
    try:
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        payload = json.loads(text)
    except (TypeError, ValueError, UnicodeDecodeError):
        return None
    job_id = payload.get("job_id") if isinstance(payload, dict) else None
    return job_id if isinstance(job_id, str) and job_id else None


def _job_from_claim_key(key: Any) -> str | None:
    text = key.decode() if isinstance(key, bytes) else str(key)
    prefix = "ai:pull:claimed:"
    if not text.startswith(prefix):
        return None
    job_id = text[len(prefix) :]
    return job_id or None
