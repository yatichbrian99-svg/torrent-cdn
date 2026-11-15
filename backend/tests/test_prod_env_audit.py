"""The pre-merge env audit: every gate, no secret ever printed.

The audit script is only worth having if it agrees with the code that actually
refuses to boot. So the tests that matter are the agreement ones: for each host
gate, the environment that the script fails is the environment that makes
``config.get_settings()`` raise. A table that drifts from ``config.py`` would be
worse than no table — it would certify a deploy that crash-loops.
"""

from __future__ import annotations

import io

import pytest

from scripts.prod_env_audit import GATES, main, parse_env_lines, run

GOOD_JWT = "this-is-a-32-char-secret-for-testing-only!!"
TEMPLE_SECRET = "brand-new-secret-value-that-must-never-be-printed-9182"

BASE: dict[str, str] = {
    "APP_ENV": "production",
    "APP_URL": "https://www.torrentcdn.store",
    "TRUSTED_HOSTS": "www.torrentcdn.store,torrent-cdn.onrender.com",
    "MEDIAMTX_HOOK_SECRET": "prod-hook-secret-0123456789abcdef",
    "ADMIN_SETUP_ENABLED": "false",
    "JWT_SECRET": GOOD_JWT,
    "REDIS_URL": "redis://private-redis:6379/0",
    "TRUSTED_PROXY_HOPS": "2",
    "EDGE_PROXY_AUTH": "edge-shared-secret",
    "TRUSTED_PROXY_HOPS_PROBE": "false",
    "MINIO_SECRET_KEY": "not-the-default",
    "PAYSTACK_SECRET_KEY": "sk_test_realish",
    "ENABLE_TCDN_AI": "false",
}


def _audit(env: dict[str, str | None]) -> tuple[int, str]:
    stream = io.StringIO()
    code = run(env, stream=stream)
    return code, stream.getvalue()


def _states(output: str) -> dict[str, str]:
    states: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if parts and parts[0] in {gate.id for gate in GATES}:
            states[parts[0]] = parts[2]
    return states


class TestAgreementWithConfig:
    """A gate the script fails must be a gate the app refuses to boot on."""

    @staticmethod
    def _boot(monkeypatch, env: dict[str, str]) -> None:
        from app.config import get_settings

        for key in list(BASE):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        try:
            get_settings()
        finally:
            get_settings.cache_clear()

    def test_valid_environment_passes_every_hard_gate(self, monkeypatch):
        code, output = _audit(BASE)
        states = _states(output)
        hard = [gate.id for gate in GATES if gate.severity == "HARD"]
        assert all(states[gid] == "PASS" for gid in hard), output
        assert code == 0
        self._boot(monkeypatch, BASE)  # must not raise

    def test_short_jwt_fails_here_and_refuses_to_boot(self, monkeypatch):
        env = {**BASE, "JWT_SECRET": "tooshort"}
        code, output = _audit(env)
        assert _states(output)["H1"] == "FAIL"
        assert code == 1
        with pytest.raises(ValueError, match="JWT_SECRET"):
            self._boot(monkeypatch, env)

    def test_default_hook_secret_fails_here_and_refuses_to_boot(self, monkeypatch):
        env = {**BASE, "MEDIAMTX_HOOK_SECRET": "local-dev-hook-secret-0123456789abcdef"}
        code, output = _audit(env)
        assert _states(output)["H2"] == "FAIL"
        assert code == 1
        with pytest.raises(ValueError, match="MEDIAMTX_HOOK_SECRET"):
            self._boot(monkeypatch, env)

    def test_missing_trusted_hosts_fails_here_and_refuses_to_boot(self, monkeypatch):
        env = {k: v for k, v in BASE.items() if k != "TRUSTED_HOSTS"}
        code, output = _audit(env)
        assert _states(output)["H3"] == "FAIL"
        assert code == 1
        with pytest.raises(ValueError, match="TRUSTED_HOSTS"):
            self._boot(monkeypatch, env)

    def test_localhost_app_url_fails_here_and_refuses_to_boot(self, monkeypatch):
        env = {**BASE, "APP_URL": "http://localhost:3000"}
        code, output = _audit(env)
        assert _states(output)["H4"] == "FAIL"
        assert code == 1
        with pytest.raises(ValueError, match="APP_URL"):
            self._boot(monkeypatch, env)

    def test_open_admin_bootstrap_fails_here_and_refuses_to_boot(self, monkeypatch):
        env = {**BASE, "ADMIN_SETUP_ENABLED": "true"}
        code, output = _audit(env)
        assert _states(output)["H5"] == "FAIL"
        assert code == 1
        with pytest.raises(ValueError, match="ADMIN_SETUP_TOKEN"):
            self._boot(monkeypatch, env)

    def test_live_paystack_key_on_staging_fails_here_and_refuses_to_boot(
        self, monkeypatch
    ):
        env = {
            **BASE,
            "STAGING_DEPLOYMENT": "true",
            "PAYSTACK_SECRET_KEY": "sk_live_do_not_use",
        }
        code, output = _audit(env)
        assert _states(output)["H6"] == "FAIL"
        assert code == 1
        with pytest.raises(ValueError, match="sk_test_"):
            self._boot(monkeypatch, env)

    def test_preview_admin_bootstrap_fails_here_and_refuses_to_boot(self, monkeypatch):
        env = {
            **BASE,
            "IS_PULL_REQUEST": "true",
            "ADMIN_SETUP_ENABLED": "true",
            "ADMIN_SETUP_TOKEN": "x" * 32,
        }
        code, output = _audit(env)
        assert _states(output)["H7"] == "FAIL"
        assert code == 1
        with pytest.raises(ValueError, match="pull-request preview"):
            self._boot(monkeypatch, env)

    def test_hop_probe_in_production_fails_here_and_refuses_to_boot(self, monkeypatch):
        """H8 has two halves: the audit check, and the app refusing to boot.

        The second half only exists once the probe route is merged (it is the
        commit that gives the flag meaning). Until then the flag is inert, so
        the audit still fails it — a leftover flag must be caught either way —
        but there is nothing for config to refuse.
        """
        from app.config import Settings

        env = {**BASE, "TRUSTED_PROXY_HOPS_PROBE": "true"}
        code, output = _audit(env)
        assert _states(output)["H8"] == "FAIL"
        assert code == 1

        if "trusted_proxy_hops_probe" not in Settings.model_fields:
            pytest.skip("hop-probe flag not present on this branch; audit check only")
        with pytest.raises(ValueError, match="TRUSTED_PROXY_HOPS_PROBE"):
            self._boot(monkeypatch, env)

    def test_ai_simulated_attestation_fails_here_and_refuses_to_boot(self):
        """The AI gates live in app/ai/config.py; they must agree too."""
        from app.ai.config import AISettings

        env = {
            **BASE,
            "ENABLE_TCDN_AI": "true",
            "TCDN_AI_ENVIRONMENT": "production",
            "TCDN_AI_REQUIRE_TLS": "true",
            "TCDN_AI_ALLOW_SIMULATED_ATTESTATION": "true",
            "TCDN_AI_ALLOW_DEV_STUB_BACKEND": "false",
            "TCDN_AI_API_KEY_PEPPER": "pepper",
            "TCDN_AI_COORDINATOR_KEYRING_JSON": "{}",
        }
        code, output = _audit(env)
        assert _states(output)["A3"] == "FAIL"
        assert code == 1
        with pytest.raises(ValueError, match="ALLOW_SIMULATED_ATTESTATION"):
            AISettings(
                environment="production",
                allow_simulated_attestation=True,
                allow_dev_stub_backend=False,
                require_tls=True,
                api_key_pepper="pepper",
                coordinator_keyring_json="{}",
            )


