"""C5/L2: pull state must never be silently evicted.

The pull store holds live work (parks, claims, queues, frame streams, strikes,
nonces, tickets), so two things have to be true before pull may mount:

* it is a database of its own (``TCDN_AI_REDIS_URL``), not the CDN's cache;
* its ``maxmemory-policy`` is ``noeviction``, verified against the server.

The unit tests use fake clients for each reply shape and policy. The live tests
start real Redis containers with the policy under test, because a fake cannot
prove what a real server answers to ``CONFIG GET`` or what it does when it is
full.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import time
from typing import Self

import pytest

from app.ai.config import AISettings
from app.ai.errors import UnavailableError
from app.ai.mount import decide_ai_mount
from app.ai.pull_frames import PullFrameStream
from app.ai.pull_redis import (
    ACK_SETTING,
    PullRedisPolicyError,
    ensure_pull_redis_policy,
    judge_policy,
    read_maxmemory_policy,
)

CACHE_URL = "redis://cache.internal:6379/0"
PULL_URL = "redis://pull.internal:6379/0"


# ── fake clients ─────────────────────────────────────────────────────────────


class FakeConfigRedis:
    """A client that answers ``CONFIG GET maxmemory-policy`` however told to."""

    def __init__(self, *, policy=None, error=None, shape="list"):
        self.policy = policy
        self.error = error
        self.shape = shape

    async def config_get(self, name):
        assert name == "maxmemory-policy"
        if self.error is not None:
            raise self.error
        if self.shape == "dict":
            return {"maxmemory-policy": self.policy}
        if self.shape == "bytes":
            return [b"maxmemory-policy", self.policy.encode()]
        return ["maxmemory-policy", self.policy]


class NoConfigRedis:
    """A client that exposes no CONFIG path at all (a restricted provider)."""

    async def execute_command(self, *args):
        raise RuntimeError("unknown command 'config'")


def _settings(**updates) -> AISettings:
    base = AISettings(environment="development", api_key_pepper="dev")
    return base.model_copy(update=updates)


# ── the policy verdict ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_noeviction_is_accepted():
    verdict = await ensure_pull_redis_policy(
        FakeConfigRedis(policy="noeviction"), _settings()
    )
    assert verdict.verified is True
    assert verdict.asserted is False
    assert verdict.outcome == "noeviction"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy", ["allkeys-lru", "allkeys-lfu", "allkeys-random", "volatile-lru"]
)
async def test_every_evicting_policy_is_refused_and_named(policy):
    with pytest.raises(PullRedisPolicyError) as caught:
        await ensure_pull_redis_policy(FakeConfigRedis(policy=policy), _settings())
    message = str(caught.value)
    assert "maxmemory-policy" in message
    assert policy in message
    # The refusal must tell an operator what to set, not just what is wrong.
    assert "noeviction" in message


@pytest.mark.asyncio
async def test_a_volatile_policy_is_refused_even_though_every_key_has_a_ttl():
    """A TTL is not a bound on eviction — the claim has one and is still lost."""
    with pytest.raises(PullRedisPolicyError) as caught:
        await ensure_pull_redis_policy(
            FakeConfigRedis(policy="volatile-ttl"), _settings()
        )
    assert "TTL" in str(caught.value)


@pytest.mark.asyncio
async def test_the_dict_reply_shape_is_understood():
    verdict = await ensure_pull_redis_policy(
        FakeConfigRedis(policy="noeviction", shape="dict"), _settings()
    )
    assert verdict.verified is True


@pytest.mark.asyncio
async def test_the_bytes_reply_shape_is_understood():
    verdict = await ensure_pull_redis_policy(
        FakeConfigRedis(policy="noeviction", shape="bytes"), _settings()
    )
    assert verdict.verified is True


@pytest.mark.asyncio
async def test_an_unreadable_policy_refuses_without_the_acknowledgement():
    with pytest.raises(PullRedisPolicyError) as caught:
        await ensure_pull_redis_policy(
            FakeConfigRedis(error=RuntimeError("CONFIG is disabled")), _settings()
        )
    assert caught.value.setting == ACK_SETTING
    assert ACK_SETTING in str(caught.value)


@pytest.mark.asyncio
async def test_an_unreadable_policy_is_accepted_as_an_operator_assertion(caplog):
    with caplog.at_level(logging.WARNING, logger="app.ai.pull_redis"):
        verdict = await ensure_pull_redis_policy(
            FakeConfigRedis(error=RuntimeError("CONFIG is disabled")),
            _settings(redis_noeviction_ack=True),
        )
    assert verdict.verified is False
    assert verdict.asserted is True
    assert verdict.outcome == "asserted"
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "OPERATOR ASSERTION" in messages


@pytest.mark.asyncio
async def test_the_acknowledgement_cannot_override_a_verified_wrong_policy():
    """The ack exists for providers that hide CONFIG, not to paper over a fact."""
    with pytest.raises(PullRedisPolicyError):
        await ensure_pull_redis_policy(
            FakeConfigRedis(policy="allkeys-lru"),
            _settings(redis_noeviction_ack=True),
        )


@pytest.mark.asyncio
async def test_a_client_with_no_config_support_reads_as_unverified():
    assert await read_maxmemory_policy(NoConfigRedis()) is None


def test_judge_policy_is_pure():
    assert judge_policy("noeviction", ack=False).verified is True
    assert judge_policy(None, ack=True).asserted is True
    with pytest.raises(PullRedisPolicyError):
        judge_policy("allkeys-lru", ack=False)


# ── the mount decision ───────────────────────────────────────────────────────


def _decide(env: dict[str, str]):
    return decide_ai_mount(
        "development",
        env=env,
        settings_getter=lambda: _settings(pull_transport_enabled=True),
    )


def test_pull_refuses_the_cdn_cache_url():
    decision = _decide(
        {
            "ENABLE_TCDN_AI": "true",
            "REDIS_URL": CACHE_URL,
            "TCDN_AI_REDIS_URL": CACHE_URL,
        }
    )
    assert decision.enabled is False
    assert decision.reason == "config_refused"
    assert "TCDN_AI_REDIS_URL" in decision.settings
    assert "REDIS_URL" in decision.settings
    assert "same as REDIS_URL" in decision.detail


def test_pull_refuses_a_missing_dedicated_url():
    decision = _decide({"ENABLE_TCDN_AI": "true", "REDIS_URL": CACHE_URL})
    assert decision.enabled is False
    assert "TCDN_AI_REDIS_URL" in decision.settings


def test_pull_mounts_with_a_distinct_dedicated_url():
    decision = _decide(
        {
            "ENABLE_TCDN_AI": "true",
            "REDIS_URL": CACHE_URL,
            "TCDN_AI_REDIS_URL": PULL_URL,
        }
    )
    assert decision.enabled is True
    assert decision.reason == "mounted"


def test_the_dedicated_url_is_read_from_the_settings_too():
    """A test or harness that builds settings directly still gets the check."""
    settings = _settings(
        pull_transport_enabled=True, redis_url="redis://pull.internal:6379/0"
    )
    decision = decide_ai_mount(
        "development",
        env={"ENABLE_TCDN_AI": "true", "REDIS_URL": CACHE_URL},
        settings_getter=lambda: settings,
    )
    assert decision.enabled is True


# ── real Redis containers ────────────────────────────────────────────────────

REDIS_IMAGE = "redis:7.4.2-alpine"
DOCKER = shutil.which("docker")


def _docker_available() -> bool:
    if DOCKER is None:
        return False
    try:
        return (
            subprocess.run(
                [DOCKER, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                timeout=10,
                check=False,
            ).returncode
            == 0
        )
    except Exception:
        return False


requires_docker = pytest.mark.skipif(
    not _docker_available(),
    reason="docker is required for the real-Redis policy lane",
)


class _Container:
    """A throwaway Redis started with the flags under test."""

    def __init__(self, *server_args: str) -> None:
        self.args = server_args
        self.id: str | None = None
        self.url = ""

    def __enter__(self) -> Self:
        run = subprocess.run(
            [
                DOCKER or "docker",
                "run",
                "-d",
                "--rm",
                "-p",
                "127.0.0.1::6379",
                REDIS_IMAGE,
                "redis-server",
                *self.args,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if run.returncode != 0:
            raise RuntimeError(f"docker run failed: {run.stderr.strip()}")
        self.id = run.stdout.strip()
        port = subprocess.run(
            [DOCKER or "docker", "port", self.id, "6379/tcp"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).stdout.strip()
        match = re.search(r":(\d+)$", port)
        if not match:
            raise RuntimeError(f"could not read the mapped port from {port!r}")
        self.url = f"redis://127.0.0.1:{match.group(1)}/0"
        self._wait_ready()
        return self

    def _wait_ready(self, timeout: float = 30.0) -> None:
        """Wait until Redis answers a command, not merely until the port is open.

        A bound port is not a ready server: under load the first ``CONFIG GET``
        right after the TCP accept came back without the setting, and this lane
        failed with ``assert None == 'allkeys-lru'`` (C10/X3 flake, evidenced by
        a full-lane run). PING is the readiness command here.
        """
        import socket

        host, _, rest = self.url.partition("://")[2].partition(":")
        port = int(rest.split("/")[0])
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((host, port), timeout=1) as conn:
                    conn.sendall(b"PING\r\n")
                    if b"PONG" in conn.recv(64):
                        return
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError("redis container never answered PING")

    def __exit__(self, *exc) -> None:
        if self.id:
            subprocess.run(
                [DOCKER or "docker", "kill", self.id],
                capture_output=True,
                timeout=60,
                check=False,
            )


def _client(url: str):
    from redis.asyncio import Redis

    return Redis.from_url(url, decode_responses=False)


@requires_docker
@pytest.mark.asyncio
async def test_a_real_allkeys_lru_instance_is_refused():
    with _Container("--maxmemory-policy", "allkeys-lru") as redis_container:
        client = _client(redis_container.url)
        try:
            assert await read_maxmemory_policy(client) == "allkeys-lru"
            with pytest.raises(PullRedisPolicyError) as caught:
                await ensure_pull_redis_policy(client, _settings())
            assert "allkeys-lru" in str(caught.value)
        finally:
            await client.aclose()


@requires_docker
@pytest.mark.asyncio
async def test_a_real_noeviction_instance_mounts():
    with _Container("--maxmemory-policy", "noeviction") as redis_container:
        client = _client(redis_container.url)
        try:
            verdict = await ensure_pull_redis_policy(client, _settings())
            assert verdict.verified is True
        finally:
            await client.aclose()


@requires_docker
@pytest.mark.asyncio
async def test_a_full_noeviction_instance_fails_the_frame_upload_closed():
    """OOM must be a stable, retryable code — not a 500 and not a lost job."""
    with _Container(
        "--maxmemory",
        "1mb",
        "--maxmemory-policy",
        "noeviction",
    ) as redis_container:
        client = _client(redis_container.url)
        try:
            # Fill the instance so the next write cannot fit. 200 KiB a write,
            # stopping at the first OOM, so the fill itself is not the assertion.
            payload = b"x" * (200 * 1024)
            for index in range(32):
                try:
                    await client.set(f"fill:{index}", payload)
                except Exception:
                    break
            settings = _settings(
                pull_transport_enabled=True, redis_url=redis_container.url
            )
            stream = PullFrameStream(client, settings)
            with pytest.raises(UnavailableError) as caught:
                await stream.append("job-oom", b"\x00" * 1024)
            assert caught.value.code == "pull_frame_store_unavailable"
            assert caught.value.status_code == 503
            # Nothing half-written: a retry starts from a clean stream.
            assert await stream.exists("job-oom") is False
        finally:
            await client.aclose()
