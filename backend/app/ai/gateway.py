"""OpenAI-compatible gateway (Section C item 1, ``gateway mode``).

Two ways to reach a worker exist, and they are not equivalent:

* **SDK mode** (`tcdn_ai_sdk`): the client derives a per-request X25519 key with
  the worker and encrypts the prompt itself. The coordinator never sees prompt
  content. Required for the confidential tier.
* **Gateway mode** (this module): an unmodified OpenAI client posts plaintext to
  the coordinator, which opens the *same* encrypted session to the worker and
  relays decrypted tokens back. The coordinator therefore **sees the prompt and
  the completion in transit**. It never logs, stores, or persists them, and the
  tier is always the standard tier (``confidentiality: "none"``).

Honesty rules for this module:

* every response carries ``tcdn.mode = "gateway"`` and
  ``tcdn.prompt_visibility = "gateway"`` plus the standard-tier notice, so a
  caller cannot mistake gateway mode for end-to-end encryption;
* unsupported OpenAI parameters are rejected with an OpenAI-shaped error rather
  than silently ignored;
* no prompt, completion, or API key is ever logged here (canary tests in
  ``tests/test_ai_openai_compat.py``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from tcdn_ai_sdk.protocol import (
    FINAL_FRAME,
    TOKEN_FRAME,
    canonical_json,
    decode_frames,
    request_aad,
    session_context,
    stream_aad,
)

from ..database import spawn_background
from . import crypto
from .chat_templates import render_chat
from .clock import now_unix
from .config import AISettings
from .errors import ConflictError, UnavailableError, ValidationError
from .models import (
    Confidentiality,
    GatewayMeasurement,
    PlacementRequest,
    SignedEnvelope,
)
from .service import AuthContext, Coordinator
from .tokenizer_profiles import TokenProfile, select_profile

logger = logging.getLogger(__name__)

#: How long the verification task waits for the primary receipt before giving
#: up on escalating a disagreement. Bounded on purpose: it holds one request's
#: plaintext, and a worker that never reports must not pin it. Tests set this
#: directly.
VERIFICATION_PRIMARY_WAIT_SECONDS = 10.0

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

#: OpenAI parameters this endpoint deliberately does not implement yet
#: (Section C item 11). Rejecting them is required: an OpenAI client that sends
#: ``tools`` must not silently receive a tool-less completion.
UNSUPPORTED_PARAMS = {
    "tools": "tool calling is not enabled on this deployment",
    "tool_choice": "tool calling is not enabled on this deployment",
    "response_format": "JSON mode is not enabled on this deployment",
    "logprobs": "logprobs are not exposed by this deployment",
    "top_logprobs": "logprobs are not exposed by this deployment",
    "presence_penalty": "sampling penalties are not supported",
    "frequency_penalty": "sampling penalties are not supported",
    "logit_bias": "logit_bias is not supported",
    "seed": "seed is not supported (determinism is not guaranteed)",
    "modalities": "only text output is supported",
    "audio": "audio output is not supported",
    "parallel_tool_calls": "tool calling is not enabled on this deployment",
    "service_tier": "service tiers are not supported",
    "metadata": "request metadata is not stored",
    "store": "storage of completions is not supported",
    "confidential": (
        "gateway mode is standard tier only; use the TCDN-AI SDK for confidential jobs"
    ),
}

ALLOWED_PARAMS = {
    "model",
    "messages",
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "stream",
    "stream_options",
    "n",
    # Accepted for drop-in compatibility and then discarded: a stable end-user
    # identifier is personal data we have no use for (data minimisation).
    "user",
}

MAX_STOP_SEQUENCES = 4
MAX_STOP_CHARS = 128


@dataclass(frozen=True)
class ChatRequest:
    model: str
    messages: list[dict[str, str]]
    max_tokens: int
    temperature: float
    top_p: float
    stop: list[str]
    stream: bool
    include_usage: bool

    @property
    def prompt_text(self) -> str:
        return "".join(message["content"] for message in self.messages)


def estimate_tokens(text: str) -> int:
    """Same conservative estimate the SDK uses (the worker/receipt is authoritative)."""
    return max(1, len(text) // 4) if text else 0


def _invalid(
    message: str, *, param: str | None, code: str = "invalid_request"
) -> ValidationError:
    details: dict[str, Any] = {}
    if param:
        details["param"] = param
    return ValidationError(message, code=code, details=details or None)


def _check_messages(messages: Any, settings: AISettings) -> list[dict[str, str]]:
    if not isinstance(messages, list) or not messages:
        raise _invalid("messages must be a non-empty array", param="messages")
    if len(messages) > settings.max_messages:
        raise _invalid(
            f"at most {settings.max_messages} messages are allowed", param="messages"
        )
    normalized: list[dict[str, str]] = []
    total_chars = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise _invalid(
                f"messages[{index}] must be an object", param=f"messages[{index}]"
            )
        role = message.get("role")
        if role not in {"system", "user", "assistant"}:
            raise _invalid(
                f"messages[{index}].role must be system, user or assistant",
                param=f"messages[{index}].role",
            )
        content = message.get("content")
        if not isinstance(content, str):
            raise _invalid(
                f"messages[{index}].content must be a string "
                "(multimodal content parts are not supported)",
                param=f"messages[{index}].content",
            )
        total_chars += len(content)
        normalized.append({"role": str(role), "content": content})
    if total_chars > settings.max_prompt_chars:
        raise _invalid(
            f"prompt exceeds {settings.max_prompt_chars} characters", param="messages"
        )
    return normalized


def _check_stop(stop: Any) -> list[str]:
    if stop is None:
        return []
    if isinstance(stop, str):
        stop = [stop]
    if not isinstance(stop, list) or len(stop) > MAX_STOP_SEQUENCES:
        raise _invalid(
            f"stop must be a string or an array of at most {MAX_STOP_SEQUENCES} strings",
            param="stop",
        )
    for value in stop:
        if not isinstance(value, str) or len(value) > MAX_STOP_CHARS:
            raise _invalid(
                f"each stop sequence must be a string of at most {MAX_STOP_CHARS} characters",
                param="stop",
            )
    return list(stop)


def parse_chat_request(body: Any, settings: AISettings) -> ChatRequest:
    """Validate an OpenAI chat request, rejecting everything unsupported.

    Kept hand-written (rather than a permissive pydantic model) so the rejection
    can name the offending ``param`` in OpenAI's error shape and so no unknown
    security-relevant field can ever be silently dropped.
    """
    if not isinstance(body, dict):
        raise _invalid("request body must be a JSON object", param=None)

    for key, reason in UNSUPPORTED_PARAMS.items():
        if body.get(key) is not None:
            raise _invalid(
                f"{key} is not supported: {reason}",
                param=key,
                code="unsupported_parameter",
            )
    unknown = sorted(set(body) - ALLOWED_PARAMS)
    if unknown:
        raise _invalid(
            f"unknown parameter(s): {', '.join(unknown)}",
            param=unknown[0],
            code="unsupported_parameter",
        )

    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise _invalid("model is required", param="model")
    # A name outside the allowlist is refused here, not left to the placement
    # model: that raises pydantic's ValidationError, which is not an AIError, so
    # the request used to answer 500 for input no client should be able to send.
    from .models import MODEL_NAME_RE

    if not MODEL_NAME_RE.match(model):
        raise _invalid(
            "model name must match the allowlist pattern",
            param="model",
            code="invalid_model",
        )

    messages = _check_messages(body.get("messages"), settings)

    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise _invalid("stream must be a boolean", param="stream")

    stream_options = body.get("stream_options")
    include_usage = False
    if stream_options is not None:
        if not isinstance(stream_options, dict):
            raise _invalid("stream_options must be an object", param="stream_options")
        unknown_options = sorted(set(stream_options) - {"include_usage"})
        if unknown_options:
            raise _invalid(
                f"unknown stream option(s): {', '.join(unknown_options)}",
                param="stream_options",
                code="unsupported_parameter",
            )
        include_usage = bool(stream_options.get("include_usage", False))
        if not stream and include_usage:
            # OpenAI ignores stream_options without stream; accepting it silently
            # would be the kind of quiet divergence this repo forbids.
            raise _invalid(
                "stream_options.include_usage requires stream=true",
                param="stream_options",
            )

    n = body.get("n")
    if n is not None and n != 1:
        raise _invalid("only n=1 is supported", param="n", code="unsupported_parameter")

    max_tokens = body.get("max_tokens")
    if max_tokens is None:
        max_tokens = body.get("max_completion_tokens")
    if max_tokens is None:
        max_tokens = 512
    if (
        isinstance(max_tokens, bool)
        or not isinstance(max_tokens, int)
        or max_tokens < 1
    ):
        raise _invalid("max_tokens must be a positive integer", param="max_tokens")
    if max_tokens > settings.max_tokens_per_request:
        raise _invalid(
            f"max_tokens exceeds the limit of {settings.max_tokens_per_request}",
            param="max_tokens",
            code="token_limit_exceeded",
        )

    temperature = body.get("temperature")
    if temperature is None:
        temperature = 1.0
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
        raise _invalid("temperature must be a number", param="temperature")
    if not 0 <= float(temperature) <= 2:
        raise _invalid("temperature must be between 0 and 2", param="temperature")

    top_p = body.get("top_p")
    if top_p is None:
        top_p = 1.0
    if isinstance(top_p, bool) or not isinstance(top_p, (int, float)):
        raise _invalid("top_p must be a number", param="top_p")
    if not 0 < float(top_p) <= 1:
        raise _invalid("top_p must be greater than 0 and at most 1", param="top_p")

    user = body.get("user")
    if user is not None and not isinstance(user, str):
        raise _invalid("user must be a string", param="user")

    return ChatRequest(
        model=model,
        messages=messages,
        max_tokens=int(max_tokens),
        temperature=float(temperature),
        top_p=float(top_p),
        stop=_check_stop(body.get("stop")),
        stream=stream,
        include_usage=include_usage,
    )


# ── worker transport ────────────────────────────────────────────────────────

WorkerTransport = Callable[[str, dict[str, Any]], AsyncIterator[bytes]]


async def http_worker_transport(
    endpoint: str, payload: dict[str, Any]
) -> AsyncIterator[bytes]:
    """POST an encrypted job to a worker over TLS 1.3 and yield raw frames."""
    url = endpoint.rstrip("/") + "/v1/jobs"
    parsed = urlparse(url)
    secure = parsed.scheme == "https"
    if not secure and parsed.hostname not in LOOPBACK_HOSTS:
        # Same rule as the SDK: plaintext is tolerated only for a loopback
        # development worker. A remote worker over HTTP would expose ciphertext
        # and metadata, and would let a network attacker swap frames.
        raise UnavailableError(
            "worker endpoint must use https (except loopback)",
            code="insecure_worker_endpoint",
        )

    if secure:
        # Reuse the SDK's TLS 1.3-only context so there is exactly one transport
        # security policy in the repo (no drift between client and gateway).
        from tcdn_ai_sdk._crypto import tls_context

        verify: Any = tls_context()
    else:
        verify = True

    timeout = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)
    async with httpx.AsyncClient(
        timeout=timeout, verify=verify, follow_redirects=False, trust_env=False
    ) as client:
        try:
            async with client.stream("POST", url, json=payload) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise UnavailableError(
                        f"worker rejected the job with HTTP {response.status_code}",
                        code="worker_rejected_job",
                    )
                async for chunk in response.aiter_bytes():
                    if chunk:
                        yield chunk
        except httpx.HTTPError as exc:
            raise UnavailableError(
                f"worker connection failed: {type(exc).__name__}",
                code="worker_unreachable",
            ) from exc


# ── gateway ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ShadowPrompt:
    """The canonical prompt count, recorded beside the billing numbers.

    Present only when a verified profile resolved for the model. It never
    replaces ``estimate_tokens`` in the placement request, the hold or the
    settlement: this phase measures, it does not bill.
    """

    profile: TokenProfile
    tokens: int
    delta: int


@dataclass
class TokenTally:
    """The gateway's own count of the completion frames it delivered.

    Incremented by the wrapper installed in ``open`` as the route drains the
    stream, so the count exists even when the customer never finishes reading:
    the gateway served those tokens and must be able to say how many.
    """

    frames: int = 0

    def add(self, kind: str) -> None:
        if kind == "token":
            self.frames += 1


@dataclass
class GatewayStream:
    job_id: str
    model: str
    tcdn: dict[str, Any]
    # AsyncGenerator, not AsyncIterator: the route pulls one frame before
    # committing to a 200 and closes the stream with ``aclose()``.
    events: AsyncGenerator[tuple[str, Any], None]
    #: A collected redundant-execution assignment (checklist 6.1), if this job
    #: was sampled and a second node was available. The gateway owns dispatch
    #: because it is the only party holding the plaintext.
    pending_verification: dict[str, Any] | None = None
    #: Background task that runs the verification and submits its receipt.
    #: Exposed so tests (and a graceful shutdown) can await it.
    verification_task: asyncio.Task | None = None
    #: Gateway's own count of the request prompt (it holds that plaintext), kept
    #: for the billing measurement — never read off the worker's receipt.
    prompt_tokens: int = 0
    #: Gateway's own count of the completion frames it delivered.
    tally: TokenTally = field(default_factory=TokenTally)
    #: F1-e: set when a stalled customer's stream is abandoned. Frames already
    #: pulled from the worker are not billable to the customer, so the abandon
    #: measurement uses this snapshot rather than the live tally, which a
    #: background drain keeps advancing.
    frames_at_abandon: int | None = None
    #: F1-e: the task draining the rest of the worker's frames after the
    #: customer stopped reading. Its existence transfers ownership of
    #: ``events`` away from the response generator.
    drain_task: asyncio.Task | None = None
    #: Canonical prompt measurement for this job, when a profile resolved.
    shadow_prompt: ShadowPrompt | None = None


@dataclass
class GatewayResult:
    job_id: str
    model: str
    text: str
    tcdn: dict[str, Any]
    prompt_tokens: int
    completion_tokens: int
    finish_reason: str = "stop"

    @property
    def usage(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
        }


class Gateway:
    """Coordinator-side OpenAI relay. Sees prompts in transit; never stores them."""

    def __init__(
        self,
        coordinator: Coordinator,
        *,
        transport: WorkerTransport | None = None,
        clock: Callable[[], float] = now_unix,
    ) -> None:
        self.coordinator = coordinator
        self.settings = coordinator.settings
        self._transport = transport or http_worker_transport
        self._clock = clock

    # ── placement + session ────────────────────────────────────────────────

    async def open(self, auth: AuthContext, request: ChatRequest) -> GatewayStream:
        # Count *before* placement, so an over-context prompt is refused before a
        # hold exists (T2's DoS bound) and so a counting failure can never be
        # confused with a placement that already happened.
        shadow_prompt = await self._measure_prompt(request)
        prompt_estimate = estimate_tokens(request.prompt_text)
        placement = await self.coordinator.place(
            auth,
            PlacementRequest(
                model=request.model,
                max_tokens=request.max_tokens,
                stream=request.stream,
                confidential=False,
                prompt_tokens_estimate=prompt_estimate,
            ),
            # The gateway can dispatch a pull job through the parked-request
            # path (C3); a direct/SDK placement cannot, so the scheduler must
            # know which one this is.
            via_gateway=True,
            # Only an exact-reproduction request can be verified: the second
            # run must be able to produce the same bytes. ``seed`` is refused by
            # the gateway, so temperature 0 is the only marker a caller can set.
            sampling_deterministic=request.temperature == 0.0,
        )

        # Everything between placement and the first byte sent to the worker can
        # still fail — most importantly a ticket-store outage, which is what
        # verification touches. The request is answered with an error, so the
        # hold and the job row must be cleaned up here rather than left for the
        # 900 s sweep (R2c). No replay claim here — the worker owns single-use
        # enforcement — but the store can still be unreachable for a keyring
        # lookup or a future claim, and the cleanup path is the same.
        try:
            # Verify our own ticket before using it: a bug or tampering in the
            # placement path must not turn into a request sent to an unverified
            # worker.
            ticket = self.coordinator.tickets.verify(
                placement.ticket,
                expected_job_id=placement.job_id,
                claim_replay=False,
                now=int(self._clock()),
            )
            if not crypto.constant_time_eq(
                ticket.worker_public_key, placement.worker_public_key
            ):
                raise ValidationError(
                    "placement ticket does not match the returned worker key",
                    code="ticket_worker_mismatch",
                )
            if ticket.confidentiality is not Confidentiality.NONE:
                # Belt and braces: gateway mode may never carry a confidential
                # job.
                raise ValidationError(
                    "gateway mode is standard tier only; use the TCDN-AI SDK for "
                    "confidential jobs",
                    code="confidential_requires_sdk",
                )
            # A pull node publishes no endpoint by design: the coordinator
            # reaches it through Redis (C4/F2), so only a push node needs one.
            node = await self.coordinator.store.get_node(ticket.node_id)
            pull_routed = node is not None and node.transport == "pull"
            if not pull_routed and not placement.worker_endpoint:
                raise UnavailableError(
                    "the assigned worker published no endpoint",
                    code="no_worker_endpoint",
                )
        except BaseException as exc:
            await self._abandon_pre_dispatch(
                placement.job_id, getattr(exc, "code", type(exc).__name__)
            )
            raise

        if shadow_prompt is not None:
            await self._record_shadow_prompt(placement.job_id, shadow_prompt)

        ticket_digest = crypto.sha256_hex(canonical_json(placement.ticket))
        ephemeral = crypto.generate_x25519()
        salt = os.urandom(32)
        shared = crypto.x25519_shared_secret(
            ephemeral["private_key"], ticket.worker_public_key
        )
        c2w, w2c = crypto.derive_session_keys(
            shared, salt=salt, context=session_context(placement.job_id)
        )

        request_plaintext = canonical_json(
            {
                "model": request.model,
                "messages": request.messages,
                "max_tokens": request.max_tokens,
                "temperature": request.temperature,
                "top_p": request.top_p,
                "stop": request.stop,
                "stream": request.stream,
            }
        )
        ciphertext = crypto.aead_encrypt(
            c2w, request_plaintext, request_aad(placement.job_id, ticket_digest)
        )
        worker_payload = {
            "job_id": placement.job_id,
            "ticket": placement.ticket,
            "client_public_key": ephemeral["public_key"],
            "salt": crypto.b64e(salt),
            "ciphertext": crypto.b64e(ciphertext),
        }

        tcdn = {
            "job_id": placement.job_id,
            "node_id": ticket.node_id,
            "tier": ticket.tier,
            "confidentiality": placement.confidentiality.value,
            "confidentiality_notice": placement.confidentiality_notice,
            "mode": "gateway",
            "prompt_visibility": "gateway",
            "coordinator_key_id": placement.coordinator_key_id,
        }
        # The dispatch marker goes on before any byte can reach the worker
        # (K2): once set, abandon_placement refuses, so a failure after this
        # point is the sweep's job, not the retry cleanup's. A pull handoff sets
        # it inside ``claim_pull_job``, before the sealed payload is enqueued.
        if pull_routed:
            try:
                claimed = await self.coordinator.claim_pull_job(
                    ticket.node_id, placement.job_id, worker_payload
                )
            except BaseException as exc:
                await self._abandon_pre_dispatch(
                    placement.job_id, getattr(exc, "code", type(exc).__name__)
                )
                raise
            if not claimed:
                await self._abandon_pre_dispatch(placement.job_id, "pull_claim_missed")
                raise UnavailableError(
                    "the parked worker could not be handed this job",
                    code="pull_handoff_failed",
                    details={"retry_after": 2},
                )
        elif not await self.coordinator.mark_dispatched(placement.job_id):
            raise ConflictError(
                "this job was already dispatched", code="job_already_dispatched"
            )

        tally = TokenTally()
        cap = self._output_cap(request.max_tokens)
        if pull_routed:
            events = self._counted(
                self._pull_events(placement.job_id, w2c), tally, cap_bytes=cap
            )
        else:
            events = self._counted(
                self._decrypt_frames(
                    placement.worker_endpoint,
                    worker_payload,
                    job_id=placement.job_id,
                    w2c=w2c,
                ),
                tally,
                cap_bytes=cap,
            )
        pending = await self._collect_verification(
            placement.job_id, request, request_plaintext
        )
        return GatewayStream(
            job_id=placement.job_id,
            model=request.model,
            tcdn=tcdn,
            events=events,
            pending_verification=pending,
            prompt_tokens=prompt_estimate,
            tally=tally,
            shadow_prompt=shadow_prompt,
        )

    def _output_cap(self, max_tokens: int) -> int:
        """The most decoded output one job may relay, in bytes (C5/L3).

        Two bounds, whichever is smaller: the deployment ceiling, and what this
        request's own ``max_tokens`` could possibly decode to. The second keeps
        a short request from buffering the deployment ceiling; the first keeps a
        long one from buffering gigabytes.
        """
        hard = int(self.settings.gateway_output_cap_bytes)
        derived = int(max_tokens) * int(self.settings.gateway_output_bytes_per_token)
        return max(1024, min(hard, derived))

    async def _counted(
        self,
        events: AsyncGenerator[tuple[str, Any], None],
        tally: TokenTally,
        *,
        cap_bytes: int,
    ) -> AsyncGenerator[tuple[str, Any], None]:
        """Pass frames through while counting and bounding what they deliver.

        The protocol caps one frame, never the stream. Without a total, a
        worker that never sends its receipt can make the gateway hold an
        unbounded completion in memory for a request that asked for 8 tokens —
        the client pays for the mistake, the coordinator pays for the memory.
        Exceeding the cap is a stable code and the same failure semantics as a
        truncated stream: the job is already dispatched, so the sweep owns the
        hold and nothing is billed (there is no receipt to bill from).
        """
        delivered = 0
        try:
            async for kind, value in events:
                if kind == "token":
                    delivered += len(str(value).encode("utf-8"))
                    if delivered > cap_bytes:
                        raise UnavailableError(
                            "worker output exceeds this deployment's decoded-output "
                            f"cap ({cap_bytes} bytes)",
                            code="worker_output_too_large",
                        )
                tally.add(kind)
                yield kind, value
        finally:
            # Closing the wrapper (client disconnect) must close the transport
            # underneath: for a pull job that is what deletes the Redis stream.
            await events.aclose()

    # ── redundant execution (checklist 6.1) ────────────────────────────────

    async def _collect_verification(
        self, job_id: str, request: ChatRequest, request_plaintext: bytes
    ) -> dict[str, Any] | None:
        """Fetch a verification assignment worth dispatching.

        The second run is a normal encrypted job for a different operator: it
        has its own job id and its own placement ticket, and reuses the same
        request plaintext. The plaintext is kept on the pending record rather
        than encrypted here, because a disagreement needs a *third* run later
        and that run encrypts exactly the same thing. Any failure here is logged
        and dropped — a sampled verification must never fail the customer's
        completion.
        """
        try:
            assignment = await self.coordinator.verification_assignment(job_id)
            if not assignment:
                return None
        except Exception:
            logger.warning(
                "verification assignment for %s could not be fetched", job_id
            )
            await self.coordinator.fail_verification(job_id, "assignment_fetch_failed")
            return None
        return {
            "job_id": job_id,
            "assignment": assignment,
            "plaintext": request_plaintext,
        }

    def _verification_payload(
        self, assignment: dict[str, Any], request_plaintext: bytes
    ) -> tuple[dict[str, Any], bytes]:
        """Seal the request for a verification run, exactly as for a job.

        Nothing identifies the run as a verification: the session context, the
        AAD and the job id all look like any customer job's, so a node cannot
        tell from what it receives that it is checking someone.
        """
        verification_job_id = assignment["verification_job_id"]
        ticket = self.coordinator.tickets.verify(
            assignment["ticket"],
            expected_job_id=verification_job_id,
            expected_node_id=assignment["node_id"],
            claim_replay=False,
            now=int(self._clock()),
        )
        ticket_digest = crypto.sha256_hex(canonical_json(assignment["ticket"]))
        ephemeral = crypto.generate_x25519()
        salt = os.urandom(32)
        shared = crypto.x25519_shared_secret(
            ephemeral["private_key"], ticket.worker_public_key
        )
        c2w, w2c = crypto.derive_session_keys(
            shared,
            salt=salt,
            context=session_context(verification_job_id),
        )
        ciphertext = crypto.aead_encrypt(
            c2w,
            request_plaintext,
            request_aad(verification_job_id, ticket_digest),
        )
        payload = {
            "job_id": verification_job_id,
            "ticket": assignment["ticket"],
            "client_public_key": ephemeral["public_key"],
            "salt": crypto.b64e(salt),
            "ciphertext": crypto.b64e(ciphertext),
        }
        return payload, w2c

    async def _verification_frames(
        self,
        assignment: dict[str, Any],
        payload: dict[str, Any],
        w2c: bytes,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """The verification run's frames, over whichever transport it uses.

        Yields only the final-frame receipt. Token frames are decrypted to keep
        the AEAD sequence in step; the plaintext is discarded and never logged,
        because the second completion is not the customer's answer.
        """
        verification_job_id = assignment["verification_job_id"]
        if assignment.get("transport") == "pull":
            if not await self.coordinator.claim_pull_job(
                assignment["node_id"],
                verification_job_id,
                payload,
                verification=True,
            ):
                raise UnavailableError(
                    "the parked verification node could not be handed this job",
                    code="pull_handoff_failed",
                )
            async for receipt in self._verification_pull_frames(
                verification_job_id, w2c
            ):
                yield receipt
            return
        buffer = b""
        sequence = 0
        async for chunk in self._transport(assignment["endpoint"], payload):
            buffer += chunk
            frames, buffer = decode_frames(buffer)
            for frame in frames:
                if frame.kind == TOKEN_FRAME:
                    crypto.aead_decrypt(
                        w2c,
                        frame.body,
                        stream_aad(verification_job_id, sequence),
                    )
                    sequence += 1
                elif frame.kind == FINAL_FRAME:
                    yield json.loads(frame.body.decode("utf-8"))
                    return

    async def _verification_pull_frames(
        self, verification_job_id: str, w2c: bytes
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Read a verification run's frames from the pull store.

        Same envelope, same stream, same idle semantics as a customer job; the
        stream is deleted on the way out either way.
        """
        frames_store = self.coordinator.pull_frames
        if frames_store is None:
            raise UnavailableError(
                "pull frame transport is not configured",
                code="pull_store_unavailable",
            )
        idle = float(self.settings.pull_gateway_idle_timeout_seconds)
        # A stream that never delivered a frame has not stalled: the worker has
        # only just been handed the run, and its *start window* is the bound that
        # applies. A 1 s idle fired before a burst of workers acked, the run was
        # marked ``dispatch_failed``, and the worker's valid start was then
        # refused as an unknown job (C10/X4: 2 of 50-canary bursts under load).
        # Capped so a worker that is gone for good still fails the run promptly.
        start_window = min(
            max(idle, float(self.settings.pull_start_timeout_seconds)), 5.0
        )
        poll = float(self.settings.pull_frame_poll_seconds)
        last_id = "0-0"
        buffer = b""
        sequence = 0
        last_progress = time.monotonic()
        received = False
        try:
            while True:
                entries = await frames_store.read(verification_job_id, last_id)
                now = time.monotonic()
                if not entries:
                    await asyncio.sleep(poll)
                if entries:
                    received = True
                    last_progress = now
                    for entry_id, raw in entries:
                        last_id = entry_id
                        buffer += raw
                        decoded, buffer = decode_frames(buffer)
                        for frame in decoded:
                            if frame.kind == TOKEN_FRAME:
                                crypto.aead_decrypt(
                                    w2c,
                                    frame.body,
                                    stream_aad(verification_job_id, sequence),
                                )
                                sequence += 1
                            elif frame.kind == FINAL_FRAME:
                                yield json.loads(frame.body.decode("utf-8"))
                                return
                elif now - last_progress >= (idle if received else start_window):
                    raise UnavailableError(
                        "verification frame stream went idle",
                        code="worker_stream_incomplete",
                    )
        finally:
            await frames_store.delete(verification_job_id)

    async def run_verification(self, pending: dict[str, Any]) -> None:
        """Run the verification, collect each receipt and report it.

        A disagreement returns the *third* assignment from the coordinator, so
        this loop is what makes escalation work: the same gateway task still
        holds the plaintext and dispatches the tie-breaker over the transport
        its node uses. Only final frames matter, and nothing here is ever billed
        or forwarded to the customer.
        """
        job_id = pending["job_id"]
        assignment = pending.get("assignment")
        plaintext = pending["plaintext"]
        while assignment is not None:
            try:
                payload, w2c = self._verification_payload(assignment, plaintext)
            except Exception:
                logger.warning("verification run for %s could not be sealed", job_id)
                await self.coordinator.fail_verification(
                    job_id, "assignment_build_failed"
                )
                return
            receipt: dict[str, Any] | None = None
            try:
                async for final in self._verification_frames(assignment, payload, w2c):
                    receipt = final
            except Exception:
                logger.warning(
                    "verification run for %s did not complete", job_id, exc_info=True
                )
                await self.coordinator.fail_verification(
                    job_id, "verification_transport_failed"
                )
                return
            if not receipt:
                await self.coordinator.fail_verification(
                    job_id, "verification_receipt_missing"
                )
                return
            try:
                envelope = SignedEnvelope(
                    payload=receipt.get("payload", {}),
                    key_id=receipt.get("key_id", ""),
                    alg=receipt.get("alg", "Ed25519"),
                    sig=receipt.get("sig", ""),
                )
                await self.coordinator.submit_verification_receipt(envelope)
            except Exception:
                logger.warning("verification receipt for %s was rejected", job_id)
                await self.coordinator.fail_verification(
                    job_id, "verification_receipt_rejected"
                )
                return
            assignment = await self._next_verification_assignment(job_id)

    async def run_canary(self, pending: dict[str, Any]) -> None:
        """Dispatch a known-answer canary over the same envelope as a job.

        The payload is built by ``_verification_payload`` and sent through
        ``_verification_frames``: the node sees exactly what it sees for a
        sampled verification (same fields, a 32-hex job id, a signed placement
        ticket, the same stream). A mismatch schedules a re-probe with a
        different canary in ``submit_canary_receipt``, which is the assignment
        this loop picks up next.
        """
        assignment = pending.get("assignment")
        plaintext = pending["plaintext"]
        while assignment is not None:
            job_id = assignment["verification_job_id"]
            try:
                payload, w2c = self._verification_payload(assignment, plaintext)
                receipt: dict[str, Any] | None = None
                async for final in self._verification_frames(assignment, payload, w2c):
                    receipt = final
                if not receipt:
                    await self.coordinator.fail_canary(job_id, "canary_receipt_missing")
                    return
                result = await self.coordinator.submit_canary_receipt(
                    SignedEnvelope(
                        payload=receipt.get("payload", {}),
                        key_id=receipt.get("key_id", ""),
                        alg=receipt.get("alg", "Ed25519"),
                        sig=receipt.get("sig", ""),
                    )
                )
            except Exception as exc:
                # A claim that lost the park slot never reached a worker: put
                # the run back instead of reporting a lost probe (C10).
                if getattr(exc, "code", "") == "pull_handoff_failed":
                    await self.coordinator.reschedule_canary(job_id, "slot_busy")
                    return
                logger.warning("canary %s did not complete", job_id, exc_info=True)
                await self.coordinator.fail_canary(job_id, "canary_transport_failed")
                return
            assignment = result.get("assignment")
            plaintext = result.get("plaintext", plaintext)

    async def _next_verification_assignment(self, job_id: str) -> dict[str, Any] | None:
        """The tie-breaker to run next, if the pair disagreed.

        A mismatch is only known once both receipts are in, and the primary's
        arrives on a different request — so this waits briefly for it. This task
        is the one party still holding the plaintext, which is why waiting here
        (instead of reporting a terminal result) is what makes escalation
        possible at all. The wait is bounded: a primary that never reports must
        not keep a completion's plaintext alive, and the record stays
        ``awaiting_primary`` for the sweep and the operator.
        """
        deadline = time.monotonic() + VERIFICATION_PRIMARY_WAIT_SECONDS
        while True:
            assignment = await self.coordinator.take_next_assignment(job_id)
            if assignment is not None:
                return assignment
            record = await self.coordinator.store.get_verification(job_id)
            if record is None or record.status in {
                "completed",
                "dispatch_failed",
                "no_alternate_node",
                "no_alternate_endpoint",
                "daily_cap_reached",
                "skipped_nondeterministic",
                "lost_sample",
            }:
                return None
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.02)

    @staticmethod
    def _decrypt_worker_frame(w2c: bytes, body: bytes, aad: bytes) -> bytes:
        """Decrypt one sealed frame from the worker, or blame the upstream.

        F1-f: a worker that dies mid-frame and a worker that sends a frame this
        session cannot authenticate look identical to the gateway — either way
        the frame did not authenticate. That is a failure of the *worker's*
        stream, not of the customer's request, so the customer gets the
        retryable ``worker_stream_incomplete`` (503) that the dead-stream paths
        already use, with the crypto code kept as the named cause. Returning
        400 here told an SDK never to retry a request the customer could have
        re-run on another worker. ``CryptoError`` and its ``aead_auth_failed``
        code are unchanged everywhere the customer's own input is decoded
        (the worker's request decrypt, tickets, receipts).
        """
        try:
            return crypto.aead_decrypt(w2c, body, aad)
        except crypto.CryptoError as exc:
            raise UnavailableError(
                "worker frame did not authenticate",
                code="worker_stream_incomplete",
                details={"cause": getattr(exc, "code", "crypto_error")},
            ) from exc

    async def _decrypt_frames(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        job_id: str,
        w2c: bytes,
    ) -> AsyncGenerator[tuple[str, Any], None]:
        buffer = b""
        sequence = 0
        async for chunk in self._transport(endpoint, payload):
            buffer += chunk
            frames, buffer = decode_frames(buffer)
            for frame in frames:
                if frame.kind == TOKEN_FRAME:
                    plaintext = self._decrypt_worker_frame(
                        w2c, frame.body, stream_aad(job_id, sequence)
                    )
                    sequence += 1
                    yield ("token", plaintext.decode("utf-8"))
                elif frame.kind == FINAL_FRAME:
                    # The receipt carries no prompt or output content.
                    yield ("final", json.loads(frame.body.decode("utf-8")))

    async def _abandon_pre_dispatch(self, job_id: str, reason: str) -> None:
        """The one gateway call site for releasing a hold before dispatch.

        A failure before ``dispatched_at`` is set may release the hold; after
        it, ``abandon_placement`` refuses and the sweep owns the job (K2).
        Keeping the call in one helper makes that invariant auditable.
        """
        await self.coordinator.abandon_placement(job_id, reason=reason)

    async def _pull_events(
        self, job_id: str, w2c: bytes
    ) -> AsyncGenerator[tuple[str, Any], None]:
        """Consume the upload stream a listener-less worker wrote (F2).

        The same frames the push path decrypts, read from Redis with a blocking
        XREAD. An idle stream is the pull spelling of the push path's truncated
        stream: ``worker_stream_incomplete``. If not one frame ever arrived the
        hold is released immediately, because no worker ever started producing
        output; if some arrived, the job stays dispatched for the sweep exactly
        as a truncated push does.

        Exiting for any reason — the final frame, the idle deadline, or the
        client closing the stream — deletes the Redis stream. The job itself is
        never re-offered: its dispatch marker is already set.
        """
        frames = self.coordinator.pull_frames
        if frames is None:
            raise UnavailableError(
                "pull frame transport is not configured",
                code="pull_store_unavailable",
            )
        idle = float(self.settings.pull_gateway_idle_timeout_seconds)
        poll = float(self.settings.pull_frame_poll_seconds)
        last_id = "0-0"
        buffer = b""
        sequence = 0
        received = False
        last_progress = time.monotonic()
        try:
            while True:
                entries = await frames.read(job_id, last_id)
                now = time.monotonic()
                if not entries:
                    await asyncio.sleep(poll)
                if entries:
                    received = True
                    last_progress = now
                    for entry_id, raw in entries:
                        last_id = entry_id
                        buffer += raw
                        decoded, buffer = decode_frames(buffer)
                        for frame in decoded:
                            if frame.kind == TOKEN_FRAME:
                                plaintext = self._decrypt_worker_frame(
                                    w2c,
                                    frame.body,
                                    stream_aad(job_id, sequence),
                                )
                                sequence += 1
                                yield ("token", plaintext.decode("utf-8"))
                            elif frame.kind == FINAL_FRAME:
                                yield (
                                    "final",
                                    json.loads(frame.body.decode("utf-8")),
                                )
                                return
                elif now - last_progress >= idle:
                    if self.coordinator.pull is not None:
                        self.coordinator.pull.metrics.record_idle_timeout()
                    if not received:
                        await self.coordinator.fail_pull_job(job_id, "pull_no_frames")
                    raise UnavailableError(
                        "worker frame stream went idle",
                        code="worker_stream_incomplete",
                    )
        finally:
            await frames.delete(job_id)

    # ── completion helpers ─────────────────────────────────────────────────

    async def complete(self, auth: AuthContext, stream: GatewayStream) -> GatewayResult:
        pieces: list[str] = []
        receipt: dict[str, Any] = {}
        measured = False
        try:
            async for kind, value in stream.events:
                if kind == "token":
                    pieces.append(value)
                else:
                    receipt = value
            if not receipt:
                # The worker's final frame carries the signed receipt. A stream
                # that ends without one means the worker died mid-answer: the
                # text is partial, nothing settled it, and treating it as a
                # completed completion would tell the caller a truncated answer
                # is the whole answer.
                raise UnavailableError(
                    "worker stream ended before its receipt",
                    code="worker_stream_incomplete",
                )
            text = "".join(pieces)
            self._start_verification(stream)
            usage = await self._finalize(auth, stream, text, receipt)
            measured = True
            return GatewayResult(
                job_id=stream.job_id,
                model=stream.model,
                text=text,
                tcdn=stream.tcdn,
                prompt_tokens=usage["prompt_tokens"],
                completion_tokens=usage["completion_tokens"],
            )
        finally:
            # Every exit from here that delivered tokens must leave a count, not
            # just the happy one (F1-a). ``_finalize`` owns the normal case; this
            # covers the paths that never reach it — a worker that dies after
            # streaming part of the answer, a decryption failure mid-stream, or
            # the request being cancelled out from under the gateway.
            if not measured:
                await self.settle_abandoned(stream, "".join(pieces))

    async def _finalize(
        self,
        auth: AuthContext,
        stream: GatewayStream,
        text: str,
        receipt: dict[str, Any],
    ) -> dict[str, int]:
        """Hand the completion over and record the gateway's OWN measurement.

        The counts are the gateway's: the prompt is the plaintext it encrypted
        and sent, the completion is the plaintext it decrypted and delivered
        (the token frames it streamed, floored by an estimate of the text). It
        used to read ``output_tokens`` out of the worker's receipt and hand that
        straight back, which made the worker the author of its own bill — and
        the customer the author of nothing that could contradict it.
        """
        completion_tokens = max(stream.tally.frames, estimate_tokens(text))
        prompt_tokens = stream.prompt_tokens
        output_sha = crypto.sha256_hex(text.encode("utf-8"))
        await self.coordinator.submit_gateway_measurement(
            stream.job_id,
            GatewayMeasurement(
                job_id=stream.job_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                token_frames=stream.tally.frames,
                output_sha256=output_sha,
                measured_at=int(self._clock()),
            ),
        )
        # After the measurement, never before: the billed numbers are already
        # fixed by the time the shadow count runs, and a slow count cannot delay
        # the customer's usage.
        await self._record_shadow_output(stream, text, completion_tokens)
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }

    async def settle_abandoned(self, stream: GatewayStream, text: str) -> None:
        """Record what an abandoned completion delivered, then give up.

        F1-a: ``_finalize`` was the only writer of a gateway measurement, and it
        runs *after* the last frame — so a customer that disconnects mid-answer,
        a stream that fails after half the tokens, or a cancelled request left
        no measurement at all. The R9 window then closed the job at zero output
        and an honest worker was paid nothing for output the gateway had already
        served (13 of 16189 S-a jobs).

        The write is a separate, shielded task so the cancellation that got us
        here cannot take it down with it, and it is additive: if the normal
        handoff measured first, nothing is overwritten. A path that delivered
        nothing writes nothing, which keeps R9's rule that unmeasured output
        bills zero.
        """
        task = self.abandon(stream, text)
        if task is None:
            return
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # The caller was cancelled (a client disconnect cancels the response
            # task). The measurement task is shielded and referenced by the
            # coordinator, so it still lands.
            pass
        except Exception:  # pragma: no cover - never fail a disconnect path
            logger.warning("gateway abandon measurement failed", exc_info=True)

    def release_upstream(self, stream: GatewayStream) -> None:
        """Drain the rest of the worker's frames after a stalled customer (F1-e).

        Closing the worker's stream outright is what cancelled its completion:
        the worker never reached its receipt, so nothing settled and the hold
        waited for the 900 s sweep. The completion the gateway already pulled is
        not billable (the measurement snapshot bounds it), but the remaining
        frames cost nothing to read and let the worker finish, submit its
        receipt and settle at ``min(receipt, delivered)``. The drain is bounded
        by the same decoded-output cap as the live stream.
        """
        if stream.drain_task is not None:
            return
        stream.drain_task = spawn_background(self._drain_upstream(stream.events))
        self.coordinator.track_background(stream.drain_task)

    async def _drain_upstream(
        self, events: AsyncGenerator[tuple[str, Any], None]
    ) -> None:
        try:
            async for _kind, _value in events:
                pass
        except BaseException:  # a dead worker after a stall is not an error
            pass
        finally:
            await events.aclose()

    def abandon(self, stream: GatewayStream, text: str) -> asyncio.Task[None] | None:
        """Schedule the abandoned measurement, or nothing if nothing was served."""
        frames = (
            stream.tally.frames
            if stream.frames_at_abandon is None
            else stream.frames_at_abandon
        )
        if frames <= 0 and not text:
            return None
        task = spawn_background(self._write_abandoned(stream, text, frames))
        self.coordinator.track_background(task)
        return task

    async def _write_abandoned(
        self, stream: GatewayStream, text: str, frames: int
    ) -> None:
        try:
            if (
                await self.coordinator.store.get_gateway_measurement(stream.job_id)
                is not None
            ):
                return
            await self.coordinator.submit_gateway_measurement(
                stream.job_id,
                GatewayMeasurement(
                    job_id=stream.job_id,
                    prompt_tokens=stream.prompt_tokens,
                    # The same count ``_finalize`` would have written: the frames
                    # actually streamed, floored by an estimate of what was
                    # handed over.
                    completion_tokens=max(frames, estimate_tokens(text)),
                    token_frames=frames,
                    output_sha256=crypto.sha256_hex(text.encode("utf-8")),
                    measured_at=int(self._clock()),
                ),
            )
        except Exception:  # pragma: no cover - a disconnect is already answered
            logger.exception("abandoned gateway measurement failed")

    async def finalize(
        self,
        auth: AuthContext,
        stream: GatewayStream,
        text: str,
        receipt: dict[str, Any],
    ) -> dict[str, int]:
        """Public wrapper used by the streaming route after the last frame."""
        self._start_verification(stream)
        return await self._finalize(auth, stream, text, receipt)

    # ── shadow canonical counting (Phase B2) ──────────────────────────────
    #
    # Every method here is written so that it cannot fail a request: the only
    # exception that escapes is ``prompt_too_long``, which is the pre-hold
    # input guard the brief asks for, not a billing change. Capacity refusals
    # (``tokenizer_busy`` / ``tokenizer_timeout``) are a *skip* in shadow mode
    # (K3b): the request proceeds uncounted, and the skip is recorded.

    async def _measure_prompt(self, request: ChatRequest) -> ShadowPrompt | None:
        if not self.settings.tokenizer_shadow_enabled:
            return None
        try:
            model = await self.coordinator.store.get_model(request.model)
            if model is None:
                return None
            profile = select_profile(
                self.coordinator.tokenizer_profiles,
                model_id=model.model_id,
                manifest_hash=model.manifest_hash,
                policy=self.settings.gateway_unknown_tokenizer,
            )
            if profile is None:
                # experimental policy: keep the receipt's word for it.
                return None
            measurement = await self.coordinator.tokenizers.count_prompt(
                profile, request.messages
            )
        except ValidationError as exc:
            if exc.code == "prompt_too_long":
                raise
            await self.coordinator.note_shadow_error(exc.code, model=request.model)
            return None
        except UnavailableError as exc:
            if profile is None:  # pragma: no cover - count_prompt needs a profile
                await self.coordinator.note_shadow_error(exc.code, model=request.model)
                return None
            if exc.code in ("tokenizer_busy", "tokenizer_timeout"):
                # K3b: in shadow mode a saturated or hung tokenizer must not
                # cost the customer a request. Skip this measurement and say
                # so; the shadow count is optional, the completion is not.
                #
                # The skip still has to answer the question `prompt_too_long`
                # would have answered. UTF-8 bytes are a lower bound on the
                # token count (every token encodes at least one byte), so a
                # rendered prompt at or under the context window cannot be
                # too long — no count needed. Above that bound the count is
                # unknown, and the existing max_prompt_chars/body limits are
                # the guard that already ran, so the request proceeds rather
                # than being refused on an unproven guess.
                rendered = render_chat(
                    profile.chat_template_id,
                    request.messages,
                    add_generation_prompt=True,
                )
                byte_length = len(rendered.encode("utf-8"))
                await self.coordinator.note_shadow_skipped(
                    exc.code,
                    model=request.model,
                    bound=(
                        "bytes_within_context"
                        if byte_length <= profile.max_context
                        else "bytes_over_context_char_limit"
                    ),
                )
                return None
            await self.coordinator.note_shadow_error(exc.code, model=request.model)
            return None
        except Exception as exc:  # never a 500 because counting broke
            await self.coordinator.note_shadow_error(
                getattr(exc, "code", type(exc).__name__), model=request.model
            )
            return None
        return ShadowPrompt(
            profile=profile,
            tokens=measurement.tokens,
            delta=measurement.tokens - estimate_tokens(request.prompt_text),
        )

    async def _record_shadow_prompt(self, job_id: str, shadow: ShadowPrompt) -> None:
        try:
            await self.coordinator.store.record_shadow_prompt(
                job_id,
                tokenizer_id=shadow.profile.tokenizer_id,
                profile_hash=shadow.profile.profile_hash,
                prompt_tokens=shadow.tokens,
                delta_prompt=shadow.delta,
            )
        except Exception as exc:
            await self.coordinator.note_shadow_error(
                getattr(exc, "code", type(exc).__name__), model=shadow.profile.model_id
            )

    async def _record_shadow_output(
        self, stream: GatewayStream, text: str, billed_tokens: int
    ) -> None:
        shadow = stream.shadow_prompt
        if shadow is None:
            return
        try:
            tokens = await self.coordinator.tokenizers.count_text(shadow.profile, text)
            await self.coordinator.store.record_shadow_output(
                stream.job_id, output_tokens=tokens, delta_output=tokens - billed_tokens
            )
        except UnavailableError as exc:
            if exc.code in ("tokenizer_busy", "tokenizer_timeout"):
                # K3b, output side: the completion has already been delivered
                # and billed; losing the shadow count must not change that.
                await self.coordinator.note_shadow_skipped(
                    exc.code, model=stream.model, bound="output"
                )
                return
            await self.coordinator.note_shadow_error(exc.code, model=stream.model)
        except Exception as exc:
            await self.coordinator.note_shadow_error(
                getattr(exc, "code", type(exc).__name__), model=stream.model
            )

    def _start_verification(self, stream: GatewayStream) -> None:
        """Dispatch a sampled verification in the background, at most once.

        Background on purpose: the second inference must not add latency to the
        customer's own completion. The task is kept on the stream so tests can
        await it and a future shutdown hook can drain it.
        """
        pending = stream.pending_verification
        if pending is None or stream.verification_task is not None:
            return
        stream.verification_task = spawn_background(self.run_verification(pending))


