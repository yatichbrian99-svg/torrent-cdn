"""Staging must never boot with production money keys.

`render.staging.yaml` runs the production config gates on purpose, so
`APP_ENV=production` alone cannot tell the app "this must never move real
money". The blueprint sets `STAGING_DEPLOYMENT=true`, and this gate is what
turns a copy-paste mistake into a failed deploy instead of a real charge or a
real transfer.
"""

from __future__ import annotations

import pytest

GOOD_JWT = "this-is-a-32-char-secret-for-testing-only!!"

KEYS = ("PAYSTACK_SECRET_KEY", "TCDN_AI_PAYSTACK_SECRET_KEY")


def _fresh_settings(monkeypatch, **env: str):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("JWT_SECRET", GOOD_JWT)
    # These tests are about the money guard; APP_URL is set so the unrelated
    # production APP_URL gate (refuses to boot on localhost) stays quiet.
    monkeypatch.setenv("APP_URL", "https://torrentcdn-staging-ai.onrender.com")
    # Production-shaped boot also requires these; they are not what these
    # tests are about, so give them valid values and keep the money guard loud.
    # (Staging has no Vercel rewrite in front of it and is reached through
    # Cloudflare + Render, i.e. the verified 2 hops.)
    monkeypatch.setenv("TRUSTED_HOSTS", ".onrender.com")
    monkeypatch.setenv("MEDIAMTX_HOOK_SECRET", "staging-test-hook-secret-012345")
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    from app.config import get_settings

    get_settings.cache_clear()
    return get_settings


@pytest.fixture
def clean(monkeypatch):
    monkeypatch.delenv("STAGING_DEPLOYMENT", raising=False)
    monkeypatch.delenv("IS_PULL_REQUEST", raising=False)
    for name in KEYS:
        monkeypatch.setenv(name, "")
    yield
    from app.config import get_settings

    get_settings.cache_clear()


class TestStagingMoneyGuard:
    def test_cdn_billing_live_key_refuses_to_boot(self, monkeypatch, clean):
        get_settings = _fresh_settings(
            monkeypatch,
            STAGING_DEPLOYMENT="true",
            PAYSTACK_SECRET_KEY="sk_live_abc123",
        )
        with pytest.raises(ValueError, match="must use sk_test_ keys"):
            get_settings()
        get_settings.cache_clear()

    def test_ai_payment_live_key_refuses_to_boot(self, monkeypatch, clean):
        get_settings = _fresh_settings(
            monkeypatch,
            STAGING_DEPLOYMENT="true",
            TCDN_AI_PAYSTACK_SECRET_KEY="sk_live_abc123",
        )
        with pytest.raises(ValueError, match="TCDN_AI_PAYSTACK_SECRET_KEY"):
            get_settings()
        get_settings.cache_clear()

    def test_test_keys_are_accepted(self, monkeypatch, clean):
        get_settings = _fresh_settings(
            monkeypatch,
            STAGING_DEPLOYMENT="true",
            PAYSTACK_SECRET_KEY="sk_test_abc123",
            TCDN_AI_PAYSTACK_SECRET_KEY="sk_test_def456",
        )
        settings = get_settings()
        assert settings.paystack_secret_key == "sk_test_abc123"
        get_settings.cache_clear()

    def test_production_may_still_use_a_live_key(self, monkeypatch, clean):
        # The guard is scoped to staging: production must keep working.
        get_settings = _fresh_settings(
            monkeypatch,
            PAYSTACK_SECRET_KEY="sk_live_abc123",
        )
        settings = get_settings()
        assert settings.paystack_secret_key == "sk_live_abc123"
        get_settings.cache_clear()

    def test_flag_accepts_the_usual_spellings(self, monkeypatch, clean):
        for value in ("1", "TRUE", "yes"):
            get_settings = _fresh_settings(
                monkeypatch,
                STAGING_DEPLOYMENT=value,
                PAYSTACK_SECRET_KEY="sk_live_abc123",
            )
            with pytest.raises(ValueError, match="must use sk_test_ keys"):
                get_settings()
            get_settings.cache_clear()


class TestSimulatedCheckoutCannotBootInARealDeployment:
    """`TCDN_AI_FAKE_CHECKOUT` credits an account without a payment provider.

    Staging is a real deployment with real data (render.staging.yaml sets
    APP_ENV=staging), so "not production" is not a safe scope for it: the seam
    must be development-only, and the process must refuse to start rather than
    come up with it set and silently usable.
    """

    @pytest.mark.parametrize("app_env", ["production", "staging"])
    def test_refuses_to_boot_with_the_flag_on(self, monkeypatch, clean, app_env):
        get_settings = _fresh_settings(monkeypatch, TCDN_AI_FAKE_CHECKOUT="1")
        monkeypatch.setenv("APP_ENV", app_env)
        with pytest.raises(ValueError, match="TCDN_AI_FAKE_CHECKOUT is development-only"):
            get_settings()
        get_settings.cache_clear()

    @pytest.mark.parametrize("value", ["1", "TRUE", "yes"])
    def test_flag_spellings_are_all_refused(self, monkeypatch, clean, value):
        get_settings = _fresh_settings(monkeypatch, TCDN_AI_FAKE_CHECKOUT=value)
        monkeypatch.setenv("APP_ENV", "staging")
        with pytest.raises(ValueError, match="TCDN_AI_FAKE_CHECKOUT is development-only"):
            get_settings()
        get_settings.cache_clear()

    def test_development_may_enable_it(self, monkeypatch, clean):
        get_settings = _fresh_settings(monkeypatch, TCDN_AI_FAKE_CHECKOUT="1")
        monkeypatch.setenv("APP_ENV", "development")
        settings = get_settings()
        assert settings.app_env == "development"
        get_settings.cache_clear()

    def test_a_real_deployment_boots_with_the_flag_off(self, monkeypatch, clean):
        get_settings = _fresh_settings(monkeypatch)
        monkeypatch.setenv("APP_ENV", "staging")
        settings = get_settings()
        assert settings.app_env == "staging"
        get_settings.cache_clear()
