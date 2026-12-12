"""Where the coordinator's short-lived state lives, and what it says about it.

The finding (audit V-12): ticket replay caches, attestation nonces, rate-limit
buckets and the daily verification counter fell back to per-process state
silently. Nothing was logged, nothing was reported, and the only symptom was
behaviour that looks like a bug: a second coordinator rejects a nonce the first
one issued, a ticket is claimable on both, each instance allows the full quota.

These tests pin the fix:

* a production deployment with neither Redis nor an explicit opt-in refuses to
  boot, and refuses to construct a coordinator even if settings were built some
  other way;
* the opt-in exists, is explicit, and turns per-process state into a loud
  posture (ERROR log, at least a real limiter) rather than a silent one;
* a Redis client that cannot be wrapped is logged at ERROR, not swallowed;
* development and tests keep their current behaviour (per-process, no Redis);
* ``/status`` publishes the posture and the runtime failure counters, so an
  operator can answer "are the replay caches shared?" without a shell.
"""

from __future__ import annotations

import logging

import pytest

from app.ai import status as status_mod
from app.ai.config import AISettings
from app.ai.keyring import KeyRing
from app.ai.ratelimit import MemoryRateLimiter, NoOpRateLimiter, RedisRateLimiter
from app.ai.service import Coordinator


def _prod_settings(**overrides) -> AISettings:
    base = {
        "environment": "production",
        "require_tls": True,
        "allow_simulated_attestation": False,
        "allow_dev_stub_backend": False,
        "payment_provider": "paystack",
        "api_key_pepper": "prod-pepper",
        "coordinator_key_file": "/run/secrets/tcdn-ai-keys.json",
    }
    base.update(overrides)
    return AISettings(**base)


def _dev_settings(**overrides) -> AISettings:
    base = {
        "environment": "development",
        "api_key_pepper": "unit-test-pepper",
        "rate_limit_per_minute": 600,
        "rate_limit_burst": 600,
    }
    base.update(overrides)
    return AISettings(**base)


def _coordinator(settings: AISettings, *, redis_client=None) -> Coordinator:
    return Coordinator(
        store=object(),  # never touched: this is about construction only
        keyring=KeyRing.generate("posture-test"),
        settings=settings,
        payment_provider=object(),
        redis_client=redis_client,
    )


class TestProductionGate:
    @pytest.fixture(autouse=True)
    def _flag_on(self, monkeypatch):
        # These rules bind only when the feature is on. Do not make the result
        # depend on whether the developer/CI shell exported the flag.
        monkeypatch.setenv("ENABLE_TCDN_AI", "true")

    def test_boot_is_refused_without_redis_or_opt_in(self, monkeypatch):
        monkeypatch.delenv("REDIS_URL", raising=False)
        with pytest.raises(ValueError) as excinfo:
            _prod_settings()
        message = str(excinfo.value)
        assert "REDIS_URL" in message
        assert "TCDN_AI_ALLOW_IN_PROCESS_STORES" in message

    def test_redis_url_satisfies_the_gate(self, monkeypatch):
        monkeypatch.setenv("REDIS_URL", "redis://cache.internal:6379/0")
        settings = _prod_settings()
        assert settings.in_process_stores_allowed is False

    def test_explicit_opt_in_satisfies_the_gate(self, monkeypatch):
        monkeypatch.delenv("REDIS_URL", raising=False)
        settings = _prod_settings(allow_in_process_stores=True)
        assert settings.in_process_stores_allowed is True

    def test_explicit_opt_out_is_honoured_even_with_redis(self, monkeypatch):
        # An operator can be strict: Redis configured, but the environment is
        # still expected to be shared-only. (The runtime keeps using Redis.)
        monkeypatch.setenv("REDIS_URL", "redis://cache.internal:6379/0")
        settings = _prod_settings(allow_in_process_stores=False)
        assert settings.in_process_stores_allowed is False

    def test_development_default_is_per_process(self, monkeypatch):
        monkeypatch.delenv("REDIS_URL", raising=False)
        assert _dev_settings().in_process_stores_allowed is True

    def test_coordinator_refuses_per_process_state_in_production(self, monkeypatch):
        # Settings can be built outside the validator (a script, a future entry
        # point). The coordinator is the second gate.
        monkeypatch.setenv("REDIS_URL", "redis://cache.internal:6379/0")
        settings = _prod_settings()
        with pytest.raises(RuntimeError) as excinfo:
            _coordinator(settings, redis_client=None)
        assert "TCDN_AI_ALLOW_IN_PROCESS_STORES" in str(excinfo.value)


