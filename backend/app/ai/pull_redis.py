"""Is the pull store safe to rely on? (C5/L2)

The pull transport keeps live work in Redis: a park key that says a node is
waiting, a claim that says a job was handed to it, a queue entry, a frame
stream carrying sealed output, strike counters, nonces and tickets. None of
those is a cache. If Redis evicts one, a job disappears: the node keeps
polling, the coordinator has forgotten the handoff, and the hold sits until the
900 s sweep while the client waits.

A managed Redis defaults to an eviction policy — Render's Key Value service
defaults to ``allkeys_lru``, and the CDN's own ``REDIS_URL`` is a cache where
that policy is correct. Two conclusions follow, and this module enforces both:

* the pull store must be a *separate* database (``TCDN_AI_REDIS_URL``), which
  the mount decision already refuses to accept equal to ``REDIS_URL``;
* its ``maxmemory-policy`` must be ``noeviction``, verified by asking the server
  rather than trusting a deploy screenshot.

Verification is a ``CONFIG GET maxmemory-policy`` at startup. Some managed
providers disable ``CONFIG``; for those, ``TCDN_AI_REDIS_NOEVICTION_ACK=true``
is the documented escape hatch, and it is explicitly an *operator assertion*:
the outcome is logged as unverified so a later incident can see that nobody
proved the policy. It never turns a verified wrong policy into a pass — a
readable ``allkeys-lru`` is refused even with the acknowledgement set.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: The acknowledgement an operator sets when the provider forbids CONFIG.
ACK_SETTING = "TCDN_AI_REDIS_NOEVICTION_ACK"
#: What the check reads, and what a refusal must name.
POLICY_NAME = "maxmemory-policy"
REQUIRED_POLICY = "noeviction"


class PullRedisPolicyError(RuntimeError):
    """The pull store's eviction policy is not safe, so pull must not mount.

    Deliberately not an ``AIError``: this is raised at startup, where the
    correct response is to refuse to boot, not to answer one request with 503.
    """

    def __init__(self, message: str, *, setting: str = ACK_SETTING) -> None:
        super().__init__(message)
        self.setting = setting


@dataclass(frozen=True)
class PolicyVerdict:
    """What the check observed, and whether anybody proved it."""

    #: The reported policy, or ``None`` when the server refused ``CONFIG``.
    policy: str | None
    #: True only when the server reported ``noeviction`` itself.
    verified: bool
    #: True when an unreadable policy was accepted on the operator's assertion.
    asserted: bool

    @property
    def outcome(self) -> str:
        if self.verified:
            return REQUIRED_POLICY
        if self.asserted:
            return "asserted"
        return "unknown"


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


async def read_maxmemory_policy(client: Any) -> str | None:
    """Ask the server for its eviction policy; ``None`` when it will not say.

    ``CONFIG GET`` returns a flat ``[name, value]`` list on Redis 7 and a dict on
    some clients; both shapes are accepted. Any failure — a disabled command, a
    client without ``config_get``, an unreachable server — is reported as
    ``None`` ("could not verify") rather than guessed at.
    """
    config_get = getattr(client, "config_get", None)
    try:
        if config_get is not None:
            reply = await config_get(POLICY_NAME)
        else:  # pragma: no cover - redis-py exposes config_get
            reply = await client.execute_command("CONFIG", "GET", POLICY_NAME)
    except Exception as exc:
        logger.warning(
            "tcdn-ai pull: could not read %s (%s) — the eviction policy is "
            "unverified on this deployment",
            POLICY_NAME,
            type(exc).__name__,
        )
        return None
    if reply is None:
        return None
    if isinstance(reply, dict):
        for name, value in reply.items():
            if _decode(name).lower() == POLICY_NAME:
                return _decode(value).strip().lower()
        return None
    if isinstance(reply, (list, tuple)) and len(reply) >= 2:
        return _decode(reply[1]).strip().lower()
    return None


def judge_policy(policy: str | None, *, ack: bool) -> PolicyVerdict:
    """Decide whether ``policy`` lets pull mount, or raise naming the setting."""
    if policy is None:
        if ack:
            logger.warning(
                "tcdn-ai pull: %s could not be read; continuing because %s=true. "
                "That is an OPERATOR ASSERTION that the pull store runs "
                "maxmemory-policy %s — not a verified fact.",
                POLICY_NAME,
                ACK_SETTING,
                REQUIRED_POLICY,
            )
            return PolicyVerdict(policy=None, verified=False, asserted=True)
        raise PullRedisPolicyError(
            "the pull store's eviction policy could not be read (CONFIG GET "
            f"{POLICY_NAME} was refused or failed). The pull transport refuses "
            f"to mount because an evicted park or claim loses a live job. Set "
            f"{POLICY_NAME} to {REQUIRED_POLICY} on the pull Redis, or, if this "
            f"provider does not allow CONFIG, set {ACK_SETTING}=true to assert it",
            setting=ACK_SETTING,
        )
    if policy == REQUIRED_POLICY:
        logger.info("tcdn-ai pull: pull store reports %s=%s", POLICY_NAME, policy)
        return PolicyVerdict(policy=policy, verified=True, asserted=False)
    if policy.startswith("volatile-"):
        # A TTL is not a bound on eviction: volatile-lru/ttl discard keys BEFORE
        # they expire once maxmemory is reached, and a parked node's claim has a
        # 900 s life. "Every key has a TTL" therefore does not make this safe,
        # which is why the check refuses rather than inspecting key TTLs.
        reason = (
            f"{POLICY_NAME} is {policy!r}: even keys with a TTL are evicted "
            "before they expire once maxmemory is reached, and a pull claim "
            "lives for up to TCDN_AI_CLAIM_TTL_SECONDS"
        )
    else:
        reason = (
            f"{POLICY_NAME} is {policy!r}: under memory pressure Redis will "
            "evict a park, claim, queue entry or frame stream, and the job it "
            "belongs to is lost"
        )
    raise PullRedisPolicyError(
        f"the pull store is not safe for pull state. {reason}. Set "
        f"{POLICY_NAME} {REQUIRED_POLICY} on the TCDN_AI_REDIS_URL instance "
        "(the CDN's own REDIS_URL is a cache and is not used for pull state)",
        setting=POLICY_NAME,
    )


async def ensure_pull_redis_policy(client: Any, settings: Any) -> PolicyVerdict:
    """The startup gate: verify, or accept a documented assertion."""
    policy = await read_maxmemory_policy(client)
    return judge_policy(policy, ack=bool(settings.redis_noeviction_ack))


async def probe_pull_redis(settings: Any) -> PolicyVerdict:
    """Connect to ``TCDN_AI_REDIS_URL``, verify the policy, close the client."""
    from redis.asyncio import Redis

    client = Redis.from_url(
        settings.pull_redis_url(),
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    try:
        return await ensure_pull_redis_policy(client, settings)
    finally:
        close = getattr(client, "aclose", None) or getattr(client, "close", None)
        if close is not None:
            try:
                result = close()
                if hasattr(result, "__await__"):
                    await result
            except Exception:  # closing must never mask the verdict
                logger.debug("tcdn-ai pull: closing the policy probe failed")
