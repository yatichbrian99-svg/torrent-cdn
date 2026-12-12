"""T1: tokenizer profiles are manifest artifacts, and unknown ones are refused.

The point of this module is that a count is only meaningful if the vocabulary
that produced it is provably the one the model was registered with. These tests
pin the verification (every field, every mismatch shape), the registry's
manifest keying, the unknown-profile policy, and the one mount-level refusal
that keeps a wheel-less deployment from serving counts it cannot make.
"""

from __future__ import annotations

import logging
import types

import pytest

from app.ai.config import AISettings
from app.ai.errors import ValidationError
from app.ai.mount import decide_ai_mount
from app.ai.tokenizer_profiles import (
    PROFILE_DOCUMENT_VERSION,
    ProfileRegistry,
    TokenProfile,
    fetch_profile_document,
    profile_hash,
    select_profile,
    verify_profile_document,
)

MANIFEST = "a" * 64
OTHER_MANIFEST = "b" * 64
TOKENIZER_SHA = "c" * 64
TEMPLATE_SHA = "d" * 64


def profile_document(**overrides):
    document = {
        "version": PROFILE_DOCUMENT_VERSION,
        "model_id": "qwen2.5-0.5b",
        "manifest_hash": MANIFEST,
        "tokenizer_id": "qwen2.5:0.23.3",
        "tokenizer_sha256": TOKENIZER_SHA,
        "chat_template_id": "qwen2.5-chatml",
        "chat_template_sha256": TEMPLATE_SHA,
        "max_context": 32768,
    }
    document.update(overrides)
    return document


def verified(**overrides) -> TokenProfile:
    return verify_profile_document(
        profile_document(**overrides),
        model_id="qwen2.5-0.5b",
        manifest_hash=MANIFEST,
    )


def test_a_complete_document_verifies_and_is_stable():
    profile = verified()
    assert profile.model_id == "qwen2.5-0.5b"
    assert profile.max_context == 32768
    assert profile.profile_hash == verified().profile_hash
    assert len(profile.profile_hash) == 64
    # Identity, not description: a different context window is a different
    # profile, so old shadow rows cannot be mistaken for new ones.
    assert verified(max_context=4096).profile_hash != profile.profile_hash


@pytest.mark.parametrize(
    "document",
    [
        pytest.param("a string", id="not_an_object"),
        pytest.param(profile_document(version=99), id="unknown_version"),
        pytest.param(profile_document(model_id="other-model"), id="model_mismatch"),
        pytest.param(profile_document(manifest_hash=OTHER_MANIFEST), id="manifest"),
        pytest.param(profile_document(extra_field="surprise"), id="unknown_field"),
        pytest.param(profile_document(tokenizer_sha256="not-a-hash"), id="bad_hash"),
        pytest.param(profile_document(tokenizer_id="has spaces"), id="bad_id"),
        pytest.param(profile_document(max_context=0), id="context_range"),
        pytest.param(profile_document(max_context=True), id="context_bool"),
    ],
)
def test_every_mismatch_is_the_same_stable_code(document):
    with pytest.raises(ValidationError) as caught:
        if isinstance(document, str):
            verify_profile_document(
                document, model_id="qwen2.5-0.5b", manifest_hash=MANIFEST
            )
        else:
            verify_profile_document(
                document, model_id="qwen2.5-0.5b", manifest_hash=MANIFEST
            )
    assert caught.value.code == "tokenizer_profile_mismatch"


def test_missing_field_is_refused():
    document = profile_document()
    del document["chat_template_sha256"]
    with pytest.raises(ValidationError) as caught:
        verify_profile_document(
            document, model_id="qwen2.5-0.5b", manifest_hash=MANIFEST
        )
    assert caught.value.code == "tokenizer_profile_mismatch"


def test_the_artifact_digest_must_match_the_profile():
    """A verified document is not enough: the bytes must be the bytes."""
    verify_profile_document(
        profile_document(),
        model_id="qwen2.5-0.5b",
        manifest_hash=MANIFEST,
        tokenizer_sha256=TOKENIZER_SHA,
    )
    with pytest.raises(ValidationError) as caught:
        verify_profile_document(
            profile_document(),
            model_id="qwen2.5-0.5b",
            manifest_hash=MANIFEST,
            tokenizer_sha256="e" * 64,
        )
    assert caught.value.code == "tokenizer_profile_mismatch"


def test_registry_keys_on_model_and_manifest():
    registry = ProfileRegistry()
    registry.register_document(profile_document(), manifest_hash=MANIFEST)
    assert registry.resolve("qwen2.5-0.5b", MANIFEST) is not None
    # Re-registered under a new manifest: the old vocabulary must not resolve,
    # or the count would silently keep using weights the model no longer has.
    assert registry.resolve("qwen2.5-0.5b", OTHER_MANIFEST) is None
    # The digest is case-insensitive only where hex is: a manifest is lowercase
    # by construction, and accepting other cases must not widen to other values.
    assert registry.resolve("qwen2.5-0.5b", MANIFEST.upper()) is not None


def test_unknown_profile_policy_is_explicit():
    registry = ProfileRegistry()
    with pytest.raises(ValidationError) as caught:
        select_profile(
            registry,
            model_id="qwen2.5-0.5b",
            manifest_hash=MANIFEST,
            policy="refuse",
        )
    assert caught.value.code == "unknown_tokenizer_profile"
    assert (
        select_profile(
            registry,
            model_id="qwen2.5-0.5b",
            manifest_hash=MANIFEST,
            policy="experimental",
        )
        is None
    )


