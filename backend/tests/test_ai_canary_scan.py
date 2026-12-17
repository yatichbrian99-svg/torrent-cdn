"""Environment-wide canary scan (checklist 5.7).

One canary request through the real gateway, then a scan of everything the
coordinator kept, every log line the request produced, and a directory of files.
The second test plants the canary in a file to prove the scanner is not vacuous.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict

import pytest

from app.ai.gateway import ChatRequest, Gateway
from scripts.canary_scan import scan_paths, scan_tree
from tcdn_ai_sdk.protocol import FINAL_FRAME, decode_frames

CANARY = "CANARY-7f3c-prompt-marker-91b2"


def _snapshot(store) -> dict:
    """Everything the in-memory store holds, as a plain structure to scan.

    This is the stand-in for "every text column of every table": the same
    objects Postgres would persist (jobs, receipts, audit rows, verification
    rows, ledger entries, node records, control rows).
    """
    return {
        "jobs": [asdict(job) for job in store.jobs.values()],
        "receipts": list(store.receipts.values()),
        "acks": [value for key, value in store.receipts.items() if key[1] == "client"],
        "audit_log": store.audit_log,
        "verifications": [asdict(row) for row in store.verifications.values()],
        "ledger": [asdict(entry) for entry in store.ledger.entries],
        "nodes": [asdict(node) for node in store.nodes.values()],
        "shadow": store.shadow,
        "controls": store.controls,
        "payouts": store.payouts,
        "transfers": store.transfers,
    }


def _transport(agent, receipts: list[dict]):
    async def transport(url: str, payload: dict):
        frames = await agent.process(payload)
        parsed, _ = decode_frames(frames)
        for frame in parsed:
            if frame.kind == FINAL_FRAME:
                receipts.append(json.loads(frame.body.decode("utf-8")))
        yield frames

    return transport


@pytest.mark.asyncio
async def test_the_prompt_reaches_the_answer_but_not_the_coordinator_state(
    ai_env, ai_worker_factory, caplog, tmp_path
):
    caplog.set_level(logging.DEBUG)
    worker = await ai_worker_factory()
    receipts: list[dict] = []
    gateway = Gateway(ai_env.coordinator, transport=_transport(worker, receipts))
    request = ChatRequest(
        model=ai_env.model.model_id,
        messages=[{"role": "user", "content": f"repeat this marker: {CANARY}"}],
        max_tokens=24,
        temperature=0.0,
        top_p=1.0,
        stop=[],
        stream=False,
        include_usage=False,
    )

    stream = await gateway.open(ai_env.auth, request)
    result = await gateway.complete(ai_env.auth, stream)

    # Control: the marker really did travel through the request/response, so the
    # absence below is a property of the storage path, not of the canary.
    assert CANARY in result.text

    state_findings = scan_tree(_snapshot(ai_env.store), CANARY)
    assert state_findings == [], f"canary persisted at: {state_findings}"

    # The operator-visible log is where a prompt most often leaks by accident.
    assert CANARY not in caplog.text

    # And a work directory that only holds this run's scratch files.
    scratch = tmp_path / "worker.log"
    scratch.write_text("job placed node=... tokens=...\n")
    assert scan_paths([tmp_path], CANARY.encode()) == []


def test_the_scanner_finds_a_planted_canary(tmp_path):
    """Vacuity control: the same scan does report a real leak."""
    (tmp_path / "leak.log").write_text(f'payload={{"prompt": "{CANARY}"}}\n')
    (tmp_path / "clean.log").write_text("nothing interesting here\n")
    findings = scan_paths([tmp_path], CANARY.encode())
    assert len(findings) == 1
    assert findings[0]["path"].endswith("leak.log")
    assert findings[0]["offsets"] == [findings[0]["offsets"][0]]


def test_the_scanner_ignores_binary_media(tmp_path):
    """A marker inside a JPEG is not a prompt-storage leak; don't read it."""
    (tmp_path / "frame.jpg").write_bytes(b"\xff\xd8\xff" + CANARY.encode())
    assert scan_paths([tmp_path], CANARY.encode()) == []


@pytest.mark.asyncio
async def test_shadow_counting_persists_counts_and_never_text(
    ai_env, ai_worker_factory, caplog, tmp_path, monkeypatch
):
    """T6: the new counting path keeps numbers and no prompt or completion.

    The prompt and the completion both carry the canary, so the scan is not
    vacuous: what it proves is that the counter's only persisted state is a
    digest-keyed tokenizer artifact and integer counts.
    """
    import hashlib

    from app.ai.tokenizer_count import TokenCounter, TokenizerArtifactStore
    from app.ai.tokenizer_profiles import TokenProfile

    caplog.set_level(logging.DEBUG)

    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    tokenizer = Tokenizer(WordLevel(vocab={"<unk>": 0}, unk_token="<unk>"))
    tokenizer.pre_tokenizer = Whitespace()
    blob = tokenizer.to_str()
    sha = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    (tmp_path / f"{sha}.json").write_text(blob, encoding="utf-8")
    profile = TokenProfile(
        model_id=ai_env.model.model_id,
        manifest_hash=ai_env.model.manifest_hash,
        tokenizer_id="synthetic-wordlevel",
        tokenizer_sha256=sha,
        chat_template_id="qwen2.5-chatml",
        chat_template_sha256="d" * 64,
        max_context=4096,
    )
    ai_env.coordinator.tokenizer_profiles.register(profile)
    counter = TokenCounter(TokenizerArtifactStore(tmp_path))
    ai_env.coordinator.tokenizers = counter

    worker = await ai_worker_factory()
    receipts: list[dict] = []
    gateway = Gateway(ai_env.coordinator, transport=_transport(worker, receipts))
    request = ChatRequest(
        model=ai_env.model.model_id,
        messages=[{"role": "user", "content": f"repeat this marker: {CANARY}"}],
        max_tokens=24,
        temperature=0.0,
        top_p=1.0,
        stop=[],
        stream=False,
        include_usage=False,
    )

    stream = await gateway.open(ai_env.auth, request)
    result = await gateway.complete(ai_env.auth, stream)
    assert CANARY in result.text

    # The shadow row is counts and identity only.
    shadow = ai_env.store.shadow[stream.job_id]
    assert set(shadow) == {
        "tokenizer_id",
        "profile_hash",
        "shadow_prompt_tokens",
        "shadow_delta_prompt",
        "shadow_output_tokens",
        "shadow_delta_output",
    }
    assert all(
        isinstance(value, int)
        for key, value in shadow.items()
        if key.startswith("shadow_")
    )

    assert scan_tree(_snapshot(ai_env.store), CANARY) == []
    assert CANARY not in caplog.text

    # No text-keyed cache: the only keys the counter holds are digests.
    assert set(counter.artifacts._loaded) == {sha}
    assert all(len(key) == 64 for key in counter.artifacts._loaded)
    assert CANARY not in repr(counter.artifacts._loaded)

    # And even a counting failure mentions only its code: the exception text,
    # if it ever carried a prompt, is not copied into the audit row or the log.
    async def explode(*args, **kwargs):
        raise RuntimeError(f"counter failed while reading {CANARY}")

    monkeypatch.setattr(counter, "count_prompt", explode)
    failed = await gateway.open(ai_env.auth, request)
    await failed.events.aclose()

    assert CANARY not in caplog.text
    errors = [
        entry
        for entry in ai_env.store.audit_log
        if entry["event"] == "tokenizer.shadow_error"
    ]
    assert errors
    assert all(CANARY not in json.dumps(entry, default=str) for entry in errors)