def completion_body(result: GatewayResult) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{result.job_id}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": result.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result.text},
                "logprobs": None,
                "finish_reason": result.finish_reason,
            }
        ],
        "usage": result.usage,
        "tcdn": result.tcdn,
    }


def chunk_body(
    *,
    job_id: str,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": f"chatcmpl-{job_id}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": (
            []
            if usage is not None and not delta and finish_reason is None
            else [
                {
                    "index": 0,
                    "delta": delta,
                    "logprobs": None,
                    "finish_reason": finish_reason,
                }
            ]
        ),
    }
    if usage is not None:
        body["usage"] = usage
    return body


def model_list_body(models: list[Any]) -> dict[str, Any]:
    created = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": model.model_id,
                "object": "model",
                "created": created,
                "owned_by": "tcdn-ai",
                "tcdn": {
                    "name": model.name,
                    "input_micro_per_mtok": model.input_micro_per_mtok,
                    "output_micro_per_mtok": model.output_micro_per_mtok,
                    "confidential_input_micro_per_mtok": model.confidential_input_micro_per_mtok,
                    "confidential_output_micro_per_mtok": model.confidential_output_micro_per_mtok,
                    "license": model.license_note,
                    "launch_pricing_until": model.launch_pricing_until,
                    "gateway_mode": True,
                },
            }
            for model in models
        ],
    }


__all__ = [
    "ChatRequest",
    "Gateway",
    "GatewayResult",
    "GatewayStream",
    "chunk_body",
    "completion_body",
    "estimate_tokens",
    "http_worker_transport",
    "model_list_body",
    "parse_chat_request",
]
