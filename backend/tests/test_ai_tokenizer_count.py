"""T2: exact counting, bounded execution, and refusals before any work.

The count itself has no tolerance and no cap — it is the pinned tokenizer's
count of the profile-normalized text. What is bounded is the *work*: a semaphore
around the thread pool and a wall-clock deadline. Everything that can be refused
without tokenizing (lone surrogates, content parts, an over-context prompt, a
missing or swapped artifact) is refused first, and every one of those is a
stable 4xx/503 code rather than a 500.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time

import pytest

from app.ai.errors import BadRequest, UnavailableError, ValidationError
from app.ai.tokenizer_count import (
    TokenCounter,
    TokenizerArtifactStore,
    validate_text,
)
from app.ai.tokenizer_profiles import TokenProfile

MANIFEST = "a" * 64


def build_artifact(tmp_path, *, extra_vocab=None):
    """A tiny synthetic vocabulary — the real 7 MB tokenizer is never committed."""
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    vocab = {"<unk>": 0, "<|im_start|>": 1, "<|im_end|>": 2, "hi": 3, "there": 4}
    vocab.update(extra_vocab or {})
    tokenizer = Tokenizer(WordLevel(vocab=vocab, unk_token="<unk>"))
    tokenizer.pre_tokenizer = Whitespace()
    blob = tokenizer.to_str()
    sha = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    (tmp_path / f"{sha}.json").write_text(blob, encoding="utf-8")
    profile = TokenProfile(
        model_id="synthetic-0.5b",
        manifest_hash=MANIFEST,
        tokenizer_id="synthetic-wordlevel",
        tokenizer_sha256=sha,
        chat_template_id="qwen2.5-chatml",
        chat_template_sha256="d" * 64,
        max_context=4096,
    )
    return profile, sha


def counter(tmp_path, **kwargs) -> TokenCounter:
    return TokenCounter(TokenizerArtifactStore(tmp_path), **kwargs)


# ── exactness ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_count_text_is_the_tokenizers_count(tmp_path):
    profile, _ = build_artifact(tmp_path)
    counter_ = counter(tmp_path)
    assert await counter_.count_text(profile, "") == 0
    assert await counter_.count_text(profile, "hi") == 1
    assert await counter_.count_text(profile, "hi there hi") == 3


@pytest.mark.asyncio
async def test_count_prompt_counts_the_rendered_prompt(tmp_path):
    profile, _ = build_artifact(tmp_path)
    counter_ = counter(tmp_path)
    measurement = await counter_.count_prompt(
        profile, [{"role": "user", "content": "hi there"}]
    )
    # The rendered prompt carries the default system block and the generation
    # prompt, so it is strictly more than the two content words.
    assert measurement.tokens > 2
    assert measurement.chat_template_id == "qwen2.5-chatml"
    assert measurement.tokens == await counter_.count_text(
        profile,
        "<|im_start|>system\n"
        "You are Qwen, created by Alibaba Cloud. You are a helpful assistant."
        "<|im_end|>\n<|im_start|>user\nhi there<|im_end|>\n"
        "<|im_start|>assistant\n",
    )


# ── refusals before tokenizing ─────────────────────────────────────────────


@pytest.mark.parametrize("text", ["\ud800", "ok\udfffok", "🙂\ud83d"])
def test_lone_surrogates_are_a_400_not_a_500(text):
    with pytest.raises(BadRequest) as caught:
        validate_text(text)
    assert caught.value.code == "invalid_text_encoding"
    assert caught.value.status_code == 400


def test_non_string_text_is_refused():
    with pytest.raises(BadRequest):
        validate_text(123)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_surrogates_never_reach_the_tokenizer(tmp_path):
    profile, _ = build_artifact(tmp_path)
    counter_ = counter(tmp_path)

    def explode(profile):  # pragma: no cover - must not run
        raise AssertionError("the artifact was loaded for invalid text")

    counter_.artifacts.load = explode  # type: ignore[method-assign]
    with pytest.raises(BadRequest):
        await counter_.count_text(profile, "\ud800")


@pytest.mark.asyncio
async def test_an_over_context_prompt_is_refused_before_any_hold(tmp_path):
    profile, _ = build_artifact(tmp_path)
    profile = TokenProfile(**{**profile.__dict__, "max_context": 3})
    counter_ = counter(tmp_path)
    with pytest.raises(ValidationError) as caught:
        await counter_.count_prompt(profile, [{"role": "user", "content": "hi there"}])
    assert caught.value.code == "prompt_too_long"
    assert caught.value.details["limit"] == 3
    assert caught.value.details["count"] > 3
    # The same call without enforcement is how shadow mode measures a prompt it
    # is not allowed to reject yet.
    measurement = await counter_.count_prompt(
        profile, [{"role": "user", "content": "hi there"}], enforce_context=False
    )
    assert measurement.tokens == caught.value.details["count"]


@pytest.mark.asyncio
async def test_non_text_message_parts_are_refused_without_tokenizing(tmp_path):
    profile, _ = build_artifact(tmp_path)
    counter_ = counter(tmp_path)

    def explode(profile):  # pragma: no cover - must not run
        raise AssertionError("the artifact was loaded for an unsupported part")

    counter_.artifacts.load = explode  # type: ignore[method-assign]
    with pytest.raises(BadRequest) as caught:
        await counter_.count_prompt(
            profile,
            [
                {"role": "user", "content": "hi"},
                {"role": "user", "content": "there", "tool_calls": []},
            ],
        )
    assert caught.value.code == "unsupported_message_part"


# ── artifacts ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_swapped_artifact_is_refused(tmp_path):
    profile, sha = build_artifact(tmp_path)
    (tmp_path / f"{sha}.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValidationError) as caught:
        await counter(tmp_path).count_text(profile, "hi")
    assert caught.value.code == "tokenizer_profile_mismatch"


@pytest.mark.asyncio
async def test_a_missing_artifact_or_directory_is_unavailable(
    tmp_path, tmp_path_factory
):
    profile, sha = build_artifact(tmp_path)
    empty = tmp_path_factory.mktemp("empty")
    with pytest.raises(UnavailableError) as caught:
        await counter(empty).count_text(profile, "hi")
    assert caught.value.code == "tokenizer_unavailable"
    assert caught.value.status_code == 503

    with pytest.raises(UnavailableError) as caught:
        await TokenCounter(TokenizerArtifactStore(None)).count_text(profile, "hi")
    assert caught.value.code == "tokenizer_unavailable"
    assert sha == profile.tokenizer_sha256


@pytest.mark.asyncio
async def test_a_missing_wheel_is_unavailable_not_a_crash(tmp_path):
    profile, _ = build_artifact(tmp_path)

    def refuse():
        raise UnavailableError(
            "the canonical tokenizer is not installed", code="tokenizer_unavailable"
        )

    with pytest.raises(UnavailableError) as caught:
        await TokenCounter(
            TokenizerArtifactStore(tmp_path), import_tokenizers=refuse
        ).count_text(profile, "hi")
    assert caught.value.code == "tokenizer_unavailable"


# ── artifact loading (K4) ──────────────────────────────────────────────────


def _profile_with(sha: str) -> TokenProfile:
    return TokenProfile(
        model_id="synthetic-0.5b",
        manifest_hash=MANIFEST,
        tokenizer_id="synthetic-wordlevel",
        tokenizer_sha256=sha,
        chat_template_id="qwen2.5-chatml",
        chat_template_sha256="d" * 64,
        max_context=4096,
    )


class RecordingTokenizers:
    """Stands in for the module: records whether anything was ever parsed."""

    def __init__(self) -> None:
        self.parsed: list[str] = []

    class Tokenizer:
        def __init__(self, record: list[str]) -> None:
            self._record = record

        @classmethod
        def from_str(cls, text, *args, **kwargs):  # pragma: no cover - helper
            raise AssertionError("from_str must not be reached")

    def __getattr__(self, name):
        raise AssertionError(f"the tokenizer module was touched ({name})")


@pytest.mark.parametrize(
    "name",
    [
        "../../etc/passwd",
        "..",
        "a" * 63,
        "a" * 65,
        "A" * 64,  # uppercase hex is not the digest we wrote
        "a" * 64 + "/../b",
        "a" * 64 + ".json",
    ],
)
def test_only_a_bare_sha256_digest_can_name_an_artifact(tmp_path, name):
    store = TokenizerArtifactStore(tmp_path)
    with pytest.raises(ValidationError) as caught:
        store.load(_profile_with(name), tokenizers=RecordingTokenizers())
    assert caught.value.code == "tokenizer_profile_mismatch"


def test_a_symlinked_artifact_is_refused_and_never_parsed(tmp_path):
    real = tmp_path / "outside.json"
    real.write_text('{"version": 1}', encoding="utf-8")
    sha = hashlib.sha256(real.read_bytes()).hexdigest()
    (tmp_path / f"{sha}.json").symlink_to(real)

    store = TokenizerArtifactStore(tmp_path)
    with pytest.raises(UnavailableError) as caught:
        store.load(_profile_with(sha), tokenizers=RecordingTokenizers())
    assert caught.value.code == "tokenizer_unavailable"
    assert store._loaded == {}


def test_a_symlink_escape_out_of_the_directory_is_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    target = outside / "tokenizer.json"
    target.write_text('{"version": 1}', encoding="utf-8")
    sha = hashlib.sha256(target.read_bytes()).hexdigest()
    (artifact_dir / f"{sha}.json").symlink_to(target)

    store = TokenizerArtifactStore(artifact_dir)
    with pytest.raises(UnavailableError):
        store.load(_profile_with(sha), tokenizers=RecordingTokenizers())
    assert store._loaded == {}


def test_the_size_cap_is_enforced_before_parsing(tmp_path, monkeypatch):
    from app.ai import tokenizer_count as module

    monkeypatch.setattr(module, "MAX_TOKENIZER_BYTES", 64)
    blob = "{\"version\": 1, \"pad\": \"" + "x" * 200 + "\"}"
    sha = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    (tmp_path / f"{sha}.json").write_text(blob, encoding="utf-8")

    store = TokenizerArtifactStore(tmp_path)
    with pytest.raises(UnavailableError) as caught:
        store.load(_profile_with(sha), tokenizers=RecordingTokenizers())
    assert caught.value.code == "tokenizer_unavailable"
    assert caught.value.details["limit_bytes"] == 64
    assert store._loaded == {}


def test_a_hash_mismatch_is_never_parsed(tmp_path):
    # The file exists under the right name but its bytes hash to something else.
    (tmp_path / f"{'b' * 64}.json").write_text('{"version": 1, "swapped": true}', encoding="utf-8")
    store = TokenizerArtifactStore(tmp_path)
    with pytest.raises(ValidationError) as caught:
        store.load(_profile_with("b" * 64), tokenizers=RecordingTokenizers())
    assert caught.value.code == "tokenizer_profile_mismatch"
    assert store._loaded == {}


def test_a_fifo_is_not_a_tokenizer(tmp_path):
    fifo = tmp_path / f"{'c' * 64}.json"
    os.mkfifo(fifo)
    store = TokenizerArtifactStore(tmp_path)
    with pytest.raises(UnavailableError) as caught:
        store.load(_profile_with("c" * 64), tokenizers=RecordingTokenizers())
    assert caught.value.code == "tokenizer_unavailable"


# ── bounds ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_deadline_is_a_503_not_a_wrong_number(tmp_path):
    profile, _ = build_artifact(tmp_path)
    counter_ = counter(tmp_path, deadline_seconds=0.05)

    class Slow:
        def encode(self, text, add_special_tokens=False):
            time.sleep(0.4)
            return type("Ids", (), {"ids": [0]})()

    counter_.artifacts.load = lambda profile, tokenizers=None: Slow()  # type: ignore[method-assign]
    started = time.monotonic()
    with pytest.raises(UnavailableError) as caught:
        await counter_.count_text(profile, "hi")
    assert caught.value.code == "tokenizer_timeout"
    assert caught.value.status_code == 503
    assert time.monotonic() - started < 0.3


@pytest.mark.asyncio
async def test_a_full_gate_refuses_immediately_instead_of_queueing(tmp_path):
    profile, _ = build_artifact(tmp_path)
    counter_ = counter(tmp_path, concurrency=1, deadline_seconds=5.0)
    inside = threading.Event()
    unblock = threading.Event()
    state = {"now": 0, "peak": 0}
    lock = threading.Lock()

    class Counting:
        def encode(self, text, add_special_tokens=False):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            inside.set()
            unblock.wait(5)
            with lock:
                state["now"] -= 1
            return type("Ids", (), {"ids": [0]})()

    counter_.artifacts.load = lambda profile, tokenizers=None: Counting()  # type: ignore[method-assign]

    first = asyncio.create_task(counter_.count_text(profile, "hi"))
    assert await asyncio.to_thread(inside.wait, 5), "the first count never started"

    started = time.monotonic()
    with pytest.raises(UnavailableError) as caught:
        await counter_.count_text(profile, "hi")
    elapsed = time.monotonic() - started

    assert caught.value.code == "tokenizer_busy"
    assert caught.value.status_code == 503
    assert caught.value.details["retry_after"] == 1
    # Refused, not parked: no waiting for a slot that may never free.
    assert elapsed < 0.2
    assert state["peak"] == 1
    assert counter_.in_flight == 1

    unblock.set()
    await first
    assert counter_.in_flight == 0


@pytest.mark.asyncio
async def test_a_hung_thread_keeps_its_slot_after_the_deadline(tmp_path):
    """The deadline sheds this request; the slot stays held until the thread ends.

    Releasing the slot at timeout would let a hung tokenizer soak up new
    threads forever: each request would time out and each timeout would free a
    slot for the next hung thread.
    """
    profile, _ = build_artifact(tmp_path)
    counter_ = counter(tmp_path, concurrency=1, deadline_seconds=0.05)
    unblock = threading.Event()

    class Hung:
        def encode(self, text, add_special_tokens=False):
            unblock.wait(5)
            return type("Ids", (), {"ids": [0]})()

    counter_.artifacts.load = lambda profile, tokenizers=None: Hung()  # type: ignore[method-assign]

    with pytest.raises(UnavailableError) as caught:
        await counter_.count_text(profile, "hi")
    assert caught.value.code == "tokenizer_timeout"
    assert caught.value.status_code == 503
    assert caught.value.details["retry_after"] == 1

    # Still hung: the next request is refused as busy, not queued behind it.
    with pytest.raises(UnavailableError) as busy:
        await counter_.count_text(profile, "hi")
    assert busy.value.code == "tokenizer_busy"
    assert counter_.in_flight == 1

    unblock.set()
    for _ in range(100):
        if counter_.in_flight == 0:
            break
        await asyncio.sleep(0.01)
    assert counter_.in_flight == 0


def test_both_capacity_codes_carry_retry_after():
    from types import SimpleNamespace

    from app.ai.routes import ai_error_handler

    for code, exc in (
        ("tokenizer_busy", UnavailableError("busy", code="tokenizer_busy")),
        ("tokenizer_timeout", UnavailableError("slow", code="tokenizer_timeout")),
    ):
        request = SimpleNamespace(method="POST", url=SimpleNamespace(path="/api/ai/v1/chat"))
        response = asyncio.run(ai_error_handler(request, exc))
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "1", code


def test_shadow_settings_are_bounded():
    from app.ai.config import AISettings

    settings = AISettings(api_key_pepper="dev")
    assert settings.tokenizer_concurrency == 4
    assert settings.tokenizer_deadline_seconds == 5.0
    assert settings.gateway_unknown_tokenizer == "refuse"
    assert settings.tokenizer_shadow_enabled is True
    from pydantic import ValidationError as PydanticValidationError

    with pytest.raises(PydanticValidationError):
        AISettings(api_key_pepper="dev", tokenizer_concurrency=0)


def test_no_text_keyed_cache_exists():
    """T6 in advance: the only cache key is a content digest of a tokenizer."""
    from app.ai import tokenizer_count

    source = __import__("pathlib").Path(tokenizer_count.__file__).read_text()
    assert "lru_cache" not in source
    store = TokenizerArtifactStore("/tmp/nowhere")
    assert store._loaded == {}
    # The cache is populated by digest; a prompt never reaches a key.
    assert json.dumps(store._loaded) == "{}"
    assert store.path_for("f" * 64).name == f"{'f' * 64}.json"