class TestTheGateIsScopedToTheFeature:
    """The V-12 rule binds only when TCDN-AI is actually switched on.

    A CDN deployment that never mounts ``/api/ai/v1`` must not be refused a boot
    because an AI-only requirement is unmet. The rule still refuses a
    flag-on production deployment with no shared store — the case it exists
    for.
    """

    def test_flag_off_production_does_not_require_redis(self, monkeypatch):
        monkeypatch.delenv("ENABLE_TCDN_AI", raising=False)
        monkeypatch.delenv("REDIS_URL", raising=False)
        settings = _prod_settings()
        # No boot refusal, and the property still reports the honest default.
        assert settings.is_production is True
        assert settings.in_process_stores_allowed is False

    def test_flag_on_production_still_requires_redis(self, monkeypatch):
        monkeypatch.setenv("ENABLE_TCDN_AI", "true")
        monkeypatch.delenv("REDIS_URL", raising=False)
        with pytest.raises(ValueError, match="REDIS_URL"):
            _prod_settings()

    def test_flag_reader_agrees_with_the_mount_rule(self, monkeypatch):
        from app.ai.config import ai_flag_enabled

        monkeypatch.setenv("ENABLE_TCDN_AI", "yes")
        assert ai_flag_enabled() is True
        assert (
            AISettings(environment="development").is_ai_enabled_for_host("production")
            is False
        )  # AI env is still development: production stays unmounted


class TestPosture:
    def test_development_without_redis_stays_in_process_and_says_so(self, caplog):
        with caplog.at_level(logging.WARNING, logger="app.ai.service"):
            coordinator = _coordinator(_dev_settings())
        posture = coordinator.store_posture
        assert posture.nonce_store == "in-process"
        assert posture.replay_cache == "in-process"
        assert posture.rate_limiter == "in-process (no-op)"
        assert posture.verification_counter == "in-process"
        assert posture.shared is False
        assert isinstance(coordinator._rate_limiter, NoOpRateLimiter)
        assert any(
            record.levelno == logging.WARNING and "no Redis" in record.getMessage()
            for record in caplog.records
        )

    def test_production_opt_in_logs_an_error_and_keeps_a_real_limiter(
        self, monkeypatch, caplog
    ):
        monkeypatch.delenv("REDIS_URL", raising=False)
        settings = _prod_settings(allow_in_process_stores=True)
        with caplog.at_level(logging.ERROR, logger="app.ai.service"):
            coordinator = _coordinator(settings)
        assert coordinator.store_posture.in_process_allowed is True
        assert coordinator.store_posture.shared is False
        # Opting in accepts per-process state; it does not accept "no limits".
        assert isinstance(coordinator._rate_limiter, MemoryRateLimiter)
        assert any(
            record.levelno == logging.ERROR
            and "TCDN_AI_ALLOW_IN_PROCESS_STORES" in record.getMessage()
            for record in caplog.records
        )

    def test_redis_backed_state_is_reported_as_shared(self):
        coordinator = _coordinator(_dev_settings(), redis_client=object())
        posture = coordinator.store_posture
        assert posture.nonce_store == "redis"
        assert posture.replay_cache == "redis"
        assert posture.rate_limiter == "redis"
        assert posture.verification_counter == "redis"
        assert posture.shared is True
        assert posture.detail is None
        assert isinstance(coordinator._rate_limiter, RedisRateLimiter)

    def test_a_broken_nonce_store_is_logged_not_swallowed(self, monkeypatch, caplog):
        class BrokenNonceStore:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("no redis protocol here")

        monkeypatch.setattr(
            "app.ai.attestation.RedisNonceStore", BrokenNonceStore, raising=True
        )
        with caplog.at_level(logging.ERROR, logger="app.ai.attestation"):
            coordinator = _coordinator(_dev_settings(), redis_client=object())
        assert coordinator.store_posture.nonce_store == "in-process"
        # The rest still uses Redis; the posture says exactly which piece fell back.
        assert coordinator.store_posture.replay_cache == "redis"
        assert coordinator.store_posture.shared is False
        assert "nonce_store" in (coordinator.store_posture.detail or "")
        assert any(
            record.levelno == logging.ERROR and "nonce store" in record.getMessage()
            for record in caplog.records
        )

    def test_a_broken_replay_cache_is_logged_not_swallowed(self, monkeypatch, caplog):
        class BrokenReplayCache:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("no redis protocol here")

        monkeypatch.setattr(
            "app.ai.tickets.RedisReplayCache", BrokenReplayCache, raising=True
        )
        with caplog.at_level(logging.ERROR, logger="app.ai.tickets"):
            coordinator = _coordinator(_dev_settings(), redis_client=object())
        assert coordinator.store_posture.replay_cache == "in-process"
        assert coordinator.store_posture.shared is False
        assert any(
            record.levelno == logging.ERROR and "replay cache" in record.getMessage()
            for record in caplog.records
        )


