"""C4/G2: the pull park pool is per process, so the budget is per process too.

The Dockerfile runs ``gunicorn --workers ${WEB_CONCURRENCY:-1}``; every worker
builds its own dedicated park pool. A budget that fits one worker but not the
fleet exhausts the instance's Redis connection limit under load, and the first
service to be refused is the shared client (tickets, nonces, rate limits). The
mount decision therefore refuses the surface instead of mounting a deployment
that will starve itself.
"""

from __future__ import annotations

import logging

from app.ai.config import AISettings
from app.ai.mount import decide_ai_mount


def _mountable(settings: AISettings) -> AISettings:
    return settings.model_copy(
        update={
            "environment": "development",
            "pull_transport_enabled": True,
            "api_key_pepper": "dev",
        }
    )


def _decide(settings: AISettings, *, workers: str = "1"):
    return decide_ai_mount(
        "development",
        env={
            "ENABLE_TCDN_AI": "true",
            # The CDN's cache and the pull store are different databases; the
            # mount decision refuses pull when they are the same URL (C5/L2).
            "REDIS_URL": "redis://cache.internal:6379/0",
            "TCDN_AI_REDIS_URL": "redis://pull.internal:6379/0",
            "WEB_CONCURRENCY": workers,
        },
        settings_getter=lambda: settings,
    )


def test_the_documented_transport_switch_is_read(monkeypatch):
    monkeypatch.setenv("TCDN_AI_PULL_TRANSPORT", "true")
    assert AISettings().pull_transport_enabled is True
    monkeypatch.setenv("TCDN_AI_PULL_TRANSPORT_ENABLED", "false")
    # Both spellings are accepted; the short documented one wins.
    assert AISettings().pull_transport_enabled is True


def test_budget_property_multiplies_both_pools_by_the_worker_count():
    settings = _mountable(AISettings())
    # 2 * pool * workers + reserve. Both pools live in each process and are the
    # same size (C5 measured that a smaller non-blocking pool starves the park
    # fleet), so the default 20-park pool is 40 per worker plus 10 reserve.
    assert settings.pull_park_pool_size == 20
    assert settings.pull_redis_budget(1) == 50
    assert settings.pull_redis_budget(2) == 90
    assert settings.redis_max_connections == 50
    assert settings.redis_reserved_shared == 10


def test_production_one_worker_fits_the_free_plan_exactly():
    """The defaults must fit the plan production runs on: 50 == 50."""
    settings = _mountable(AISettings())
    assert settings.pull_redis_budget(1) == 50
    assert settings.pull_redis_budget_problem(1) is None


def test_default_pool_fits_one_worker_and_mounts():
    decision = _decide(_mountable(AISettings()))
    assert decision.enabled is True
    assert decision.reason == "mounted"


def test_two_workers_with_the_default_pool_is_refused_by_name(caplog):
    with caplog.at_level(logging.ERROR, logger="app.ai.mount"):
        decision = _decide(_mountable(AISettings()), workers="2")

    assert decision.enabled is False
    assert decision.reason == "config_refused"
    assert "TCDN_AI_PULL_PARK_POOL_SIZE" in decision.settings
    assert "TCDN_AI_REDIS_MAX_CONNECTIONS" in decision.settings
    assert "TCDN_AI_REDIS_RESERVED_SHARED" in decision.settings
    assert "WEB_CONCURRENCY" in decision.settings
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors, decision.detail
    # Names only, never values.
    assert "WEB_CONCURRENCY" in errors[0].getMessage()


def test_a_smaller_pool_fits_the_same_fleet_on_a_bigger_plan():
    # 2 x 20 x 2 workers + 10 reserve = 90, which fits a 90-connection plan and
    # not the default 50.
    settings = _mountable(AISettings(pull_park_pool_size=20, redis_max_connections=90))
    decision = _decide(settings, workers="2")
    assert decision.enabled is True


def test_a_connection_budget_below_two_pools_is_refused():
    # A 40-park pool on the 50-connection plan needs 90; the deployment must be
    # told to shrink the pool instead.
    settings = _mountable(AISettings(pull_park_pool_size=40, redis_max_connections=50))
    decision = _decide(settings, workers="1")
    assert decision.enabled is False
    assert "TCDN_AI_REDIS_RESERVED_SHARED" in decision.settings


def test_a_larger_max_connection_budget_accepts_more_workers():
    # 2 x 20 x 4 workers + 10 reserve = 170, so the budget has to say 170.
    settings = _mountable(AISettings(redis_max_connections=170))
    decision = _decide(settings, workers="4")
    assert decision.enabled is True


def test_budget_is_ignored_when_pull_is_off():
    settings = AISettings(
        environment="development", pull_transport_enabled=False, api_key_pepper="dev"
    )
    decision = _decide(settings, workers="8")
    assert decision.enabled is True


def test_an_unparsable_worker_count_is_treated_as_one(caplog):
    with caplog.at_level(logging.ERROR, logger="app.ai.mount"):
        decision = _decide(_mountable(AISettings()), workers="auto")
    assert decision.enabled is True
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
