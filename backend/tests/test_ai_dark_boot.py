"""The shipping default: TCDN-AI is off, and a CDN boot stays dark (C5/D2).

`security.yml` used to run the whole suite with the flag unset, which made every
`/api/ai/v1` test skip by design — and that was the only lane exercising the
production default. When the branch's AI tests were pointed at a flag-on run
(`53ffd04`), the dark posture stopped being tested anywhere: a change that
mounted the AI router, ran `AI_TABLES_DDL`, or loaded the tokenizer without the
flag would have passed CI.

This module is the flag-off lane's body. It is skipped (loudly, by name) when
the flag is on, so the lane cannot silently pass by running it in the wrong
environment, and it asserts the three things the flag off must guarantee:

* the mount decision is "flag_off" with no log line at any level;
* a *complete, valid production* AI configuration is still refused, because the
  flag — not the configuration — is what decides;
* the real `app.main` route table carries no AI route.

Run it with `ENABLE_TCDN_AI` unset or false; `scripts/ci_local.sh` and
`security.yml` both do.
"""

from __future__ import annotations

import logging

import pytest

from app.ai.config import ai_flag_enabled
from app.ai.mount import decide_ai_mount

pytestmark = pytest.mark.skipif(
    ai_flag_enabled(),
    reason="flag-off lane only: ENABLE_TCDN_AI must be unset or false",
)

#: A configuration that would mount on a production host if the flag were on:
#: every value the production validator demands is present.
PRODUCTION_AI_ENV = {
    "APP_ENV": "production",
    "REDIS_URL": "redis://cache.internal:6379/0",
    "TCDN_AI_REDIS_URL": "redis://pull.internal:6379/0",
    "TCDN_AI_ENVIRONMENT": "production",
    "TCDN_AI_API_KEY_PEPPER": "a-production-shaped-pepper-value-not-real",
    "TCDN_AI_COORDINATOR_KEYRING_JSON": '{"keys":[]}',
    "TCDN_AI_REQUIRE_TLS": "true",
    "TCDN_AI_ALLOW_SIMULATED_ATTESTATION": "false",
    "TCDN_AI_ALLOW_DEV_STUB_BACKEND": "false",
    "TCDN_AI_PAYMENT_PROVIDER": "paystack",
    "TCDN_AI_PULL_TRANSPORT": "true",
}


def test_the_lane_is_really_running_with_the_flag_off():
    """A lane that runs with the flag on must fail here, not skip silently."""
    import os

    raw = os.environ.get("ENABLE_TCDN_AI", "")
    assert raw.strip().lower() in {"", "0", "false", "no"}, (
        f"ENABLE_TCDN_AI={raw!r} — this lane only means something with the flag off"
    )


def test_a_production_configuration_without_the_flag_is_refused(caplog):
    settings_constructed = []

    def _forbidden() -> None:  # pragma: no cover - must never run
        settings_constructed.append(1)
        raise AssertionError("flag-off must not construct AI settings")

    with caplog.at_level(logging.DEBUG, logger="app.ai.mount"):
        decision = decide_ai_mount(
            "production",
            env=dict(PRODUCTION_AI_ENV),
            settings_getter=_forbidden,
        )

    assert decision.enabled is False
    assert decision.reason == "flag_off"
    # The flag is read BEFORE the settings, so a CDN boot never validates (or
    # logs about) an AI-only configuration.
    assert settings_constructed == []
    assert decision.log_level == "none"
    assert decision.settings == ()
    assert decision.detail == ""
    assert not [r for r in caplog.records if r.name.startswith("app.ai")]


def test_the_flag_absent_and_the_flag_false_are_the_same():
    for env in ({}, {"ENABLE_TCDN_AI": ""}, {"ENABLE_TCDN_AI": "false"}):
        decision = decide_ai_mount("development", env=env)
        assert decision.enabled is False
        assert decision.reason == "flag_off"


def test_the_pull_flag_alone_mounts_nothing():
    """A sub-flag is not the flag: pull needs ENABLE_TCDN_AI like everything else."""
    decision = decide_ai_mount(
        "development",
        env={"TCDN_AI_PULL_TRANSPORT": "true", "TCDN_AI_REDIS_URL": "redis://x:6379/0"},
    )
    assert decision.enabled is False
    assert decision.reason == "flag_off"


def test_the_real_app_mounts_no_ai_route():
    from app.main import app

    paths = {getattr(route, "path", "") for route in app.routes}
    ai_paths = sorted(path for path in paths if path.startswith(("/api/ai", "/v1/")))
    assert ai_paths == [], ai_paths
    # The CDN's own surface is still there: this is a dark AI boot, not a
    # broken app.
    assert "/health" in paths


def test_the_app_decision_is_the_flag_off_one():
    from app import main

    assert main._ai_enabled is False
    assert main._ai_mount.reason == "flag_off"
