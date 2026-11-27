"""Canonical token counting: one pinned tokenizer, bounded, never fatal.

The canonical count is the definition Phase B2 uses for shadow comparisons, so
this module has three jobs and no others:

* **count exactly** — the pinned tokenizer's count of the profile-normalized
  text, unmodified. No piece cap, no estimation, no rounding: an estimate with
  a different rule is not a shadow of anything.
* **refuse before doing work** — lone surrogates and non-text message parts are
  rejected as 400s *before* tokenizing, so a hostile body cannot reach the
  tokenizer at all and can never leave a hold or a job row behind.
* **bound the work that remains** — a bounded semaphore (so the thread pool
  cannot be exhausted by concurrent AI requests) and a wall-clock deadline.
  The unmodified count is unbounded in CPU on adversarial input; the timeout is
  what makes that acceptable, and it is a 503 rather than a wrong number.

The tokenizer import is lazy and optional: CDN boot never touches it, and a
deployment without the wheel refuses canonical counting instead of crashing.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .chat_templates import render_chat
from .config import tokenizer_wheel_available
from .errors import BadRequest, UnavailableError, ValidationError
from .tokenizer_profiles import TokenProfile

logger = logging.getLogger(__name__)


def _import_tokenizers() -> Any:
    try:
        import tokenizers
    except Exception as exc:
        raise UnavailableError(
            "the canonical tokenizer is not installed on this coordinator",
            code="tokenizer_unavailable",
        ) from exc
    return tokenizers


#: The strongest name an artifact may have: lowercase sha256 and nothing else.
_DIGEST_NAME = re.compile(r"[0-9a-f]{64}")

#: Refuse before parsing. The pinned Qwen2.5 tokenizer is about 7 MiB; 64 MiB
#: leaves room for a larger vocabulary while still bounding what one profile
#: can make the coordinator read and parse.
MAX_TOKENIZER_BYTES = 64 * 1024 * 1024


class TokenizerArtifactStore:
    """Resolves a profile's tokenizer *file* by digest, and verifies it.

    Layout is ``<dir>/<tokenizer_sha256>.json``: content-addressed, so a file
    that is renamed, swapped or truncated simply stops matching. The digest is
    the only key — nothing here is ever keyed by prompt text, which is what
    makes "no text-keyed cache" checkable rather than a promise.
    """

    def __init__(self, directory: str | Path | None) -> None:
        self.directory = Path(directory) if directory else None
        self._loaded: dict[str, Any] = {}
        self._lock = threading.Lock()

    def path_for(self, tokenizer_sha256: str) -> Path:
        if self.directory is None:
            raise UnavailableError(
                "TCDN_AI_TOKENIZER_ARTIFACT_DIR is not configured, so no tokenizer "
                "artifact is available",
                code="tokenizer_unavailable",
            )
        # The name is a digest and nothing else (K4): no separator, no dot
        # segment, no uppercase spelling, no extension games. This is checked
        # here as well as at profile verification, because ``path_for`` is the
        # one place that turns a profile field into a filesystem path.
        if not _DIGEST_NAME.fullmatch(tokenizer_sha256):
            raise ValidationError(
                "the tokenizer artifact name is not a sha256 digest",
                code="tokenizer_profile_mismatch",
            )
        candidate = self.directory / f"{tokenizer_sha256}.json"
        # Belt and braces for a directory that is itself reached through a
        # symlink: the file must resolve to a direct child of the *resolved*
        # artifact directory, so a link planted in there cannot point elsewhere.
        try:
            # strict=False: building a path must not depend on the file being
            # there — a missing artifact is the open's problem, not this one.
            root = self.directory.resolve(strict=False)
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise UnavailableError(
                "the tokenizer artifact directory is not readable",
                code="tokenizer_unavailable",
            ) from exc
        if resolved.parent != root:
            # A link planted in the artifact directory is tampering, not a
            # malformed profile: same 503 as a link caught by O_NOFOLLOW.
            raise UnavailableError(
                "the tokenizer artifact path escapes the artifact directory",
                code="tokenizer_unavailable",
            )
        return candidate

    def _read_capped(self, path: Path) -> bytes:
        """Read a regular file, without following links, with a size ceiling.

        ``O_NOFOLLOW`` closes the window where a name is checked and then
        swapped for a symlink before the open; ``fstat`` on the open descriptor
        checks the real size, so the ceiling applies to what is actually read
        rather than to a stat of a name that could be replaced.
        """
        # O_NONBLOCK matters: opening a FIFO for reading blocks until a writer
        # appears, so a planted name could hang the coordinator before any size
        # check ran. It has no effect on a regular file, which is the only kind
        # this method accepts.
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise UnavailableError(
                "the tokenizer artifact for this model is missing",
                code="tokenizer_unavailable",
            ) from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise UnavailableError(
                    "the tokenizer artifact is not a regular file",
                    code="tokenizer_unavailable",
                )
            if info.st_size > MAX_TOKENIZER_BYTES:
                raise UnavailableError(
                    "the tokenizer artifact is larger than the configured cap",
                    code="tokenizer_unavailable",
                    details={"limit_bytes": MAX_TOKENIZER_BYTES},
                )
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                # The descriptor is already open, so the size can only have
                # grown since fstat; the ceiling is enforced on the bytes too.
                if total > MAX_TOKENIZER_BYTES:
                    raise UnavailableError(
                        "the tokenizer artifact is larger than the configured cap",
                        code="tokenizer_unavailable",
                        details={"limit_bytes": MAX_TOKENIZER_BYTES},
                    )
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(fd)

    def load(self, profile: TokenProfile, tokenizers: Any | None = None) -> Any:
        """Load (and cache) the tokenizer for ``profile``, verifying its digest."""
        with self._lock:
            cached = self._loaded.get(profile.tokenizer_sha256)
            if cached is not None:
                return cached
            path = self.path_for(profile.tokenizer_sha256)
            body = self._read_capped(path)
            digest = hashlib.sha256(body).hexdigest()
            if digest != profile.tokenizer_sha256:
                raise ValidationError(
                    "the tokenizer artifact does not match the verified profile hash",
                    code="tokenizer_profile_mismatch",
                )
            module = tokenizers if tokenizers is not None else _import_tokenizers()
            try:
                tokenizer = module.Tokenizer.from_str(body.decode("utf-8"))
            except Exception as exc:
                raise UnavailableError(
                    "the tokenizer artifact could not be loaded",
                    code="tokenizer_unavailable",
                ) from exc
            self._loaded[profile.tokenizer_sha256] = tokenizer
            return tokenizer


def validate_text(text: Any) -> str:
    """Refuse text the tokenizer binding would crash on, before it sees it.

    Python strings can hold lone surrogates (``json.loads`` produces them from
    ``"\\ud800"``), which raise ``UnicodeEncodeError`` inside the Rust binding —
    a 500 on otherwise well-formed JSON. Encoding once here turns it into a
    stable 400, and the same pass is the only place we touch the bytes.
    """
    if not isinstance(text, str):
        raise BadRequest("text must be a string", code="invalid_text_encoding")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # No echo of the offending character: it may be part of a prompt.
        raise BadRequest(
            "text contains an unpaired surrogate, which is not valid UTF-8",
            code="invalid_text_encoding",
        ) from None
    return text


@dataclass(frozen=True)
class PromptMeasurement:
    """The canonical count plus what it is a count of."""

    tokens: int
    chat_template_id: str


class TokenCounter:
    """The single entry point the gateway uses to count prompts and outputs."""

    def __init__(
        self,
        artifacts: TokenizerArtifactStore,
        *,
        concurrency: int = 4,
        deadline_seconds: float = 5.0,
        import_tokenizers: Callable[[], Any] = _import_tokenizers,
    ) -> None:
        self.artifacts = artifacts
        self.concurrency = max(1, concurrency)
        self.deadline_seconds = deadline_seconds
        self._import = import_tokenizers
        # Admission is a counter, not a semaphore, because the answer to a full
        # tokenizer is a refusal, never a queue (K3). A semaphore's ``acquire``
        # would park the request — with its hold not yet placed, but with a
        # connection and a task pinned — and there is no bound on how many
        # waiters that yields. ``threading.Lock`` here is held for arithmetic
        # only, never across an await.
        self._active = 0
        self._gate = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Any) -> TokenCounter:
        return cls(
            TokenizerArtifactStore(settings.tokenizer_artifact_dir or None),
            concurrency=settings.tokenizer_concurrency,
            deadline_seconds=settings.tokenizer_deadline_seconds,
        )

    # ── bounded execution ──────────────────────────────────────────────────

    def _try_acquire(self) -> bool:
        with self._gate:
            if self._active >= self.concurrency:
                return False
            self._active += 1
            return True

    def _release(self) -> None:
        with self._gate:
            self._active = max(0, self._active - 1)

    @property
    def in_flight(self) -> int:
        """Slots currently held. Exposed for tests and the admin report."""
        with self._gate:
            return self._active

    async def _bounded(self, fn: Callable[[], int]) -> int:
        if not self._try_acquire():
            # Stable refusal: 503 with Retry-After, produced before any hold is
            # placed and without waiting for a slot that may never free.
            raise UnavailableError(
                "canonical token counting is at its concurrency limit",
                code="tokenizer_busy",
                details={"retry_after": 1, "limit": self.concurrency},
            )

        def run() -> int:
            # The slot is released when the *thread* ends, not when the awaiting
            # request gives up: a hung tokenizer keeps its slot, so the next
            # request is refused instead of piling another thread onto it.
            try:
                return fn()
            finally:
                self._release()

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(run), timeout=self.deadline_seconds
            )
        except TimeoutError:
            raise UnavailableError(
                "canonical token counting exceeded its deadline",
                code="tokenizer_timeout",
                details={"retry_after": 1},
            ) from None

    def _tokenizer(self, profile: TokenProfile) -> Any:
        # The import stays lazy even here: only a deployment that actually
        # verified a profile and configured an artifact directory loads it.
        return self.artifacts.load(profile, tokenizers=self._import())

    # ── public entry points ────────────────────────────────────────────────

    async def count_text(self, profile: TokenProfile, text: str) -> int:
        validate_text(text)
        tokenizer = self._tokenizer(profile)

        def run() -> int:
            return len(tokenizer.encode(text, add_special_tokens=False).ids)

        return await self._bounded(run)

    async def count_prompt(
        self,
        profile: TokenProfile,
        messages: Any,
        *,
        add_generation_prompt: bool = True,
        enforce_context: bool = True,
    ) -> PromptMeasurement:
        """Count the rendered prompt; refuse ``prompt_too_long`` before any hold.

        The count is of the **profile-normalized** text: the Qwen tokenizer
        applies NFC in its own normalizer, and the chat template contributes the
        special tokens the engine will actually see. Rendering here (not on the
        worker) is what makes the shadow count comparable to the engine's.
        """
        rendered = render_chat(
            profile.chat_template_id,
            messages,
            add_generation_prompt=add_generation_prompt,
        )
        tokens = await self.count_text(profile, rendered)
        if enforce_context and tokens > profile.max_context:
            raise ValidationError(
                "the prompt exceeds this model's context window",
                code="prompt_too_long",
                details={"limit": profile.max_context, "count": tokens},
            )
        return PromptMeasurement(
            tokens=tokens, chat_template_id=profile.chat_template_id
        )


__all__ = [
    "PromptMeasurement",
    "TokenCounter",
    "TokenizerArtifactStore",
    "tokenizer_wheel_available",
    "validate_text",
]
