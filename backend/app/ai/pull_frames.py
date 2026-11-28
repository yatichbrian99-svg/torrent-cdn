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

import time
from typing import Any

FRAMES_KEY = "ai:pull:frames:{job_id}"
#: Written by the gateway consumer as it reads. An upload that nobody reads is
#: aborted instead of filling Redis (F1 backpressure).
PROGRESS_KEY = "ai:pull:frames:progress:{job_id}"
FIELD = b"frame"


class PullFrameStream:
    """A bounded, expiring stream per job, with a consumer-progress marker."""

    def __init__(self, redis: Any, settings: Any, *, clock=time.time) -> None:
        self.redis = redis
        self.settings = settings
        self._clock = clock

    @staticmethod
    def _key(job_id: str) -> str:
        return FRAMES_KEY.format(job_id=job_id)

    @staticmethod
    def _progress_key(job_id: str) -> str:
        return PROGRESS_KEY.format(job_id=job_id)

    async def exists(self, job_id: str) -> bool:
        return bool(await self.redis.exists(self._key(job_id)))

    async def length(self, job_id: str) -> int:
        return int(await self.redis.xlen(self._key(job_id)))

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
        key = self._key(job_id)
        entry_id = await self.redis.xadd(
            key,
            {FIELD: frame},
            maxlen=self.settings.pull_frame_stream_maxlen,
            approximate=True,
        )
        await self.redis.expire(key, self.settings.pull_frame_ttl_seconds)
        return int(entry_id.split(b"-")[0]) if isinstance(entry_id, bytes) else 0

    async def mark_consumer(self, job_id: str) -> None:
        await self.redis.set(
            self._progress_key(job_id),
            str(int(self._clock())).encode(),
            ex=self.settings.pull_frame_ttl_seconds,
        )

    async def consumer_seen(self, job_id: str) -> bool:
        return bool(await self.redis.exists(self._progress_key(job_id)))

    async def consumer_age(self, job_id: str) -> float | None:
        raw = await self.redis.get(self._progress_key(job_id))
        if raw is None:
            return None
        try:
            return max(0.0, self._clock() - float(raw))
        except (TypeError, ValueError):
            return None

    async def read(
        self, job_id: str, last_id: str, *, block_ms: int
    ) -> list[tuple[str, bytes]]:
        """Read entries after ``last_id``; empty on timeout."""
        response = await self.redis.xread(
            {self._key(job_id): last_id}, block=block_ms, count=128
        )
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
