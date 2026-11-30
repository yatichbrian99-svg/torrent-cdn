"""The pull frame stream: sealed worker output carried through Redis (C4/F1).

The push path streams sealed frames straight back over the worker's HTTP
response. A listener-less pull worker has no such response, so it uploads the
same encoded frames and the coordinator's gateway consumes them from a Redis
stream.

Only already-sealed frames go in: a token frame is AEAD ciphertext, the final
frame is the signed receipt. The stream therefore carries no prompt or
completion text, and its key name is the opaque job id (see the canary scan).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from .errors import UnavailableError
from .redis_cache import note_redis_failure

FRAMES_KEY = "ai:pull:frames:{job_id}"
#: Written by the gateway consumer as it reads. An upload that nobody reads is
#: aborted instead of filling Redis (F1 backpressure).
PROGRESS_KEY = "ai:pull:frames:progress:{job_id}"
FIELD = b"frame"


class PullFrameStream:
    """A bounded, expiring stream per job, with a consumer-progress marker."""

    #: Consecutive failed polls tolerated before the stream is declared broken.
    #: At the default 50 ms poll that is one second of "no connection right
    #: now", which a burst can produce; a real outage outlives it.
    MAX_READ_FAILURES = 20

    def __init__(self, redis: Any, settings: Any, *, clock=time.time) -> None:
        self.redis = redis
        self.settings = settings
        self._clock = clock
        self._read_failures = 0

    @staticmethod
    def _key(job_id: str) -> str:
        return FRAMES_KEY.format(job_id=job_id)

    @staticmethod
    def _progress_key(job_id: str) -> str:
        return PROGRESS_KEY.format(job_id=job_id)

    async def _reset_pool(self) -> None:
        """Close every pooled connection so the next command dials afresh.

        A restart leaves the pool holding sockets to the old process. Draining
        the pool is the difference between "eventually one request happens to
        pick a live connection" and "the next command works" (C8/W1).
        """
        pool = getattr(self.redis, "connection_pool", None)
        if pool is None:
            return
        try:
            await pool.disconnect()
        except Exception:  # a reset must never mask the original failure
            pass

    async def _read_once_more(self, call: Any) -> Any:
        """One retry for a read after a Redis restart.

        The first command sent on a pooled connection from before a restart can
        fail while a fresh connection succeeds. These reads are idempotent, so
        reset the pool and retry once instead of returning 503 before the route
        has even looked at the stream (C8/W1).
        """
        try:
            return await call()
        except Exception as exc:
            if not isinstance(
                exc, (RedisConnectionError, RedisTimeoutError, TimeoutError)
            ):
                raise
            await self._reset_pool()
            await asyncio.sleep(0.05)
            return await call()

    async def exists(self, job_id: str) -> bool:
        return bool(
            await self._read_once_more(lambda: self.redis.exists(self._key(job_id)))
        )

    async def length(self, job_id: str) -> int:
        return int(
            await self._read_once_more(lambda: self.redis.xlen(self._key(job_id)))
        )

    async def in_flight(self) -> int:
        """Frame streams that exist right now (operator gauge, not a counter)."""
        count = 0
        async for key in self.redis.scan_iter(match=FRAMES_KEY.format(job_id="*")):
            name = key.decode() if isinstance(key, bytes) else str(key)
            if ":progress:" in name:
                continue
            count += 1
        return count

    async def append(self, job_id: str, frame: bytes) -> int:
        """Append one sealed frame, failing closed with a stable code.

        A full ``noeviction`` instance answers an ``XADD`` with an OOM error.
        Letting that surface raw made the upload a 500 with a generic body, so
        the worker could not tell "retry later" from "the job is broken" and
        the caller saw an unexplained failure. The code is stable, the stream is
        deleted by the caller's error path, and the claim's start window
        releases the hold — no job is left behind (C5/L2).
        """
        key = self._key(job_id)
        # A pool that served the job before a Redis restart can hand out one
        # dead connection on first use afterwards. That is a single retryable
        # transport error, not a broken store: retrying once (redis-py discards
        # the dead connection and replaces it) is what makes the first job
        # after a restart work instead of failing its gateway 30 s later. A
        # second failure is a real outage and keeps the stable code.
        for attempt in (0, 1):
            try:
                entry_id = await self.redis.xadd(
                    key,
                    {FIELD: frame},
                    maxlen=self.settings.pull_frame_stream_maxlen,
                    approximate=True,
                )
                await self.redis.expire(key, self.settings.pull_frame_ttl_seconds)
                return (
                    int(entry_id.split(b"-")[0]) if isinstance(entry_id, bytes) else 0
                )
            except Exception as exc:
                note_redis_failure("pull_frame_append", job_id, exc)
                # Only a dead socket is retryable. An OOM is the store saying
                # "full": retrying can succeed by trimming the stream and would
                # hide the pressure the caller must back off from.
                retryable = isinstance(
                    exc, (RedisConnectionError, RedisTimeoutError, TimeoutError)
                )
                if attempt == 0 and retryable:
                    await self._reset_pool()
                    await asyncio.sleep(0.05)
                    continue
                raise UnavailableError(
                    "the pull frame store is unavailable or full",
                    code="pull_frame_store_unavailable",
                    details={"retry_after": 2},
                ) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    async def mark_consumer(self, job_id: str) -> None:
        async def _set() -> Any:
            return await self.redis.set(
                self._progress_key(job_id),
                str(int(self._clock())).encode(),
                ex=self.settings.pull_frame_ttl_seconds,
            )

        await self._read_once_more(_set)

    async def consumer_seen(self, job_id: str) -> bool:
        return bool(
            await self._read_once_more(
                lambda: self.redis.exists(self._progress_key(job_id))
            )
        )

    async def consumer_age(self, job_id: str) -> float | None:
        raw = await self._read_once_more(
            lambda: self.redis.get(self._progress_key(job_id))
        )
        if raw is None:
            return None
        try:
            return max(0.0, self._clock() - float(raw))
        except (TypeError, ValueError):
            return None

    async def read(
        self, job_id: str, last_id: str, *, block_ms: int = 0
    ) -> list[tuple[str, bytes]]:
        """Read entries after ``last_id``; empty when there are none yet.

        ``block_ms=0`` is the gateway's mode: a non-blocking poll. A blocking
        XREAD holds one connection for the whole block, so a process serving N
        concurrent streams needs N connections — which is exactly how a full
        pool turned into ``MaxConnectionsError`` 500s mid-stream (C6b/A3). The
        caller polls on ``pull_frame_poll_seconds`` instead, releasing the
        connection between reads.

        Any store error becomes the same stable code the upload path uses, so a
        Redis blip ends the stream as an error event rather than an unhandled
        exception after the headers are sent.
        """
        try:
            response = await self.redis.xread(
                {self._key(job_id): last_id}, block=block_ms or None, count=128
            )
        except Exception as exc:
            note_redis_failure("pull_frame_read", job_id, exc)
            # A poll that cannot get a connection is not a broken stream yet:
            # it is the same answer as "no frames this tick", and the gateway
            # polls again. Only a run of failures (a real outage) ends the
            # stream, with the stable code the upload path uses.
            self._read_failures += 1
            if self._read_failures <= self.MAX_READ_FAILURES:
                return []
            raise UnavailableError(
                "the pull frame store is unavailable",
                code="pull_frame_store_unavailable",
                details={"retry_after": 1},
            ) from exc
        self._read_failures = 0
        if not response:
            return []
        await self.mark_consumer(job_id)
        out: list[tuple[str, bytes]] = []
        for _key, entries in response:
            for entry_id, fields in entries:
                frame = fields.get(FIELD)
                if frame is None:
                    continue
                entry = entry_id.decode() if isinstance(entry_id, bytes) else entry_id
                out.append((entry, frame))
        return out

    async def delete(self, job_id: str) -> None:
        try:
            await self.redis.delete(self._key(job_id), self._progress_key(job_id))
        except Exception:
            pass
