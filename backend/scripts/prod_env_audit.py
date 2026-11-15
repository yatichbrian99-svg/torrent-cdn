#!/usr/bin/env python3
"""Audit a deployment's environment against every boot gate before merging.

The gates live in two files — ``app/config.py`` (host app) and
``app/ai/config.py`` (TCDN-AI) — and most of them REFUSE TO BOOT rather than
logging. That is the right design in the process, and it is exactly why a
missing gate is not discovered until the deploy: on the production service the
deploy is the merge, so a crash-loop is the first feedback. This script moves
that feedback before the merge.

How to use it, in the order the deploy log asks for:

    # 1. Paste the NAMES ONLY, one per line, from the Render dashboard.
    prod_env_audit.py --names /tmp/prod-env-names.txt

    # 2. For the gates that need a value (secret length, https, sk_live_),
    #    make a LOCAL file the script reads and never prints. Do not commit it.
    prod_env_audit.py --env-file /tmp/prod-env.local

Both inputs accept ``NAME`` (presence known, value unknown) or ``NAME=VALUE``.

**It never prints a value.** Every reason string is static or a yes/no/count;
there is deliberately no code path that formats an environment value into the
output. A names-only run therefore reports PASS for presence-only gates and
``SKIP`` for value-dependent ones rather than guessing.

Exit codes: 0 = every hard gate passed (warnings may have fired);
1 = at least one hard gate FAILED (do not merge);
3 = no hard gate failed but at least one could not be judged (incomplete run).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

HARD = "HARD"
WARN = "WARN"

#: The development placeholder for MEDIAMTX_HOOK_SECRET. Imported from the app
#: rather than restated so the two cannot drift; never printed.
from app.config import _DEFAULT_HOOK_SECRET

_TRUTHY = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Gate:
    """One boot gate, named after the config check it mirrors."""

    id: str
    severity: str
    title: str
    check: Callable[[Mapping[str, str | None]], tuple[str, str]]


def _is_on(env: Mapping[str, str | None], name: str) -> bool | None:
    """True/False when the value is known, None when only the name was given."""
    if name not in env:
        return False
    value = env[name]
    if value is None:
        return None
    return value.strip().lower() in _TRUTHY


def _value(env: Mapping[str, str | None], name: str) -> str | None:
    return env.get(name)


def _present(env: Mapping[str, str | None], name: str) -> tuple[str, str]:
    """Presence-only input: is the variable there and non-empty?"""
    if name not in env:
        return "FAIL", f"{name} is not set"
    if env[name] is not None and not env[name].strip():
        return "FAIL", f"{name} is set but empty"
    return "PASS", f"{name} is present"


def _needs_value(name: str) -> tuple[str, str]:
    return "SKIP", f"{name} is present but its value was not provided"


# ── host app gates (app/config.py) ──────────────────────────────────────────


def _gate_jwt(env):
    if "JWT_SECRET" not in env:
        return "FAIL", "JWT_SECRET is not set"
    value = _value(env, "JWT_SECRET")
    if value is None:
        return _needs_value("JWT_SECRET")
    if value == "changeme":
        return "FAIL", "JWT_SECRET is the placeholder 'changeme'"
    if len(value) < 32:
        return "FAIL", "JWT_SECRET is shorter than 32 characters"
    return "PASS", "JWT_SECRET is set, long enough and not the placeholder"


def _gate_hook_secret(env):
    state, reason = _present(env, "MEDIAMTX_HOOK_SECRET")
    if state != "PASS":
        return state, reason
    value = _value(env, "MEDIAMTX_HOOK_SECRET")
    if value is None:
        return _needs_value("MEDIAMTX_HOOK_SECRET")
    if value.strip() in ("", _DEFAULT_HOOK_SECRET):
        return "FAIL", "MEDIAMTX_HOOK_SECRET is still the development default"
    return "PASS", "MEDIAMTX_HOOK_SECRET is a real secret"


def _gate_trusted_hosts(env):
    return _present(env, "TRUSTED_HOSTS")


def _gate_app_url(env):
    from urllib.parse import urlparse

    state, reason = _present(env, "APP_URL")
    if state != "PASS":
        return state, reason
    value = _value(env, "APP_URL")
    if value is None:
        return _needs_value("APP_URL")
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if not parsed.scheme or not host:
        return "FAIL", "APP_URL has no usable scheme/hostname"
    if parsed.scheme != "https":
        return "FAIL", "APP_URL is not https"
    if host in ("localhost", "127.0.0.1"):
        return "FAIL", "APP_URL points at localhost"
    if host in ("torrentcdn.com", "www.torrentcdn.com"):
        return "WARN", "APP_URL uses the dead torrentcdn.com domain"
    return "PASS", "APP_URL is an https URL on a usable host"


def _gate_admin_setup(env):
    enabled = _is_on(env, "ADMIN_SETUP_ENABLED")
    if enabled is False:
        return "PASS", "ADMIN_SETUP_ENABLED is off"
    if enabled is None:
        return "SKIP", "ADMIN_SETUP_ENABLED is present but its value was not provided"
    if "ADMIN_SETUP_TOKEN" not in env:
        return "FAIL", "ADMIN_SETUP_ENABLED is on and ADMIN_SETUP_TOKEN is not set"
    return "PASS", "ADMIN_SETUP_ENABLED is on with a token present"


def _gate_staging_live_key(env):
    staging = _is_on(env, "STAGING_DEPLOYMENT")
    preview = _is_on(env, "IS_PULL_REQUEST")
    if staging is None or preview is None:
        return "SKIP", "cannot tell whether this is a staging or preview deployment"
    if not (staging or preview):
        return "PASS", "not a staging or preview deployment"
    live = []
    for name in ("PAYSTACK_SECRET_KEY", "TCDN_AI_PAYSTACK_SECRET_KEY"):
        value = _value(env, name)
        if value is None:
            if name in env:
                return "SKIP", f"{name} is present but its value was not provided"
            continue
        if value.strip().startswith("sk_live_"):
            live.append(name)
    if live:
        return (
            "FAIL",
            "a staging/preview deployment holds a Paystack LIVE key: "
            + ", ".join(live),
        )
    return "PASS", "no Paystack LIVE key on a staging/preview deployment"


def _gate_preview_admin_setup(env):
    preview = _is_on(env, "IS_PULL_REQUEST")
    enabled = _is_on(env, "ADMIN_SETUP_ENABLED")
    if preview is None or enabled is None:
        return "SKIP", "cannot tell preview/admin-setup state from names alone"
    if preview and enabled:
        return "FAIL", "a pull-request preview has ADMIN_SETUP_ENABLED on"
    return "PASS", "preview instances do not carry the admin bootstrap"


def _gate_hop_probe(env):
    probe = _is_on(env, "TRUSTED_PROXY_HOPS_PROBE")
    staging = _is_on(env, "STAGING_DEPLOYMENT")
    if probe is None or staging is None:
        return "SKIP", "cannot tell the hop-probe/staging state from names alone"
    if probe and not staging:
        return "FAIL", "TRUSTED_PROXY_HOPS_PROBE is on outside a staging deployment"
    return "PASS", "the hop probe is off, or on only for staging"


# ── host warnings (app/config.py) ───────────────────────────────────────────


def _gate_redis(env):
    if "REDIS_URL" not in env:
        return "FAIL", "REDIS_URL is not set (shared limits/idempotency fall back)"
    value = _value(env, "REDIS_URL")
    if value is None:
        return _needs_value("REDIS_URL")
    if value.strip() in ("", "redis://redis:6379"):
        return "FAIL", "REDIS_URL is empty or the docker-compose default"
    return "PASS", "REDIS_URL is a real connection string"


def _gate_hops(env):
    if "TRUSTED_PROXY_HOPS" not in env:
        return "FAIL", "TRUSTED_PROXY_HOPS is not set (every user shares one bucket)"
    value = _value(env, "TRUSTED_PROXY_HOPS")
    if value is None:
        return _needs_value("TRUSTED_PROXY_HOPS")
    if value.strip() != "2":
        return "FAIL", "TRUSTED_PROXY_HOPS is not 2 (re-probe before changing it)"
    return "PASS", "TRUSTED_PROXY_HOPS is the verified 2"


def _gate_edge_auth(env):
    return _present(env, "EDGE_PROXY_AUTH")


def _gate_minio(env):
    value = _value(env, "MINIO_SECRET_KEY")
    if value is None:
        return "SKIP", "MINIO_SECRET_KEY value not provided"
    if value.strip() == "minioadmin":
        return "FAIL", "MINIO_SECRET_KEY is the insecure default"
    return "PASS", "MINIO_SECRET_KEY is not the default"


def _gate_paystack_placeholder(env):
    value = _value(env, "PAYSTACK_SECRET_KEY")
    if value is None:
        return "SKIP", "PAYSTACK_SECRET_KEY value not provided"
    if value.strip() in ("sk_test_xxx", "sk_live_xxx"):
        return "FAIL", "PAYSTACK_SECRET_KEY is a placeholder"
    return "PASS", "PAYSTACK_SECRET_KEY is not a placeholder"


# ── TCDN-AI gates (app/ai/config.py), only when the flag is on ──────────────


def _ai_enabled(env):
    return _is_on(env, "ENABLE_TCDN_AI")


def _ai_or_pass(reason: str = "TCDN-AI is off") -> tuple[str, str]:
    return "PASS", reason


def _gate_ai_environment(env):
    if _ai_enabled(env) is False:
        return _ai_or_pass()
    if _ai_enabled(env) is None:
        return "SKIP", "ENABLE_TCDN_AI value not provided"
    value = _value(env, "TCDN_AI_ENVIRONMENT")
    if value is None:
        return "SKIP", "TCDN_AI_ENVIRONMENT value not provided"
    if value.strip() != "production":
        return "FAIL", "TCDN_AI_ENVIRONMENT is not production while the host is"
    return "PASS", "TCDN_AI_ENVIRONMENT is production"


def _flag_gate(name: str, want: str, why: str) -> Callable:
    """Build a gate over a boolean env var that must equal ``want``."""

    def check(env):
        if _ai_enabled(env) is False:
            return _ai_or_pass()
        if _ai_enabled(env) is None:
            return "SKIP", "ENABLE_TCDN_AI value not provided"
        got = _is_on(env, name)
        if got is None:
            return "SKIP", f"{name} value not provided"
        if got != (want == "true"):
            return "FAIL", why
        return "PASS", why.replace("must", "is")

    return check


def _gate_ai_provider(env):
    if _ai_enabled(env) is False:
        return _ai_or_pass()
    value = _value(env, "TCDN_AI_PAYMENT_PROVIDER")
    if value is None:
        return "SKIP", "TCDN_AI_PAYMENT_PROVIDER value not provided"
    if value.strip() == "fake":
        return "FAIL", "TCDN_AI_PAYMENT_PROVIDER is 'fake' in production"
    return "PASS", "TCDN_AI_PAYMENT_PROVIDER is not the fake provider"


def _gate_ai_pepper(env):
    if _ai_enabled(env) is False:
        return _ai_or_pass()
    if _ai_enabled(env) is None:
        # Same reason as the keyring gate: absent-with-AI-off and
        # absent-by-mistake are indistinguishable from names alone.
        return "SKIP", "ENABLE_TCDN_AI value not provided"
    return _present(env, "TCDN_AI_API_KEY_PEPPER")


def _gate_ai_keyring(env):
    if _ai_enabled(env) is False:
        return _ai_or_pass()
    if _ai_enabled(env) is None:
        # Without the flag's value we cannot tell "absent because AI is off"
        # from "absent because nobody set it" — say so instead of guessing.
        return "SKIP", "ENABLE_TCDN_AI value not provided"
    for name in ("TCDN_AI_COORDINATOR_KEYRING_JSON", "TCDN_AI_COORDINATOR_KEY_FILE"):
        if env.get(name):
            return "PASS", f"{name} supplies the coordinator keyring"
    if (
        "TCDN_AI_COORDINATOR_KEYRING_JSON" in env
        or "TCDN_AI_COORDINATOR_KEY_FILE" in env
    ):
        return "SKIP", "a keyring variable is present but its value was not provided"
    return "FAIL", "no coordinator keyring source is set (JSON or file)"


def _gate_ai_signup_proof(env):
    if _ai_enabled(env) is False:
        return _ai_or_pass()
    auto = _is_on(env, "TCDN_AI_SIGNUP_ALLOW_AUTO_VERIFIED")
    staging = _is_on(env, "STAGING_DEPLOYMENT")
    if auto is None or staging is None:
        return "SKIP", "cannot tell the signup-proof/staging state from names alone"
    if auto and not staging:
        return "FAIL", "TCDN_AI_SIGNUP_ALLOW_AUTO_VERIFIED is on outside staging"
    return "PASS", "the auto-verified signup allowance is off, or staging-only"


GATES: tuple[Gate, ...] = (
    Gate("H1", HARD, "JWT secret usable", _gate_jwt),
    Gate("H2", HARD, "MediaMTX hook secret is not the default", _gate_hook_secret),
    Gate("H3", HARD, "TRUSTED_HOSTS is explicit", _gate_trusted_hosts),
    Gate("H4", HARD, "APP_URL is a real https frontend", _gate_app_url),
    Gate("H5", HARD, "admin bootstrap is not open", _gate_admin_setup),
    Gate("H6", HARD, "no live payment key on staging/preview", _gate_staging_live_key),
    Gate("H7", HARD, "no admin bootstrap on a preview", _gate_preview_admin_setup),
    Gate("H8", HARD, "hop probe is staging-only", _gate_hop_probe),
    Gate("A1", HARD, "AI environment is production", _gate_ai_environment),
    Gate(
        "A2",
        HARD,
        "TCDN_AI_REQUIRE_TLS must be true in production",
        _flag_gate("TCDN_AI_REQUIRE_TLS", "true", "TCDN_AI_REQUIRE_TLS must be true"),
    ),
    Gate(
        "A3",
        HARD,
        "simulated attestation must be off",
        _flag_gate(
            "TCDN_AI_ALLOW_SIMULATED_ATTESTATION",
            "false",
            "TCDN_AI_ALLOW_SIMULATED_ATTESTATION must be false",
        ),
    ),
    Gate(
        "A4",
        HARD,
        "dev stub backend must be off",
        _flag_gate(
            "TCDN_AI_ALLOW_DEV_STUB_BACKEND",
            "false",
            "TCDN_AI_ALLOW_DEV_STUB_BACKEND must be false",
        ),
    ),
    Gate("A5", HARD, "no fake payment provider", _gate_ai_provider),
    Gate("A6", HARD, "API key pepper is set", _gate_ai_pepper),
    Gate("A7", HARD, "coordinator keyring is supplied", _gate_ai_keyring),
    Gate("A8", HARD, "auto-verified signup is staging-only", _gate_ai_signup_proof),
    Gate("W1", WARN, "Redis is configured", _gate_redis),
    Gate("W2", WARN, "proxy hop count is the verified one", _gate_hops),
    Gate("W3", WARN, "EDGE_PROXY_AUTH is set", _gate_edge_auth),
    Gate("W4", WARN, "MinIO secret is not the default", _gate_minio),
    Gate("W5", WARN, "Paystack key is not a placeholder", _gate_paystack_placeholder),
)


def parse_env_lines(lines: list[str]) -> dict[str, str | None]:
    """Parse ``NAME`` / ``NAME=VALUE`` lines from a pasted list or local file."""
    env: dict[str, str | None] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" in line:
            name, value = line.split("=", 1)
            name = name.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            env[name] = value
        else:
            env[line] = None
    return env


def read_env_file(path: Path) -> dict[str, str | None]:
    return parse_env_lines(path.read_text(encoding="utf-8").splitlines())


def run(env: Mapping[str, str | None], *, stream=None) -> int:
    """Print one line per gate and return the exit code."""
    out = stream or sys.stdout
    hard_failures: list[str] = []
    hard_skips: list[str] = []
    warn_failures: list[str] = []

    out.write("gate  level  state  what\n")
    out.write("-" * 78 + "\n")
    for gate in GATES:
        state, reason = gate.check(env)
        if state == "FAIL":
            if gate.severity == HARD:
                hard_failures.append(gate.id)
                shown = "FAIL"
            else:
                warn_failures.append(gate.id)
                shown = "WARN"
        elif state == "SKIP":
            if gate.severity == HARD:
                hard_skips.append(gate.id)
            shown = "SKIP"
        else:
            shown = "PASS"
        out.write(
            f"{gate.id:<5} {gate.severity:<5} {shown:<6} {gate.title} — {reason}\n"
        )

    out.write("-" * 78 + "\n")
    out.write(
        f"{len(GATES)} gates: {len(hard_failures)} hard failures, "
        f"{len(warn_failures)} warnings, {len(hard_skips)} hard gates unjudged\n"
    )
    if hard_failures:
        out.write(
            "DO NOT MERGE: " + ", ".join(hard_failures) + " would refuse to boot.\n"
        )
        return 1
    if hard_skips:
        out.write(
            "INCOMPLETE: re-run with --env-file so "
            + ", ".join(hard_skips)
            + " can be judged.\n"
        )
        return 3
    out.write("PASS: every hard boot gate is satisfied.\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check an environment against every boot gate (never prints values)."
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        help="local NAME=VALUE file (never committed, never echoed)",
    )
    parser.add_argument(
        "--names",
        type=Path,
        help="file of variable NAMES, one per line (default: stdin)",
    )
    args = parser.parse_args(argv)

    if args.env_file:
        env = read_env_file(args.env_file)
        if args.names and args.names.exists():
            # Names without values are already covered by the env file; keep any
            # name the file does not mention so a missing variable still fails.
            for name in parse_env_lines(
                args.names.read_text(encoding="utf-8").splitlines()
            ):
                env.setdefault(name, None)
    elif args.names:
        env = read_env_file(args.names)
    else:
        if sys.stdin.isatty():
            parser.error("provide --env-file, --names, or a list of names on stdin")
        env = parse_env_lines(sys.stdin.read().splitlines())

    return run(env)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
