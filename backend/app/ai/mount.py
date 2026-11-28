"""Does this deployment mount the TCDN-AI surface, and if not, why?

``app/main.py`` used to answer that question inline, at import time, by calling
``get_ai_settings()`` and swallowing every exception at DEBUG. The consequences
were the two halves of audit V-12 and C1/C2:

* with the flag off, a production CDN still constructed the AI config before
  checking the flag, so an AI-only validation failure was raised and swallowed;
* with the flag on and a broken config, the deployment went dark with **no**
  operator-visible reason — the API was simply absent.

The decision is now one pure function over (flag, environment, settings), so
the matrix can be tested without booting the CDN, and a refusal is an ERROR that
names the setting to fix — never its value.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from .config import (
    AISettings,
    ai_flag_enabled,
    get_ai_settings,
    tokenizer_wheel_available,
)

logger = logging.getLogger("app.ai.mount")

MountReason = Literal["flag_off", "mounted", "config_refused", "tokenizer_unavailable"]

#: Settings that can appear in a refusal. Only the *name* is ever logged: the
#: exception text may quote a value (``environment is 'staging'``), and a value
#: can be a secret.
_SETTING_PATTERN = re.compile(r"\b(?:REDIS_URL|TCDN_AI_[A-Z0-9_]+)\b")


@dataclass(frozen=True)
class AIMountDecision:
    """The outcome plus everything an observer needs, without a side effect."""

    enabled: bool
    reason: MountReason
    #: Environment variable names to fix, in the order they were reported.
    settings: tuple[str, ...] = ()
    #: ``none`` for a clean flag-off boot, ``error`` for a refusal, and
    #: ``warning`` for a mounted-but-degraded deployment.
    log_level: Literal["none", "warning", "error"] = "none"
    #: Safe to publish: setting names and fixed phrases, never values.
    detail: str = ""


def _web_concurrency(source: Mapping[str, str]) -> int:
    """The worker count gunicorn will actually start (Dockerfile default 1).

    An unparsable value falls back to 1 rather than refusing boot: gunicorn
    itself would refuse the same value, and guessing high here would take the
    whole AI surface down for a typo in an unrelated variable.
    """
    raw = str(source.get("WEB_CONCURRENCY", "1")).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


def _settings_named_in(message: str) -> tuple[str, ...]:
    seen: list[str] = []
    for name in _SETTING_PATTERN.findall(message):
        if name not in seen:
            seen.append(name)
    return tuple(seen)


def _unmet_mount_settings(settings: AISettings, host_env: str) -> tuple[str, ...]:
    """Why a *valid* config still must not be mounted on this host."""
    if host_env == "production":
        if settings.environment != "production":
            return ("TCDN_AI_ENVIRONMENT",)
        if not settings.has_secret_source:
            return (
                "TCDN_AI_COORDINATOR_KEY_FILE",
                "TCDN_AI_COORDINATOR_KEYRING_JSON",
                "TCDN_AI_API_KEY_PEPPER",
            )
    return ("TCDN_AI_ENVIRONMENT",)


def decide_ai_mount(
    host_env: str,
    *,
    env: Mapping[str, str] | None = None,
    settings_getter: Callable[[], AISettings] = get_ai_settings,
) -> AIMountDecision:
    """Decide whether to mount ``/api/ai/v1`` on a host in ``host_env``.

    Order matters: the flag is read **first**, so a flag-off deployment never
    constructs or validates AI settings at all. That is what keeps an AI-only
    requirement from touching a CDN boot.

    * flag off → disabled, no log line (not even at debug: there is nothing to
      say, and the CDN's own logs should stay quiet);
    * flag on, settings refused → disabled + ERROR naming the setting(s);
    * flag on, production host with a development AI environment or no secret
      source → disabled + ERROR naming the setting(s);
    * flag on, production, per-process state explicitly accepted → enabled +
      WARNING (the coordinator logs the same posture at ERROR when it is built);
    * otherwise → enabled.
    """
    source = os.environ if env is None else env
    if not ai_flag_enabled(source):
        return AIMountDecision(enabled=False, reason="flag_off")

    try:
        settings = settings_getter()
    except Exception as exc:
        names = _settings_named_in(str(exc))
        detail = (
            "TCDN-AI is enabled but its configuration was refused, so the API "
            f"stays unmounted. Fix {', '.join(names) or 'the TCDN-AI configuration'} "
            f"({type(exc).__name__})"
        )
        logger.error("%s", detail)
        return AIMountDecision(
            enabled=False,
            reason="config_refused",
            settings=names,
            log_level="error",
            detail=detail,
        )

    if not settings.is_ai_enabled_for_host(host_env, env=source):
        names = _unmet_mount_settings(settings, host_env)
        detail = (
            "TCDN-AI is enabled but this host cannot mount it, so the API stays "
            f"unmounted. Fix {', '.join(names)}"
        )
        logger.error("%s", detail)
        return AIMountDecision(
            enabled=False,
            reason="config_refused",
            settings=names,
            log_level="error",
            detail=detail,
        )

    # Canonical token counting is part of the billing path, so a deployment
    # that cannot count must not serve: the wheel is pinned in requirements.lock
    # and importing it lazily keeps it out of CDN boot, but silently counting
    # nothing (or with a different vocabulary) would be worse than not mounting.
    # STARTUP only, and only with the flag on: a CDN deployment never probes it.
    if not tokenizer_wheel_available():
        detail = (
            "TCDN-AI is enabled but the canonical tokenizer package is not "
            "installed, so the API stays unmounted. Install the pinned "
            "'tokenizers' wheel for this deployment's Python version and platform"
        )
        logger.error("%s", detail)
        return AIMountDecision(
            enabled=False,
            reason="tokenizer_unavailable",
            settings=(),
            log_level="error",
            detail=detail,
        )

    # Pull transport is cross-instance by construction: a park key, its queue
    # and the nonce cache are read by a different replica than the one that
    # wrote them. Without a shared Redis there is no correct single-process
    # fallback (two processes would each believe they own the park), so a
    # deployment that turns it on without REDIS_URL must not mount AI at all.
    if settings.pull_transport_enabled and not str(source.get("REDIS_URL", "")).strip():
        detail = (
            "TCDN-AI pull transport is enabled but REDIS_URL is not set, so the "
            "API stays unmounted. Fix TCDN_AI_PULL_TRANSPORT or REDIS_URL"
        )
        logger.error("%s", detail)
        return AIMountDecision(
            enabled=False,
            reason="config_refused",
            settings=("TCDN_AI_PULL_TRANSPORT", "REDIS_URL"),
            log_level="error",
            detail=detail,
        )

    # The pull store is not a cache: a park key, a claim, a queue entry or a
    # frame stream that Redis evicts is a job that silently disappears. It must
    # therefore be its own database, with a policy that never evicts, distinct
    # from the CDN's REDIS_URL (whose keys are caches and whose managed default
    # on Render is allkeys_lru). Equality is refused rather than namespaced:
    # a shared instance with allkeys-lru evicts pull state under pressure no
    # matter which prefix it carries.
    if settings.pull_transport_enabled:
        pull_url = settings.pull_redis_url(source)
        if not pull_url:
            detail = (
                "TCDN-AI pull transport is enabled but TCDN_AI_REDIS_URL is not "
                "set, so the API stays unmounted. Fix TCDN_AI_REDIS_URL (a Redis "
                "instance with maxmemory-policy noeviction, separate from REDIS_URL)"
            )
            logger.error("%s", detail)
            return AIMountDecision(
                enabled=False,
                reason="config_refused",
                settings=("TCDN_AI_PULL_TRANSPORT", "TCDN_AI_REDIS_URL"),
                log_level="error",
                detail=detail,
            )
        if pull_url == str(source.get("REDIS_URL", "")).strip():
            detail = (
                "TCDN-AI pull transport is enabled but TCDN_AI_REDIS_URL is the "
                "same as REDIS_URL, so the API stays unmounted. Fix "
                "TCDN_AI_REDIS_URL: pull state (parks, claims, frame streams) "
                "must not share a database whose policy may evict it"
            )
            logger.error("%s", detail)
            return AIMountDecision(
                enabled=False,
                reason="config_refused",
                settings=("TCDN_AI_REDIS_URL", "REDIS_URL"),
                log_level="error",
                detail=detail,
            )

    # Park connections are per process. ``pull_park_pool_size`` workers-times
    # over, plus the shared client's reserve, must fit the instance cap; the
    # first traffic refused when it does not is tickets and nonces, so the
    # deployment is refused at mount instead (C4/G2).
    if settings.pull_transport_enabled:
        workers = _web_concurrency(source)
        problem = settings.pull_redis_budget_problem(workers)
        if problem is not None:
            detail = (
                "TCDN-AI pull transport does not fit this deployment's Redis "
                f"connection budget, so the API stays unmounted. {problem}"
            )
            logger.error("%s", detail)
            return AIMountDecision(
                enabled=False,
                reason="config_refused",
                settings=(
                    "TCDN_AI_PULL_PARK_POOL_SIZE",
                    "TCDN_AI_REDIS_RESERVED_SHARED",
                    "TCDN_AI_REDIS_MAX_CONNECTIONS",
                    "WEB_CONCURRENCY",
                ),
                log_level="error",
                detail=detail,
            )

    if settings.is_production and settings.in_process_stores_allowed:
        detail = (
            "TCDN-AI is mounted with per-process nonce/replay/rate-limit state "
            "because TCDN_AI_ALLOW_IN_PROCESS_STORES=true; this is safe for a "
            "single coordinator instance only"
        )
        logger.warning("%s", detail)
        return AIMountDecision(
            enabled=True,
            reason="mounted",
            settings=("TCDN_AI_ALLOW_IN_PROCESS_STORES",),
            log_level="warning",
            detail=detail,
        )

    return AIMountDecision(enabled=True, reason="mounted")