class TestPostureIsAdminOnly:
    @pytest.mark.asyncio
    async def test_public_status_does_not_publish_the_posture(self, monkeypatch):
        # C4: the public payload keeps exactly what it exposed before V-12. Which
        # controls are per process is fleet information, not liveness.
        coordinator = _coordinator(_dev_settings())

        async def ok() -> dict:
            return {"status": "ok", "latency_ms": 0}

        monkeypatch.setattr(status_mod, "database_probe", ok)
        monkeypatch.setattr(status_mod, "redis_probe", ok)

        payload = await status_mod.build_status(coordinator, now=1_700_000_000)
        assert "ephemeral_state" not in payload
        assert "redis_failures" not in payload

    @pytest.mark.asyncio
    async def test_the_admin_posture_reports_labels_and_counts(self, monkeypatch):
        from app.ai.redis_cache import reset_redis_failure_state
        from app.ai.service import StorePosture

        reset_redis_failure_state()
        coordinator = _coordinator(_dev_settings())
        assert isinstance(coordinator.store_posture, StorePosture)

        payload = status_mod.admin_posture(coordinator)
        posture = payload["ephemeral_state"]
        assert posture["shared"] is False
        assert posture["replay_cache"] == "in-process"
        assert posture["nonce_store"] == "in-process"
        # Counts only: no keys, no operation inputs, no hosts.
        assert payload["redis_failures"] == {}

    @pytest.mark.asyncio
    async def test_shared_posture_is_visible_to_the_admin_route(self, monkeypatch):
        coordinator = _coordinator(_dev_settings(), redis_client=object())
        payload = status_mod.admin_posture(coordinator)
        assert payload["ephemeral_state"]["shared"] is True


class TestRemovedLegacyFlag:
    def test_the_unread_enabled_field_is_gone(self):
        # TCDN_AI_ENABLED was never read. It is now removed outright rather than
        # kept as a decoy switch; ENABLE_TCDN_AI is the only gate.
        assert "enabled" not in AISettings.model_fields

    def test_an_old_env_file_does_not_crash_the_loader(self, monkeypatch):
        monkeypatch.setenv("TCDN_AI_ENABLED", "true")
        settings = AISettings(environment="development", api_key_pepper="p")
        assert settings.is_production is False
