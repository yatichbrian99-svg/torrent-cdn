"""The mount decision matrix (architect ruling C2).

The decision is a pure function over (flag, host environment, AI settings), so
every row can be exercised without booting the CDN. Each row also asserts the
CDN's own route table is untouched: mounting TCDN-AI is additive, and a refusal
must never take ``/health`` with it.
"""

from __future__ import annotations

import logging

from app.ai.config import AISettings
from app.ai.mount import decide_ai_mount

PRODUCTION_SETTINGS = {
    "environment": "production",
    "require_tls": True,
    "allow_simulated_attestation": False,
    "allow_dev_stub_backend": False,
    "payment_provider": "paystack",
    "api_key_pepper": "prod-pepper",
    "coordinator_key_file": "/run/secrets/tcdn-ai-keys.json",
}

#: Routes the CDN cannot lose whatever the AI decision is.
CDN_ROUTES = ("/health", "/api/health/live", "/openapi.json")


def _cdn_routes_present() -> bool:
    from app.main import app

    paths: set[str] = set()
    stack = list(app.routes)
    while stack:
        route = stack.pop()
        path = getattr(route, "path", None)
        if path:
            paths.add(path)
        stack.extend(getattr(route, "routes", None) or ())
    return all(path in paths for path in CDN_ROUTES)


def _flag(monkeypatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("ENABLE_TCDN_AI", raising=False)
    else:
        monkeypatch.setenv("ENABLE_TCDN_AI", value)


def _prod_getter(**overrides):
    def get() -> AISettings:
        return AISettings(**{**PRODUCTION_SETTINGS, **overrides})

    return get


class TestMatrix:
    def test_production_flag_off_without_redis_boots_without_a_word(
        self, monkeypatch, caplog
    ):
        _flag(monkeypatch, None)
        monkeypatch.delenv("REDIS_URL", raising=False)

        def must_not_be_called() -> AISettings:
            raise AssertionError("flag-off must not construct AI settings")

        with caplog.at_level(logging.WARNING):
            decision = decide_ai_mount(
                "production",
                env={"ENABLE_TCDN_AI": ""},
                settings_getter=must_not_be_called,
            )

        assert decision.enabled is False
        assert decision.reason == "flag_off"
        assert decision.log_level == "none"
        assert not [
            record for record in caplog.records if record.levelno >= logging.WARNING
        ]
        assert _cdn_routes_present()

    def test_production_flag_on_without_redis_or_opt_in_is_unmounted_with_an_error(
        self, monkeypatch, caplog
    ):
        _flag(monkeypatch, "true")
        monkeypatch.delenv("REDIS_URL", raising=False)

        with caplog.at_level(logging.ERROR, logger="app.ai.mount"):
            decision = decide_ai_mount("production", settings_getter=_prod_getter())

        assert decision.enabled is False
        assert decision.reason == "config_refused"
        assert "REDIS_URL" in decision.settings
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert errors, decision.detail
        assert "REDIS_URL" in errors[0].getMessage()
        assert _cdn_routes_present()

    def test_production_flag_on_with_redis_is_mounted(self, monkeypatch, caplog):
        _flag(monkeypatch, "true")
        monkeypatch.setenv("REDIS_URL", "redis://cache.internal:6379/0")

        with caplog.at_level(logging.WARNING, logger="app.ai.mount"):
            decision = decide_ai_mount("production", settings_getter=_prod_getter())

        assert decision.enabled is True
        assert decision.reason == "mounted"
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert _cdn_routes_present()

    def test_production_flag_on_with_the_opt_in_is_mounted_with_a_warning(
        self, monkeypatch, caplog
    ):
        _flag(monkeypatch, "true")
        monkeypatch.delenv("REDIS_URL", raising=False)

        with caplog.at_level(logging.WARNING, logger="app.ai.mount"):
            decision = decide_ai_mount(
                "production",
                settings_getter=_prod_getter(allow_in_process_stores=True),
            )

        assert decision.enabled is True
        assert decision.log_level == "warning"
        assert "TCDN_AI_ALLOW_IN_PROCESS_STORES" in decision.settings
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings and "per-process" in warnings[0].getMessage()
        assert _cdn_routes_present()


class TestRefusalNamesTheSetting:
    def test_a_development_ai_environment_is_named_on_a_production_host(
        self, monkeypatch, caplog
    ):
        _flag(monkeypatch, "true")

        with caplog.at_level(logging.ERROR, logger="app.ai.mount"):
            decision = decide_ai_mount(
                "production",
                settings_getter=lambda: AISettings(
                    environment="development", api_key_pepper="p"
                ),
            )

        assert decision.enabled is False
        assert decision.settings == ("TCDN_AI_ENVIRONMENT",)
        assert "TCDN_AI_ENVIRONMENT" in caplog.text

    def test_a_refusal_never_logs_a_setting_value(self, monkeypatch, caplog):
        _flag(monkeypatch, "true")
        # This message quotes the environment value. The log must not.
        secret_marker = "do-not-leak-this-value"

        def broken() -> AISettings:
            raise ValueError(
                f"insecure TCDN-AI production config: TCDN_AI_API_KEY_PEPPER is "
                f"{secret_marker}"
            )

        with caplog.at_level(logging.ERROR, logger="app.ai.mount"):
            decision = decide_ai_mount("production", settings_getter=broken)

        assert decision.enabled is False
        assert decision.settings == ("TCDN_AI_API_KEY_PEPPER",)
        assert secret_marker not in caplog.text
        assert secret_marker not in decision.detail
