# ruff: noqa: F811
"""C4/F5: an unmodified OpenAI client, end to end over the pull transport.

The client is the stock ``openai`` SDK pointed at the coordinator. Nothing in
the test knows about frames, parks or Redis; the worker has no listener. Both a
non-streaming and a streaming completion must settle, record the gateway's own
measurement, run the canonical shadow count, and post the same ledger split.
"""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
from openai import AsyncOpenAI

from tests.test_ai_pull_real_app import real_app  # noqa: F401
from tests.test_ai_pull_worker import _register, _wait_parked

DSN = os.environ.get("TEST_POSTGRES_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
LANE = pytest.mark.skipif(
    not DSN or not REDIS,
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
)

pytestmark = [pytest.mark.asyncio, LANE]

MESSAGES = [{"role": "user", "content": "hello world"}]


def _client(env) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=env.api_key,
        base_url=f"http://127.0.0.1:{env.ports[0]}/v1",
        max_retries=0,
        timeout=30,
    )


async def _settled_rows(env, node_id: str):
    async with env.pool.acquire() as conn:
        return await conn.fetch(
            """SELECT job_id, status, total_micro, input_tokens, output_tokens,
                      shadow_prompt_tokens, shadow_output_tokens,
                      shadow_delta_prompt, shadow_delta_output
               FROM ai_jobs WHERE node_id = $1 ORDER BY created_at""",
            node_id,
        )


