#!/usr/bin/env python3
"""Read-only environment audit for a deployed backend.

Run it INSIDE the service (Render dashboard → Shell, or `render ssh`) so it
inherits the real environment, or locally with the variables exported:

    cd backend && python scripts/env_audit.py

It answers one question: "is this process's security configuration what this
deployment needs?" — the same posture `get_settings()` enforces at boot, plus
the values that only warn. Nothing is written, nothing is called over the
network, and no secret VALUE is ever printed (only set/unset/mode).

Exit codes: 0 = no failures (warnings may still be printed)
            1 = at least one FAIL — including "the app would refuse to boot"

Why it exists: the boot gate for TRUSTED_PROXY_HOPS=0 only fires for the
process that is starting. A service whose env was edited but never redeployed
keeps serving the old values, and a shell in that service is the only place
you can read what is actually set.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

FAILS: list[str] = []
WARNS: list[str] = []


def ok(label: str, detail: str) -> None:
    print(f"  [ OK ]  {label}: {detail}")


def warn(label: str, detail: str) -> None:
    print(f"  [WARN]  {label}: {detail}")
    WARNS.append(label)


def fail(label: str, detail: str) -> None:
    print(f"  [FAIL]  {label}: {detail}")
    FAILS.append(label)


def flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


print("=" * 68)
print("  ENVIRONMENT AUDIT (read-only)")
print("=" * 68)

try:
    from app.config import _DEFAULT_HOOK_SECRET, get_settings

    get_settings.cache_clear()
    settings = get_settings()
except Exception as exc:  # report the refusal, don't crash
    print("\n── Boot gate ──")
    print(f"  [FAIL]  this process would REFUSE TO START: {type(exc).__name__}")
    for line in str(exc).splitlines():
        print(f"          {line.strip()}")
    print("\nFix the reason(s) above, then redeploy. A running instance with a")
    print("bad env is not evidence that the env is right — it may predate the edit.")
    sys.exit(1)

strict = bool(settings.strict_env)
print("\n── Environment ──")
print(
    f"  APP_ENV={settings.app_env!r} (raw={os.environ.get('APP_ENV', '<unset>')!r}), "
    f"strict gates {'ON' if strict else 'OFF'}"
)
if not strict:
    warn("APP_ENV", "not production/staging — most gates below do not run here")

# ── Client-IP resolution (the one this audit was written for) ──────────────
print("\n── Client IP / per-IP rate limits ──")
hops = settings.trusted_proxy_hops
zero_ok = bool(getattr(settings, "trusted_proxy_hops_zero_ok", False))
if hops < 1 and zero_ok:
    warn(
        "TRUSTED_PROXY_HOPS",
        "0 with TRUSTED_PROXY_HOPS_ZERO_OK — every request is keyed on the socket "
        "peer: ONE shared rate-limit bucket (R-02's 100 failed logins/15 min becomes "
        "global). Correct only with no proxy in front of this process",
    )
elif hops < 1 and strict:
    fail("TRUSTED_PROXY_HOPS", "0 and not acknowledged — would refuse to boot")
elif hops < 1:
    warn("TRUSTED_PROXY_HOPS", "0 (fine in development: no proxy, no strict gates)")
elif hops != 2:
    warn(
        "TRUSTED_PROXY_HOPS",
        f"{hops}, but the verified Render chain (client → Cloudflare → Render LB → "
        "app) is 2 — re-probe before trusting per-IP limits",
    )
else:
    ok("TRUSTED_PROXY_HOPS", "2 (client → Cloudflare → Render LB → app)")

if not settings.edge_proxy_auth:
    warn(
        "EDGE_PROXY_AUTH",
        "unset — requests proxied by our own Vercel frontend cannot be identified, "
        "so browser traffic resolves to the Vercel egress hop (one shared bucket)",
    )
else:
    ok(
        "EDGE_PROXY_AUTH",
        f"set ({len(settings.edge_proxy_auth)} chars), "
        f"+{settings.edge_proxy_auth_hops} hop for stamped requests",
    )

# ── Boot gates that are already proven by get_settings() above ────────────
print("\n── Boot-gated settings (all passed, or we would not be here) ──")
ok("TRUSTED_HOSTS", settings.trusted_hosts or "<empty>")
ok("APP_URL", settings.app_url)
ok(
    "MEDIAMTX_HOOK_SECRET",
    "set (not the development default)"
    if settings.mediamtx_hook_secret != _DEFAULT_HOOK_SECRET
    else "<DEFAULT>",
)
ok(
    "ADMIN_SETUP",
    "disabled"
    if not settings.admin_setup_enabled
    else "ENABLED (token set) — remove once the first admin exists",
)

# ── Values that only warn ────────────────────────────────────────────────
print("\n── Operational posture ──")
redis_url = os.environ.get("REDIS_URL", "").strip()
if not redis_url or redis_url == "redis://redis:6379":
    warn(
        "REDIS_URL",
        "unset or the compose default — shared rate limits, webhook "
        "idempotency and presign sessions fall back to per-process memory/DB",
    )
else:
    ok("REDIS_URL", "set")

hook_ips = os.environ.get("MEDIAMTX_HOOK_ALLOWED_IPS", "").strip()
if not hook_ips:
    warn(
        "MEDIAMTX_HOOK_ALLOWED_IPS",
        "unset — /api/internal/mediamtx/* is reachable "
        "from the whole internet, guarded only by the shared secret",
    )
else:
    ok("MEDIAMTX_HOOK_ALLOWED_IPS", hook_ips)

paystack = os.environ.get("PAYSTACK_SECRET_KEY", "").strip()
mode = (
    "LIVE (sk_live_…)"
    if paystack.startswith("sk_live_")
    else "test (sk_test_…)"
    if paystack.startswith("sk_test_")
    else "unset/placeholder"
)
if strict and mode.startswith("LIVE") and os.environ.get("STAGING_DEPLOYMENT"):
    fail(
        "PAYSTACK_SECRET_KEY", f"{mode} on a STAGING_DEPLOYMENT — would refuse to boot"
    )
else:
    ok("PAYSTACK_SECRET_KEY", mode)

ok("MFA_REQUIRED", str(settings.mfa_required))
ok("EMAIL_VERIFICATION_REQUIRED", str(settings.email_verification_required))
ok(
    "STAGING_DEPLOYMENT / IS_PULL_REQUEST",
    f"{flag('STAGING_DEPLOYMENT')} / {flag('IS_PULL_REQUEST')}",
)

print("\n" + "=" * 68)
print(f"  {len(FAILS)} failure(s), {len(WARNS)} warning(s)")
print("=" * 68)
sys.exit(1 if FAILS else 0)