class TestNoValueIsEverPrinted:
    def test_a_secret_in_the_env_file_never_reaches_the_output(self, tmp_path):
        env_file = tmp_path / "prod-env.local"
        env_file.write_text(
            "\n".join(
                [
                    "JWT_SECRET=" + TEMPLE_SECRET,
                    "MEDIAMTX_HOOK_SECRET=" + TEMPLE_SECRET,
                    "APP_URL=https://www.torrentcdn.store",
                    "TRUSTED_HOSTS=www.torrentcdn.store",
                ]
            ),
            encoding="utf-8",
        )
        stream = io.StringIO()
        from contextlib import redirect_stdout

        with redirect_stdout(stream):
            main(["--env-file", str(env_file)])
        output = stream.getvalue()
        assert TEMPLE_SECRET not in output
        assert "JWT_SECRET" in output  # the NAME is fine and expected

    def test_value_bearing_failures_do_not_echo_the_value(self, tmp_path, capsys):
        env_file = tmp_path / "prod-env.local"
        env_file.write_text(
            "APP_URL=http://localhost:3000\nMEDIAMTX_HOOK_SECRET="
            + TEMPLE_SECRET
            + "\n",
            encoding="utf-8",
        )
        code = main(["--env-file", str(env_file)])
        captured = capsys.readouterr()
        assert TEMPLE_SECRET not in captured.out
        assert code == 1


class TestNamesOnlyMode:
    def test_names_only_is_incomplete_not_a_pass(self):
        env = {name: None for name in BASE}
        code, output = _audit(env)
        assert code == 3, "a names-only run must not claim PASS"
        states = _states(output)
        assert states["H1"] == "SKIP"
        assert states["H2"] == "SKIP"  # "not the default" needs the value
        assert states["H3"] == "PASS"  # presence is the whole check

    def test_absent_name_fails_even_in_names_only_mode(self):
        env = {name: None for name in BASE if name != "TRUSTED_HOSTS"}
        code, output = _audit(env)
        assert _states(output)["H3"] == "FAIL"
        assert code == 1


class TestParser:
    def test_accepts_names_values_comments_and_export(self):
        env = parse_env_lines(
            [
                "# a comment",
                "",
                "JWT_SECRET=abc",
                "export APP_URL='https://www.torrentcdn.store'",
                "TRUSTED_HOSTS",
                'MEDIAMTX_HOOK_SECRET="quoted value"',
            ]
        )
        assert env["JWT_SECRET"] == "abc"
        assert env["APP_URL"] == "https://www.torrentcdn.store"
        assert env["TRUSTED_HOSTS"] is None
        assert env["MEDIAMTX_HOOK_SECRET"] == "quoted value"