def test_profile_hash_is_domain_separated():
    """The digest must not be confused with a manifest or ticket hash."""
    from app.ai import crypto
    from app.ai.tokenizer_profiles import PROFILE_HASH_DOMAIN

    profile = verified()
    body = crypto.canonical_json(
        {
            name: getattr(profile, name)
            for name in (
                "model_id",
                "manifest_hash",
                "tokenizer_id",
                "tokenizer_sha256",
                "chat_template_id",
                "chat_template_sha256",
                "max_context",
            )
        }
    )
    assert profile_hash(profile) == crypto.sha256_hex(PROFILE_HASH_DOMAIN + body)
    assert profile_hash(profile) != crypto.sha256_hex(body)


class _FakeResponse:
    def __init__(
        self, content: bytes, status_code: int = 200, host: str = "models.example"
    ):
        self.content = content
        self.status_code = status_code
        self.url = types.SimpleNamespace(host=host)


class _FakeClient:
    def __init__(self, response: _FakeResponse):
        self.response = response
        self.urls: list[str] = []
        self.closed = False

    async def get(self, url: str):
        self.urls.append(url)
        return self.response

    async def aclose(self):
        self.closed = True


def _allow(monkeypatch, host="models.example", ip="203.0.113.9"):
    import app.ai.tokenizer_profiles as module

    monkeypatch.setattr(
        module,
        "validate_url",
        lambda url, allowed_hosts: types.SimpleNamespace(host=host, ip=ip),
    )


@pytest.mark.asyncio
async def test_profile_fetch_is_ssrf_checked_and_size_capped(monkeypatch):
    import json

    _allow(monkeypatch)
    body = json.dumps(profile_document()).encode()
    client = _FakeClient(_FakeResponse(body))

    document = await fetch_profile_document(
        "https://models.example/artifacts",
        model_id="qwen2.5-0.5b",
        allowed_hosts=("models.example",),
        client=client,
    )

    assert document["model_id"] == "qwen2.5-0.5b"
    assert client.urls == [
        "https://models.example/artifacts/qwen2.5-0.5b/tokenizer_profile.json"
    ]
    # Injected client is owned by the caller: it must not be closed under them.
    assert client.closed is False


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(_FakeResponse(b"{}", status_code=404), id="not_found"),
        pytest.param(_FakeResponse(b"{}", host="elsewhere.example"), id="redirect"),
        pytest.param(_FakeResponse(b"x" * (64 * 1024 + 1)), id="too_large"),
        pytest.param(_FakeResponse(b"not json"), id="not_json"),
        pytest.param(_FakeResponse(b'"a string"'), id="not_an_object"),
    ],
)
@pytest.mark.asyncio
async def test_bad_profile_fetches_are_refused(monkeypatch, response):
    _allow(monkeypatch)
    with pytest.raises(ValidationError) as caught:
        await fetch_profile_document(
            "https://models.example/artifacts",
            model_id="qwen2.5-0.5b",
            allowed_hosts=("models.example",),
            client=_FakeClient(response),
        )
    assert caught.value.code == "tokenizer_profile_mismatch"


@pytest.mark.asyncio
async def test_an_invalid_model_id_never_becomes_a_url(monkeypatch):
    _allow(monkeypatch)
    with pytest.raises(ValidationError):
        await fetch_profile_document(
            "https://models.example/artifacts",
            model_id="../../etc/passwd",
            allowed_hosts=("models.example",),
            client=_FakeClient(_FakeResponse(b"{}")),
        )


# ── mount: a wheel-less deployment must not serve counts ────────────────────


def test_mount_refuses_with_an_error_when_the_wheel_is_missing(monkeypatch, caplog):
    monkeypatch.setattr("app.ai.mount.tokenizer_wheel_available", lambda: False)
    settings = AISettings(api_key_pepper="dev")

    with caplog.at_level(logging.ERROR, logger="app.ai.mount"):
        decision = decide_ai_mount(
            "development",
            env={"ENABLE_TCDN_AI": "true"},
            settings_getter=lambda: settings,
        )

    assert decision.enabled is False
    assert decision.reason == "tokenizer_unavailable"
    assert decision.log_level == "error"
    assert "tokenizer" in decision.detail.lower()
    assert any(record.levelno == logging.ERROR for record in caplog.records)


def test_flag_off_never_probes_the_wheel(monkeypatch):
    def explode() -> bool:  # pragma: no cover - must not be called
        raise AssertionError("the tokenizer probe ran with the flag off")

    monkeypatch.setattr("app.ai.mount.tokenizer_wheel_available", explode)
    decision = decide_ai_mount("development", env={})
    assert decision.enabled is False
    assert decision.reason == "flag_off"


def test_present_wheel_mounts_normally(monkeypatch):
    monkeypatch.setattr("app.ai.mount.tokenizer_wheel_available", lambda: True)
    settings = AISettings(api_key_pepper="dev")
    decision = decide_ai_mount(
        "development", env={"ENABLE_TCDN_AI": "true"}, settings_getter=lambda: settings
    )
    assert decision.enabled is True
    assert decision.reason == "mounted"