async def _gateway_measurements(env, job_ids):
    async with env.pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT job_id, body FROM ai_receipts
               WHERE kind = 'gateway' AND job_id = ANY($1::text[])""",
            list(job_ids),
        )
    return {
        row["job_id"]: (
            json.loads(row["body"]) if isinstance(row["body"], str) else row["body"]
        )
        for row in rows
    }


async def _ledger(env, job_id: str):
    async with env.pool.acquire() as conn:
        return await conn.fetch(
            """SELECT debit_account, credit_account, amount_micro, kind
               FROM ai_ledger_entries WHERE job_id = $1""",
            job_id,
        )


async def test_the_openai_client_is_unaware_of_the_transport(real_app):
    env = real_app
    worker_info = await _register(env)
    worker = _worker(env, worker_info)
    run = asyncio.create_task(worker.run(max_jobs=2))
    client = _client(env)
    try:
        await _wait_parked(env, worker_info.identity.node_id)
        completion = await client.chat.completions.create(
            model=env.model, messages=MESSAGES, max_tokens=16
        )
        assert completion.choices[0].message.content

        await _wait_parked(env, worker_info.identity.node_id)
        stream = await client.chat.completions.create(
            model=env.model, messages=MESSAGES, max_tokens=16, stream=True
        )
        chunks = [chunk async for chunk in stream]
        text = "".join(
            chunk.choices[0].delta.content or "" for chunk in chunks if chunk.choices
        )
        assert text
        await asyncio.wait_for(run, 30)
    finally:
        worker.stop()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        await client.close()

    assert worker.jobs == 2
    assert worker.failures == 0
    rows = await _settled_rows(env, worker_info.identity.node_id)
    assert [row["status"] for row in rows] == ["settled", "settled"]
    job_ids = [row["job_id"] for row in rows]

    measurements = await _gateway_measurements(env, job_ids)
    assert set(measurements) == set(job_ids)
    for row in rows:
        measurement = measurements[row["job_id"]]
        # The gateway counted the completion it delivered; the worker did not
        # price its own job. The lower count wins, so a gateway count above the
        # receipt bills the worker's lower number.
        assert measurement["completion_tokens"] >= row["output_tokens"]
        assert measurement["prompt_tokens"] > 0
        assert measurement["token_frames"] > 0
        # The canonical shadow count ran against the verified profile and is
        # recorded next to the billed count it is compared with.
        assert row["shadow_prompt_tokens"] is not None
        assert row["shadow_output_tokens"] is not None
        assert row["shadow_delta_prompt"] == (
            row["shadow_prompt_tokens"] - measurement["prompt_tokens"]
        )
        assert row["shadow_delta_output"] == (
            row["shadow_output_tokens"] - measurement["completion_tokens"]
        )
        entries = await _ledger(env, row["job_id"])
        assert {entry["kind"] for entry in entries} == {
            "job_compute",
            "job_seeder",
            "job_platform",
        }
        # The three shares are the whole charge: the shadow row changed no money.
        assert sum(entry["amount_micro"] for entry in entries) == row["total_micro"]
        assert row["total_micro"] > 0


def _worker(env, worker_info):
    from app.ai.pull_worker import PullWorker

    return PullWorker(
        agent=worker_info.agent,
        coordinator_url=f"http://127.0.0.1:{env.ports[0]}",
        api_key=env.api_key,
        backoff_base=0.1,
    )


async def _ollama_tag(model: str) -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            response = await client.get("http://127.0.0.1:11434/api/tags")
            response.raise_for_status()
    except httpx.HTTPError:
        return None
    for tag in response.json().get("models", []):
        if tag.get("name") == model or tag.get("model") == model:
            return tag
    return None


async def test_a_real_ollama_engine_through_the_same_client(monkeypatch):
    """The pull path is engine-agnostic: qwen2.5:0.5b when the host has it."""
    from pathlib import Path

    from app.ai.tokenizer_profiles import TokenProfile
    from app.ai.worker import OllamaBackend
    from tests.test_ai_pull_real_app import _boot, _seed, _teardown

    model = "qwen2.5:0.5b"
    tag = await _ollama_tag(model)
    if tag is None:
        pytest.skip("Ollama with qwen2.5:0.5b is not available on this host")
    digest = tag["digest"]

    seed = await _seed()
    env = None
    try:
        async with seed.pool.acquire() as conn:
            await conn.execute("DELETE FROM ai_model_prices WHERE model_id = $1", model)
            await conn.execute("DELETE FROM ai_models WHERE model_id = $1", model)
            await conn.execute(
                """INSERT INTO ai_models
                   (model_id, name, format, manifest_hash, size_bytes,
                    required_vram_gb, allowlisted)
                   VALUES ($1, $1, 'gguf', $2, $3, 8, TRUE)""",
                model,
                digest,
                int(tag.get("size") or 0),
            )
            await conn.execute(
                """INSERT INTO ai_model_prices
                   (model_id, input_micro_per_mtok, output_micro_per_mtok,
                    effective_from)
                   VALUES ($1, 3000000, 6000000, 0)""",
                model,
            )
        artifact = next(Path(seed.artifact_dir).glob("*.json"))
        extra_profile = TokenProfile(
            model_id=model,
            manifest_hash=digest,
            tokenizer_id="synthetic-wordlevel",
            tokenizer_sha256=artifact.stem,
            chat_template_id="qwen2.5-chatml",
            chat_template_sha256="d" * 64,
            max_context=32768,
        )
        seed.profile = json.dumps(
            [json.loads(seed.profile), extra_profile.as_document()]
        )
        # The first Ollama token waits for the model to load; a 1 s idle
        # window is a test artefact, not the shipping 30 s default.
        env = await _boot(seed, count=2, pool_size=4, idle_seconds=60)
        worker_info = await _register(
            env,
            model=model,
            manifest=digest,
            backend=OllamaBackend("http://127.0.0.1:11434"),
        )
        # Warm the engine before the timed call. The first request loads
        # ~400 MB into VRAM; on a busy host that took longer than the client's
        # 30 s timeout in a full-lane run, the client disconnected, the gateway
        # consumer went away and the worker's next upload was refused with
        # pull_backpressure — a test-harness timeout, not a product defect.
        async with httpx.AsyncClient(timeout=180) as warm:
            await warm.post(
                "http://127.0.0.1:11434/api/generate",
                json={"model": model, "prompt": "hi", "stream": False},
            )
        worker = _worker(env, worker_info)
        run = asyncio.create_task(worker.run(max_jobs=1))
        client = AsyncOpenAI(
            api_key=env.api_key,
            base_url=f"http://127.0.0.1:{env.ports[0]}/v1",
            max_retries=0,
            timeout=120,
        )
        try:
            await _wait_parked(env, worker_info.identity.node_id)
            completion = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Say hello in five words."}],
                max_tokens=32,
            )
            assert completion.choices[0].message.content
            await asyncio.wait_for(run, 120)
        finally:
            worker.stop()
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            await client.close()

        assert worker.jobs == 1
        assert worker.failures == 0
        rows = await _settled_rows(env, worker_info.identity.node_id)
        assert [row["status"] for row in rows] == ["settled"]
        row = rows[0]
        assert row["shadow_prompt_tokens"] is not None
        assert row["shadow_output_tokens"] is not None
        measurements = await _gateway_measurements(env, [row["job_id"]])
        assert measurements[row["job_id"]]["token_frames"] > 0
        entries = await _ledger(env, row["job_id"])
        assert {entry["kind"] for entry in entries} == {
            "job_compute",
            "job_seeder",
            "job_platform",
        }
        assert sum(entry["amount_micro"] for entry in entries) == row["total_micro"]
    finally:
        if env is not None:
            await _teardown(seed, env.clients, env.procs)
        else:
            await seed.redis.flushdb()
            await seed.redis.aclose()
            await seed.pool.close()
