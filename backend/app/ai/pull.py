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

import json
import secrets
import threading
import time
import uuid
from collections import deque
from typing import Any

from .errors import UnavailableError

PARK_KEY = "ai:pull:park:{node_id}"
QUEUE_KEY = "ai:pull:queue:{node_id}:{park_id}"
NONCE_KEY = "ai:pull:nonce:{node_id}:{nonce}"
CLAIM_KEY = "ai:pull:claimed:{job_id}"
START_KEY = "ai:pull:started:{job_id}"

#: Delete the park key only if it still belongs to this park. Without the
#: compare, a disconnecting zombie park could delete the *new* park's key.
_DELETE_IF_VALUE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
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
        clock=time.time,
    ) -> None:
        self.redis = redis
        self.settings = settings
        self.instance_id = instance_id or uuid.uuid4().hex
        self.metrics = metrics or PullMetrics()
        self._clock = clock
        self._parked = 0
        self._gate = threading.Lock()
        # A park above the pool size would queue for a connection, not park.
        self.capacity = max(
            1, min(settings.pull_max_parked_per_instance, settings.pull_park_pool_size)
        )

    @classmethod
    def from_url(cls, url: str, settings: Any) -> PullStore:
        """A dedicated bounded pool; the shared client is never used for parks."""
        from redis.asyncio import ConnectionPool, Redis

        pool = ConnectionPool.from_url(
            url,
            max_connections=settings.pull_park_pool_size,
            decode_responses=False,
            socket_connect_timeout=5,
            # BLPOP waits up to 25 s; a shorter read timeout would abort a park.
            socket_timeout=settings.pull_wait_max_seconds + 10,
            health_check_interval=30,
        )
        return cls(Redis(connection_pool=pool), settings)

    @property
    def active_parks(self) -> int:
        with self._gate:
            return self._parked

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
            stored = await self.redis.set(
                NONCE_KEY.format(node_id=node_id, nonce=nonce),
                b"1",
                nx=True,
                ex=self.settings.pull_nonce_ttl_seconds,
            )
        except Exception as exc:  # fail closed: no shared replay cache, no park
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
            raw = await self.redis.get(PARK_KEY.format(node_id=node_id))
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
        data["node_id"] = node_id
        return data

    async def is_parked(self, node_id: str) -> bool:
        return await self.current_park(node_id) is not None

    async def parked_count(self) -> int | None:
        try:
            count = 0
            async for _key in self.redis.scan_iter(match="ai:pull:park:*"):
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
        value = json.dumps(
            {
                "park_id": park_id,
                "instance_id": self.instance_id,
                "parked_at": int(self._clock()),
            }
        )
        park_key = PARK_KEY.format(node_id=node_id)
        queue_key = QUEUE_KEY.format(node_id=node_id, park_id=park_id)
        await self._set_park(park_key, value)
        try:
            try:
                item = await self.redis.blpop(queue_key, timeout=wait_seconds)
            except Exception as exc:
                # A blocking pop can fail after the park key was written. That
                # is a store outage, not a timeout: answer 503, never 204.
                raise UnavailableError(
                    "the pull park store is unavailable",
                    code="pull_store_unavailable",
                    details={"retry_after": 2},
                ) from exc
            if item is None:
                return None
            _key, raw = item
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not isinstance(
                payload.get("job_id"), str
            ):
                return None
            return payload
        finally:
            try:
                await self._delete_if_value(park_key, value)
            except Exception:
                pass
            try:
                await self.redis.delete(queue_key)
            except Exception:
                pass

    async def _set_park(self, key: str, value: str) -> None:
        try:
            await self.redis.set(key, value, ex=self.settings.pull_park_ttl_seconds)
        except Exception as exc:
            raise UnavailableError(
                "the pull park store is unavailable",
                code="pull_store_unavailable",
                details={"retry_after": 2},
            ) from exc

    async def _delete_if_value(self, key: str, value: str) -> None:
        try:
            await self.redis.eval(_DELETE_IF_VALUE, 1, key, value)
        except (AttributeError, NotImplementedError):
            # Small test doubles need not implement Lua; this is still correct
            # under the test's single-threaded usage.
            current = await self.redis.get(key)
            if current is not None:
                decoded = current.decode() if isinstance(current, bytes) else current
                if decoded == value:
                    await self.redis.delete(key)

    async def push(
        self, park: dict[str, Any], job_id: str, sealed: dict[str, Any]
    ) -> None:
        """Enqueue a claimed job on the queue of the park the claim read."""
        node_id = str(park["node_id"])
        park_id = str(park["park_id"])
        queue_key = QUEUE_KEY.format(node_id=node_id, park_id=park_id)
        enqueued_at = self._clock()
        payload = {
            "job_id": job_id,
            "enqueued_at": enqueued_at,
            "sealed": sealed,
        }
        try:
            await self.redis.rpush(queue_key, json.dumps(payload).encode())
            await self.redis.expire(queue_key, self.settings.pull_queue_ttl_seconds)
            await self.redis.set(
                CLAIM_KEY.format(job_id=job_id),
                json.dumps({"enqueued_at": enqueued_at, "node_id": node_id}),
                ex=self.settings.pull_queue_ttl_seconds,
            )
        except Exception as exc:
            raise UnavailableError(
                "the pull queue is unavailable",
                code="pull_handoff_failed",
                details={"retry_after": 2},
            ) from exc

    async def mark_started(self, job_id: str) -> str | None:
        """The worker popped the job: record start and the measured dispatch."""
        try:
            raw = await self.redis.get(CLAIM_KEY.format(job_id=job_id))
        except Exception:
            raw = None
        node_id: str | None = None
        enqueued_at: float | None = None
        if raw is not None:
            try:
                claim = json.loads(raw)
                enqueued_at = float(claim.get("enqueued_at"))
                node_id = str(claim.get("node_id") or "") or None
            except (TypeError, ValueError):
                pass
        try:
            await self.redis.set(
                START_KEY.format(job_id=job_id),
                b"1",
                ex=self.settings.pull_queue_ttl_seconds,
            )
        except Exception:
            pass
        if enqueued_at is not None and node_id is not None:
            self.metrics.record_dispatch(
                node_id, (self._clock() - enqueued_at) * 1000.0
            )
        return node_id

    async def started(self, job_id: str) -> bool:
        try:
            return bool(await self.redis.exists(START_KEY.format(job_id=job_id)))
        except Exception:
            # Unknown is treated as started here: the TTL sweep, not this
            # best-effort check, is the durable authority.
            return True

    async def stale_unstarted(self, timeout_seconds: float) -> list[str]:
        """Claimed jobs older than the window with no start marker."""
        stale: list[str] = []
        now = self._clock()
        try:
            async for key in self.redis.scan_iter(match="ai:pull:claimed:*"):
                raw = await self.redis.get(key)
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
            await self.redis.delete(
                CLAIM_KEY.format(job_id=job_id), START_KEY.format(job_id=job_id)
            )
        except Exception:
            pass


def _job_from_claim_key(key: Any) -> str | None:
    text = key.decode() if isinstance(key, bytes) else str(key)
    prefix = "ai:pull:claimed:"
    if not text.startswith(prefix):
        return None
    job_id = text[len(prefix) :]
    return job_id or None
