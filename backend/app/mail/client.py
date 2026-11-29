"""HTTP client for a self-hosted Posta instance.

Only two calls exist on purpose:

* ``POST /api/v1/emails/send`` — the outbound API (Bearer API key, workspace
  implied by the key, per Posta's docs).
* ``GET /healthz`` — the container health endpoint the compose file probes.

Keeping the surface this small means a Posta upgrade cannot break TorrentCDN in
some deep way, and swapping providers later is one class.
"""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

import httpx

from .metrics import METRICS
from .security import redact_secrets, sanitize_error_detail
from .types import MailDeliveryError

logger = logging.getLogger(__name__)

SEND_PATH = "/api/v1/emails/send"
HEALTH_PATH = "/healthz"

# Bounds applied when configuration gives us nothing usable. Both are finite by
# construction — there is no code path here that can wait forever.
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_READ_TIMEOUT_SECONDS = 10.0


def _positive(value: object, fallback: float) -> float:
    """Clamp to a usable positive number of seconds.

    A zero/negative/None value must never mean "no timeout": that is exactly
    the failure mode this exists to prevent, so it silently becomes the safe
    default instead.
    """
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    return seconds if seconds > 0 else fallback


class PostaClient:
    """Async Posta API client.

    Retries are bounded and only applied to failures that can succeed on a
    second attempt (connection errors, timeouts, 429, 5xx). A 4xx is a payload
    or credential problem and is raised immediately — retrying it would just
    multiply the failure.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        workspace_id: str = "",
        timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS,
        connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        request_deadline_seconds: float | None = None,
        max_attempts: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("Posta base URL is required")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.workspace_id = workspace_id
        self.timeout_seconds = _positive(timeout_seconds, DEFAULT_READ_TIMEOUT_SECONDS)
        self.connect_timeout_seconds = _positive(
            connect_timeout_seconds, DEFAULT_CONNECT_TIMEOUT_SECONDS
        )
        # One attempt may not outlive connect + read. Derived when unset, so it
        # is always finite even if someone configures only one of the two.
        self.request_deadline_seconds = _positive(
            request_deadline_seconds,
            self.connect_timeout_seconds + self.timeout_seconds,
        )
        self.max_attempts = max(1, max_attempts)
        self._transport = transport

    def _timeout(self) -> httpx.Timeout:
        """Per-phase bounds. Explicit, not a single float.

        ``connect`` is the one that matters here: a SYN to a black-holed Posta
        would otherwise hang until the OS gives up, which is minutes, not
        seconds. ``pool`` matches it so waiting for a connection slot cannot
        become the new unbounded wait.
        """
        return httpx.Timeout(
            connect=self.connect_timeout_seconds,
            read=self.timeout_seconds,
            write=self.timeout_seconds,
            pool=self.connect_timeout_seconds,
        )

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            # Identifies our traffic in Posta's request logs.
            "User-Agent": "torrentcdn-mail/1.0",
        }
        # A workspace-scoped API key already implies the workspace; the header
        # is only meaningful for JWT/management calls, so send it when set.
        if self.workspace_id:
            headers["X-Posta-Workspace-Id"] = self.workspace_id
        return headers

    async def _request(self, method: str, path: str, *, json: dict[str, Any] | None = None) -> httpx.Response:
        url = f"{self.base_url}{path}"
        last_error: Exception | None = None

        for attempt in range(1, self.max_attempts + 1):
            try:
                # The outer deadline covers the whole attempt, including a TLS
                # handshake and any redirect: httpx's per-phase timeouts do not
                # bound the sum, and this makes "one attempt takes at most N
                # seconds" true rather than approximately true.
                async with asyncio.timeout(self.request_deadline_seconds):
                    async with httpx.AsyncClient(
                        timeout=self._timeout(), transport=self._transport
                    ) as client:
                        response = await client.request(
                            method, url, headers=self._headers(), json=json
                        )
            except (TimeoutError, httpx.TimeoutException, httpx.TransportError) as e:
                last_error = e
                # Logged with hostnames (restricted audience) but never with a
                # credential; what escapes this method is sanitised below.
                logger.warning(
                    "Posta %s %s attempt %s/%s failed: %s",
                    method, path, attempt, self.max_attempts, redact_secrets(str(e))[:300],
                )
                if attempt >= self.max_attempts:
                    raise MailDeliveryError(
                        "Posta unreachable after "
                        f"{attempt} attempt(s): {sanitize_error_detail(str(e) or type(e).__name__)}",
                        retryable=True,
                    ) from e
                METRICS.incr("send_retried")
                await self._sleep(attempt)
                continue

            if response.status_code == 429 or response.status_code >= 500:
                if attempt >= self.max_attempts:
                    raise MailDeliveryError(
                        f"Posta returned {response.status_code} after {attempt} attempt(s)",
                        retryable=True,
                        status_code=response.status_code,
                    )
                METRICS.incr("send_retried")
                logger.warning(
                    "Posta %s %s → %s, retrying (attempt %s/%s)",
                    method, path, response.status_code, attempt, self.max_attempts,
                )
                await self._sleep(attempt, response=response)
                continue

            if response.status_code >= 400:
                # Do not echo the response body wholesale: it can contain the
                # rejected address. Status + a trimmed detail is enough.
                detail = sanitize_error_detail(response.text, limit=200)
                raise MailDeliveryError(
                    f"Posta rejected the request ({response.status_code}): {detail}",
                    retryable=False,
                    status_code=response.status_code,
                )
            return response

        # Unreachable in practice; keeps mypy honest about the loop.
        raise MailDeliveryError(f"Posta request failed: {last_error}", retryable=True)

    @staticmethod
    async def _sleep(attempt: int, response: httpx.Response | None = None) -> None:
        """Exponential backoff with jitter, honouring Retry-After when present."""
        delay = min(2.0**attempt * 0.25, 5.0)
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = min(max(float(retry_after), 0.0), 30.0)
                except ValueError:
                    pass
        await asyncio.sleep(delay + random.uniform(0, 0.1))

    async def send(
        self,
        *,
        from_address: str,
        to: tuple[str, ...],
        subject: str,
        html: str,
        text: str | None = None,
        reply_to: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[str | None, str | None]:
        """Queue one email. Returns (message_id, status)."""
        payload: dict[str, Any] = {
            "from": from_address,
            "to": list(to),
            "subject": subject,
            "html": html,
        }
        if text:
            payload["text"] = text
        if reply_to:
            payload["reply_to"] = reply_to
        if headers:
            payload["headers"] = headers

        response = await self._request("POST", SEND_PATH, json=payload)
        try:
            body = response.json()
        except ValueError:
            # A 2xx with a non-JSON body still means "accepted"; Posta queues
            # asynchronously, so losing the id is not worth failing the send.
            logger.warning("Posta send returned a non-JSON body")
            return None, "queued"

        # Posta returns {"id", "status"} directly; management endpoints wrap in
        # {"success": true, "data": {...}}. Accept both shapes.
        data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
        if not isinstance(data, dict):
            return None, "queued"
        message_id = data.get("id") or data.get("message_id")
        status = data.get("status") or ("queued" if message_id else None)
        return (str(message_id) if message_id else None), (str(status) if status else None)

    async def health(self) -> tuple[bool, str]:
        """Probe Posta's health endpoint. Never raises."""
        try:
            response = await self._request("GET", HEALTH_PATH)
            return True, f"http {response.status_code}"
        except MailDeliveryError as e:
            return False, str(e)
        except Exception as e:  # pragma: no cover - defensive
            return False, sanitize_error_detail(f"{type(e).__name__}: {e}", limit=160)
