"""Listener-less pull worker loop (C4/F4).

A pull worker runs no HTTP listener at all: it parks, receives one sealed job,
proves the handoff with the same signed claim as everything else, runs the
existing engine adapter, uploads the sealed frames and lets the gateway consume
them. Outbound HTTPS (or loopback HTTP in development) is the only network
requirement, which is what an operator behind NAT needs.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

import httpx

from tcdn_ai_sdk.protocol import canonical_json

from . import crypto
from .models import PullRequestPayload, PullStartPayload, SignedEnvelope
from .service import PULL_DOMAIN, PULL_START_DOMAIN
from .worker import WorkerAgent

logger = logging.getLogger(__name__)

#: A 204 means "nothing for you this park". A well-behaved coordinator holds
#: the park open for the requested wait, so an *instant* 204 means the far end
#: is answering without doing the long poll at all. Retrying that immediately
#: is an unbounded request loop against a hostile (or badly broken) coordinator
#: (C10/X3), so consecutive parks are floored to this interval.
PARK_FLOOR_SECONDS = 0.25


class PullWorker:
    """Park → ack → execute → upload, with backoff and jitter."""

    def __init__(
        self,
        *,
        agent: WorkerAgent,
        coordinator_url: str,
        api_key: str,
        timeout: float = 60.0,
        backoff_base: float = 0.5,
        backoff_max: float = 10.0,
        start_ack_timeout_seconds: float = 20.0,
        rng: random.Random | None = None,
        clock=time.monotonic,
    ) -> None:
        self.agent = agent
        self.identity = agent.identity
        self.coordinator_url = coordinator_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        # A handoff is delivered (and a start watchdog is armed server-side)
        # before the worker's pull-start POST reaches the coordinator. A
        # coordinator restart or pool shed must be retried inside that window
        # instead of stranding the job into a false node strike (C12/Z1b).
        self.start_ack_timeout_seconds = start_ack_timeout_seconds
        self._rng = rng or random.SystemRandom()
        self._clock = clock
        self._running = True
        self.parks = 0
        self.jobs = 0
        self.failures = 0

    def stop(self) -> None:
        self._running = False

    # ── proofs ─────────────────────────────────────────────────────────────

    def _park_envelope(self, wait_seconds: int) -> dict[str, Any]:
        payload = PullRequestPayload(
            node_id=self.identity.node_id,
            park_nonce=crypto.new_session_nonce(),
            wait_seconds=wait_seconds,
            sent_at=int(time.time()),
        ).model_dump(mode="json")
        return SignedEnvelope(
            payload=payload,
            key_id=self.identity.identity_key_id,
            sig=crypto.sign(PULL_DOMAIN, payload, self.identity.identity_private_key),
        ).model_dump(mode="json")

    def _proof(self, job_id: str, claim_id: str) -> tuple[dict[str, Any], str]:
        payload = PullStartPayload(
            node_id=self.identity.node_id,
            job_id=job_id,
            claim_id=claim_id,
            sent_at=int(time.time()),
        ).model_dump(mode="json")
        envelope = SignedEnvelope(
            payload=payload,
            key_id=self.identity.identity_key_id,
            sig=crypto.sign(
                PULL_START_DOMAIN, payload, self.identity.identity_private_key
            ),
        )
        return envelope.model_dump(mode="json"), envelope.sig

    def _headers(self, job_id: str, claim_id: str) -> tuple[dict[str, str], dict]:
        envelope, signature = self._proof(job_id, claim_id)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "X-TCDN-Node-Id": self.identity.node_id,
            "X-TCDN-Claim-Id": claim_id,
            "X-TCDN-Sent-At": str(envelope["payload"]["sent_at"]),
            "X-TCDN-Signature": signature,
        }
        return headers, envelope

    # ── loop ───────────────────────────────────────────────────────────────

    def _backoff(self, attempt: int) -> float:
        delay = min(self.backoff_base * (2**attempt), self.backoff_max)
        # Jitter downward only, so the cap is still an upper bound.
        return max(0.0, delay * (0.5 + self._rng.random() * 0.5))

    async def run(self, *, max_jobs: int | None = None) -> None:
        attempt = 0
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            while self._running:
                try:
                    job = await self.park(client)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.failures += 1
                    delay = self._backoff(attempt)
                    attempt = min(attempt + 1, 16)
                    logger.warning(
                        "pull park failed (%s: %s); retry in %.1fs",
                        type(exc).__name__,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                attempt = 0
                if job is None:
                    continue
                try:
                    await self.handle(client, job)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # A job the coordinator refuses to ack is not a reason to
                    # stop being a worker: one hostile handoff (a duplicate job
                    # id, a revoked claim) used to escape here and kill the loop
                    # while the process stayed up (C10/X3). Count it, back off,
                    # park again.
                    self.failures += 1
                    delay = self._backoff(attempt)
                    attempt = min(attempt + 1, 16)
                    logger.warning(
                        "pull job handling failed (%s: %s); retry in %.1fs",
                        type(exc).__name__,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                if max_jobs is not None and self.jobs >= max_jobs:
                    return

    async def park(self, client: httpx.AsyncClient) -> dict[str, Any] | None:
        self.parks += 1
        started = self._clock()
        response = await client.post(
            f"{self.coordinator_url}/api/ai/v1/nodes/{self.identity.node_id}/pull",
            json=self._park_envelope(25),
            headers={"Authorization": f"Bearer {self.api_key}"},
        )
        if response.status_code == 204:
            elapsed = self._clock() - started
            if elapsed < PARK_FLOOR_SECONDS:
                await asyncio.sleep(PARK_FLOOR_SECONDS - elapsed)
            return None
        if response.status_code >= 400:
            # Keep the coordinator's stable error code in the exception: a bare
            # "park failed" cannot distinguish capacity, a dead pull store and
            # a rejected signature, and that ambiguity hid a recovery bug.
            raise httpx.HTTPStatusError(
                f"park rejected with {response.status_code}: {response.text[:200]}",
                request=response.request,
                response=response,
            )
        body = response.json()
        if not isinstance(body.get("job_id"), str) or not isinstance(
            body.get("claim_id"), str
        ):
            raise TypeError("park response is missing job_id or claim_id")
        return body

    async def _ack_start(
        self, client: httpx.AsyncClient, job_id: str, claim_id: str
    ) -> None:
        deadline = self._clock() + self.start_ack_timeout_seconds
        attempt = 0
        while True:
            _, envelope = self._headers(job_id, claim_id)
            try:
                acked = await client.post(
                    f"{self.coordinator_url}/api/ai/v1/jobs/{job_id}/pull-start",
                    json=envelope,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
            except httpx.TransportError as exc:
                now = self._clock()
                if now >= deadline:
                    raise
                delay = min(self.backoff_base * (2**attempt), 2.0)
                delay = min(delay, max(0.0, deadline - now))
                attempt = min(attempt + 1, 16)
                logger.warning(
                    "pull-start for %s failed (%s: %s); retry in %.2fs",
                    job_id,
                    type(exc).__name__,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            if acked.status_code < 400:
                return
            retryable = acked.status_code in (408, 429) or acked.status_code >= 500
            if not retryable:
                acked.raise_for_status()
                return
            now = self._clock()
            if now >= deadline:
                acked.raise_for_status()
                return
            delay = min(self.backoff_base * (2**attempt), 2.0)
            delay = min(delay, max(0.0, deadline - now))
            attempt = min(attempt + 1, 16)
            logger.warning(
                "pull-start for %s answered %s; retry in %.2fs",
                job_id,
                acked.status_code,
                delay,
            )
            await asyncio.sleep(delay)

    async def handle(self, client: httpx.AsyncClient, job: dict[str, Any]) -> None:
        job_id = str(job["job_id"])
        claim_id = str(job["claim_id"])
        await self._ack_start(client, job_id, claim_id)
        try:
            await self.upload(client, job_id, claim_id, job.get("sealed") or {})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failures += 1
            logger.warning(
                "pull job %s failed: %s: %s",
                job_id,
                type(exc).__name__,
                exc,
            )
            try:
                await self.report_failure(client, job_id, claim_id)
            except Exception as report_exc:
                # Redis may be the thing that failed. The coordinator will fail
                # the job on its own idle timer; the worker must keep parking
                # instead of dying with the outage.
                logger.warning(
                    "pull fail report for %s failed: %s",
                    job_id,
                    type(report_exc).__name__,
                )
            return
        self.jobs += 1

    async def upload(
        self,
        client: httpx.AsyncClient,
        job_id: str,
        claim_id: str,
        sealed: dict[str, Any],
    ) -> None:
        headers, _envelope = self._headers(job_id, claim_id)
        headers.pop("Content-Type", None)
        frames = self.agent.stream_frames(sealed)
        async with client.stream(
            "POST",
            f"{self.coordinator_url}/api/ai/v1/jobs/{job_id}/pull-frames",
            content=frames,
            headers=headers,
        ) as response:
            body = await response.aread()
            if response.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"upload rejected with {response.status_code}: "
                    f"{body[:200].decode('utf-8', 'replace')}",
                    request=response.request,
                    response=response,
                )

    async def report_failure(
        self, client: httpx.AsyncClient, job_id: str, claim_id: str
    ) -> None:
        envelope, _signature = self._proof(job_id, claim_id)
        try:
            await client.post(
                f"{self.coordinator_url}/api/ai/v1/jobs/{job_id}/pull-fail",
                json=envelope,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
        except Exception:
            # The start watchdog still fails the job; a lost failure report is
            # not a lost job.
            logger.warning("could not report failure for pull job %s", job_id)


__all__ = ["PullWorker", "canonical_json"]
