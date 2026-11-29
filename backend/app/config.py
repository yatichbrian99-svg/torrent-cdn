import json
import logging
import os
import time
import urllib.request
from datetime import UTC
from email.utils import parsedate_to_datetime
from functools import lru_cache
from urllib.parse import urlparse

from pydantic import ConfigDict
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)

# The development default for MEDIAMTX_HOOK_SECRET (see Settings); production
# treats it as "no secret at all".
_DEFAULT_HOOK_SECRET = "local-dev-hook-secret-0123456789abcdef"

# Environments that get every safety gate. "staging" is listed so a service
# can declare itself honestly instead of pretending to be production, without
# getting the relaxed development behaviour.
_STRICT_ENVS = frozenset({"production", "staging"})


class Settings(BaseSettings):
    model_config = ConfigDict(env_file=".env", case_sensitive=False)

    # App
    # One of production / staging / development. Anything else — including an
    # UNSET value — is treated as production at startup (fail closed), because
    # the difference between the three is which safety gates run, and a typo
    # must not silently switch them off. See get_settings().
    app_env: str = ""
    # True when this process is a Render pull-request preview (Render sets
    # IS_PULL_REQUEST=true). Derived in get_settings(); a preview runs the
    # strict gates but must never enable the one-time /auth/setup bootstrap or
    # hold a live payment key.
    is_preview: bool = False
    app_url: str = "http://localhost:3000"
    # Custom domain for production (e.g. https://torrentcdn.com)

    # Database
    # For Supabase: postgresql://postgres.xxxxx:password@aws-0-xxx.pooler.supabase.com:6543/postgres
    database_url: str = "postgresql://user:password@postgres:5432/torrentcdn"

    # Redis
    # For Upstash/Redis Cloud, set the full redis:// URL
    redis_url: str = "redis://redis:6379"

    # S3-compatible Storage (MinIO for local, Supabase Storage / AWS S3 / Backblaze B2 for production)
    # For Supabase Storage: endpoint is project-ref.supabase.co/storage/v1/s3
    minio_endpoint: str = "minio:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "torrent-cdn-files"
    minio_secure: bool = False
    # Public URL for direct file access (e.g., Supabase Storage: https://project-ref.supabase.co/storage/v1/object/public/bucket/
    # MinIO public URL (should include bucket path for both local and Supabase)
    # Local: http://localhost:9000/torrent-cdn-files
    # Supabase: https://project-ref.supabase.co/storage/v1/object/public/torrent-cdn-files
    minio_public_url: str = "http://localhost:9000/torrent-cdn-files"
    # Region for S3-compatible storage (required by some providers like AWS S3)
    minio_region: str = "us-east-1"

    # JWT — Authentication tokens
    jwt_secret: str = "changeme"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 1440  # 24 hours

    # Separate secret for email verification tokens (different from auth JWT)
    jwt_verify_secret: str = ""
    # Separate secret for password reset tokens
    jwt_reset_secret: str = ""

    # Admin bootstrap: when True, /auth/setup can promote users to admin.
    # Set ADMIN_SETUP_ENABLED=true temporarily to create the first admin, then disable it.
    admin_setup_enabled: bool = False
    # Optional bootstrap secret (ADMIN_SETUP_TOKEN): when set, POST /auth/setup
    # requires ?token=<value> (constant-time compared). With this set, an
    # accidentally-left-on ADMIN_SETUP_ENABLED no longer lets any authenticated
    # user self-promote — the operator holds the only key to the door.
    admin_setup_token: str = ""

    # API docs (Swagger UI / ReDoc / OpenAPI schema). Off in production by
    # default — the public schema hands attackers a precise route map (OWASP
    # API3:2019). Set ENABLE_API_DOCS=true to force them on in production.
    api_docs_enabled: bool = False

    # Paystack (Kenya — Stripe does not support merchant accounts registered
    # in Kenya). Same secret key signs both API calls AND webhooks
    # (x-paystack-signature, HMAC-SHA512); there is no separate webhook secret.
    # Plan amounts are in the currency's smallest unit (KES cents), so
    # 400000 = KES 4,000/month.
    paystack_secret_key: str = "sk_test_xxx"
    paystack_currency: str = "KES"
    paystack_plan_pro: str = "PLN_pro_monthly"
    paystack_plan_business: str = "PLN_business_monthly"
    paystack_amount_pro: int = 400000
    paystack_amount_business: int = 1200000

    # Payout guard rails (KES cents). A single admin action must not be able to
    # drain the balance: one transfer is capped, the day's total is capped, and
    # anything above the approval threshold is recorded but NOT sent until a
    # second admin approves it. Override with PAYOUT_MAX_CENTS,
    # PAYOUT_DAILY_CAP_CENTS, PAYOUT_APPROVAL_THRESHOLD_CENTS.
    payout_max_cents: int = 5_000_000  # KES 50,000 per transfer
    payout_daily_cap_cents: int = 20_000_000  # KES 200,000 per day
    payout_approval_threshold_cents: int = 2_000_000  # KES 20,000

    # Resend (transactional email)
    resend_api_key: str = ""
    # From: address for every system email. Any local part at the Resend-verified
    # domain works; notifications@ is deliberately separate from the human
    # mailboxes (hello@/yatich@/partnerships@) so a reset/verification mail is
    # never mistaken for a person writing back. Override with RESEND_FROM
    # (Render dashboard) without a deploy.
    resend_from: str = "TorrentCDN <notifications@torrentcdn.store>"

    # ── Mail infrastructure (Posta) ────────────────────────────────────────
    # Posta is a SEPARATE self-hosted service (deploy/posta/) — TorrentCDN
    # talks to it over its HTTP API only, through app/mail/. Nothing in the
    # product imports Posta directly, so the provider stays replaceable.
    #
    # Provider selection: "" / "auto" = Posta when configured, else the legacy
    # Resend path, else send nothing. "posta" / "resend" pin one explicitly
    # (and fail at startup in production if its credentials are missing).
    mail_provider: str = ""
    posta_base_url: str = ""
    posta_api_key: str = ""
    # Workspace-scoped API keys already imply the workspace; only needed for
    # JWT/management calls. Kept for the operator's convenience.
    posta_workspace_id: str = ""
    posta_timeout_seconds: float = 10.0
    posta_max_attempts: int = 3
    # Secret Posta uses to sign its `email.inbound` webhook TO us
    # (X-Posta-Signature, HMAC-SHA256 over the raw body). Empty = inbound
    # stays closed; the webhook route then answers 503 rather than trusting
    # unverified payloads.
    #
    # NOTE: POSTA_INBOUND_WEBHOOK_SECRET (Posta's own env) is a DIFFERENT
    # secret — it authenticates mail being ingested INTO Posta. Keeping them
    # separate means one leaked value cannot forge traffic in both directions.
    mail_inbound_signing_secret: str = ""
    mail_inbound_enabled: bool = True
    # Sender identity for the mail abstraction. Empty falls back to RESEND_FROM
    # / the shared notifications@ default, so there is one sending identity.
    mail_from: str = ""
    mail_reply_to: str = ""

    # CSP
    csp_report_url: str = "/csp-report"
    csp_report_only: bool = False  # If True, use Content-Security-Policy-Report-Only instead of enforcing

    # CORS
    cors_origins: str = "http://localhost:3000,http://frontend:3000"
    # Empty by default ON PURPOSE: development accepts any Host header anyway, and
    # in production/staging an empty list is a boot failure (see get_settings())
    # rather than a silent fallback to "allow everything" or, worse, a stale
    # wildcard like *.vercel.app that lets any Vercel deployment through.
    trusted_hosts: str = ""
    # How many reverse proxies sit between the public internet and this
    # process. get_client_ip() reads the Nth entry FROM THE RIGHT of
    # X-Forwarded-For and nothing else, so a client-supplied entry on the left
    # can never become "the client".
    #
    # Verified chain (2026-11, see docs/security/ASSESSMENT.md §V-03):
    #   client → Cloudflare edge → Render load balancer → this process
    # Render APPENDS the connecting IP and never strips an inbound header, and
    # Cloudflare appends the client's real IP, so the header arrives as
    #   <client>, <cloudflare edge>
    # and the socket peer is a private 10.x Render address. Hence 2.
    #
    # 0 (the default) trusts NOTHING: the socket peer is used and X-Forwarded-For
    # is ignored entirely. That is safe behind a proxy but collapses every user
    # into the proxy's single bucket, so production must set it explicitly.
    # If the header carries fewer entries than the configured hops, the peer is
    # used (never an earlier, client-influenced entry).
    trusted_proxy_hops: int = 0

    # Extra proxies this deployment's OWN same-origin frontend inserts when it
    # proxies a request here (the Vercel rewrite: browser → Vercel edge →
    # Cloudflare → Render). Only applied to requests that carry a VALID
    # EDGE_PROXY_AUTH header — the shared secret, so the extra hop cannot be
    # claimed by a client. Set to 0 if the frontend stops proxying.
    edge_proxy_auth_hops: int = 1

    # Same-origin proxy authentication (EDGE_PROXY_AUTH). The app's own
    # frontend middleware injects this shared secret as the
    # `x-edge-proxy-auth` header on every request it proxies to this backend
    # (Vercel rewrite → Render). A request carrying the correct secret is
    # known to have passed through our frontend, so get_client_ip() counts
    # `edge_proxy_auth_hops` extra hops for it — the browser is then one entry
    # further from the right than it is for a direct request. Without it, all
    # browser traffic resolves to the Vercel egress hop (dynamic, unpublished,
    # cannot be hop-counted away) and every user shares one rate-limit bucket.
    # The secret is unforgeable by clients, so they cannot claim the extra hop
    # and shift the count onto an entry they control. Must be a long random
    # string; set the SAME value on frontend (EDGE_PROXY_AUTH) and backend.
    # Empty = the extra hop can never be claimed.
    edge_proxy_auth: str = ""

    # Live stack (mediamtx / RTMP) — shared with the worker in local-dev only.
    mediamtx_hook_secret: str = _DEFAULT_HOOK_SECRET
    # Optional source restriction for /api/internal/mediamtx/* (comma-separated
    # IPs/CIDRs). Empty = no restriction (an existing deployment keeps working).
    #
    # The hook secret is the only barrier between the internet and those routes
    # on Render, and it has to travel in a URL: MediaMTX 1.11's auth hook is a
    # URL and cannot carry a custom header (verified against the MediaMTX docs
    # for 1.11-1.21 — the request is a URL plus a fixed JSON body). So a proxy
    # log somewhere will contain it. Set this to the media edge's public IP and
    # a leaked secret alone is no longer enough to reach the hook.
    #
    # Checked against the RESOLVED client IP (get_client_ip / V-03), not the
    # socket peer: the peer at the app is Cloudflare's edge, so a peer-based
    # list could only ever name Cloudflare. A malformed entry fails closed.
    mediamtx_hook_allowed_ips: str = ""
    live_token_rate_limit: int = 60000
    mediamtx_rtmp_bind: str = "0.0.0.0"

    # Limits
    # 2GB — the app's own ceiling for a single file. Supabase Storage free tier
    # hard-caps objects at 50MB regardless of this value (the 50MB cap is a
    # plan limit, not ours); on a plan/provider without a per-file cap (e.g.
    # Cloudflare R2, Backblaze B2, Supabase Pro) this is the real limit.
    max_upload_size_mb: int = 2048
    # max events per minute per IP. Generous: the embed player legitimately
    # posts chunk_downloaded up to 1/sec per active viewer (throttled in
    # VideoPlayer), and NAT/shared IPs (offices, schools, mobile carriers —
    # the Kenya market) serve several viewers per public IP.
    rate_limit_analytics: int = 600  # max events per minute per IP
    # Global per-IP request budget — a BURST CAP, not the primary flood gate.
    # 120/10s (12 req/s sustained): the dashboard fires ~6-9 concurrent authed
    # GETs on mount (me/referral/api-key/verification/bandwidth/mfa/files +
    # navbar me/notifications), and NAT'd users sharing one IP each add a page
    # burst — a budget below that self-tripped normal use. The real anti-abuse
    # weight lives in the per-route limiters (login lockout, register,
    # uploads/hour, analytics/min, public-file/min); this one only stops gross
    # bursts (a browser page does ~1-2 bursts of <10). Sizing: 300 per 10s
    # (30 req/s sustained) keeps a SHARED public IP — school/office NAT,
    # mobile-carrier CGNAT, both common for streaming audiences — comfortable:
    # a dashboard load fires ~7 calls, so 300 covers ~40 concurrent users on
    # one IP before it matters, while genuine abuse (a scraping loop) still
    # trips it. The old 120/10s 429'd unrelated users behind one shared IP
    # ("Rate limit exceeded" on login→dashboard for everyone on that cell).
    # The already-route-limited public endpoints (analytics/event,
    # analytics/public, files/public), /auth/*, and the live viewer hot path
    # are exempt from this budget entirely — see RateLimitMiddleware.
    rate_limit_global: int = 300    # max requests per window per IP
    rate_limit_window_seconds: int = 10  # sliding window for global rate limit
    # Per-IP upload throttling (F-05 hardening): max upload requests per IP per
    # window. Protects storage/bandwidth from bulk-automated upload abuse — the
    # global limiter only paces request rate, not cumulative uploads.
    rate_limit_uploads: int = 10           # max uploads per IP per window
    rate_limit_uploads_window: int = 3600  # window in seconds (1 hour)
    # R-11: chunk PUTs are exempt from the GLOBAL burst limiter (a real upload is
    # dozens of back-to-back requests), and before this they had no budget of
    # their own beyond auth + bounds. 600/min is 10 chunks/second sustained —
    # far above a 100MB upload (25 chunks) and far below a hammer that could
    # fill the temp disk or keep the session store hot.
    # R-11: chunk PUTs per account per minute. Sized for a multi-GB file uploaded
    # over several parallel streams (1200 × 4 MiB ≈ 4.7 GiB/min), not for browsing.
    rate_limit_chunks: int = 1200
    rate_limit_chunks_window: int = 60
    # R-02: FAILED logins per IP regardless of the email in the body, so a rotating
    # address cannot dodge the cost of the hash. Failures only, and 100 per 15 min:
    # carrier-grade NAT and office egress put many real users on one IP, so a
    # per-attempt or small ceiling would lock out a shared network rather than an
    # attacker. The per-(IP,email) lockout still guards individual accounts.
    rate_limit_login_failures_per_ip: int = 100
    rate_limit_login_failures_window: int = 900

    # Scaling (see render.yaml / Dockerfile): asyncpg pool size PER gunicorn
    # worker. Keep workers × db_pool_max_size under the Supabase pooler's
    # connection cap (free tier ~60) or PgBouncer rejects connections.
    # db_pool_acquire_timeout bounds how long a request waits for a pool slot
    # when the pool is exhausted — past it the request returns a retryable 503
    # (asyncio.TimeoutError → 503 handler in main.py) instead of hanging until
    # the client or gunicorn gives up. Env: DB_POOL_MIN_SIZE / DB_POOL_MAX_SIZE
    # / DB_POOL_ACQUIRE_TIMEOUT.
    db_pool_min_size: int = 2
    db_pool_max_size: int = 10
    db_pool_acquire_timeout: float = 10.0

    # Referral program: LIFETIME cap on the bonus GB a single referrer can earn
    # (they get +10GB per successful referral; LEAST clamps the running total at
    # this value). Without a cap, referral farming — many accounts registered
    # against one code — grants unlimited free bandwidth; the cap bounds the
    # abuse to the per-IP registration throttle alone. Existing balances are
    # grandfathered (never reduced), only future growth is capped.
    referral_bonus_cap_gb: int = 100

    # Orphaned-object sweep cadence (production background task that deletes
    # storage objects PUT but never finalized). Env: ORPHAN_SWEEP_INTERVAL_SECONDS.
    orphan_sweep_interval_seconds: int = 900  # 15 min

    # Clock-skew guard (production)
    # JWT exp (email verify 24h, password reset 1h) is minted and validated
    # against the local clock, so a badly drifted instance silently shortens or
    # lengthens token lifetimes. Fail loudly at startup if the app clock is more
    # than this many minutes off a public NTP reference (env: CLOCK_SKEW_MAX_MINUTES).
    clock_skew_max_minutes: int = 5

    # Email verification
    # In production, users must verify their email before they can log in.
    # In development, this is disabled so you don't need a working email service.
    email_verification_required: bool = False  # overridden by env var

    # Two-factor authentication (TOTP, stdlib — see app/mfa.py)
    # Lifetime of the password-half MFA step token minted at login. Keep short:
    # the user must present their authenticator code before it expires.
    mfa_expire_minutes: int = 5
    # Require every account to enroll in 2FA. When True, login hands MFA-less
    # users a short-lived mfa_token + needs_setup instead of a session token;
    # they must scan the authenticator QR (via /auth/mfa/setup) and present a
    # code before any session is minted (/auth/mfa/confirm enrolls them).
    # Defaults to False in dev so tests/older clients behave as before; forced
    # True in production unless MFA_REQUIRED=false is set explicitly (same
    # posture as email_verification_required).
    mfa_required: bool = False

    # Opt-in malware scanning (see app/malware_scan.py). Without a key the
    # feature is OFF and every upload is treated as clean (fail-open). With a
    # key, finalized uploads are checked and definitively-malicious files are
    # rejected (422 + object deleted). VirusTotal free tier uploads ≤32MB.
    virustotal_api_key: str = ""
    virustotal_max_upload_mb: int = 32

    # MalwareBazaar (abuse.ch) — free hash-lookup database, requires Auth-Key
    # Register at https://bazaar.abuse.ch/register/ for a free key.
    malwarebazaar_api_key: str = ""

    # Database-by-keyword ingest helpers: env-mapped aliases for the two env
    # variables we actually bind at runtime (postgres_user / postgres_password,
    # minio_root_user / minio_root_password). Kept on Settings only so the
    # existing test fixtures that monkeypatch env vars never need to know the
    # DB-BY-KEYWORD parameter names; they just set/override
    # POSTGRES_USER / POSTGRES_PASSWORD / MINIO_ROOT_USER /
    # MINIO_ROOT_PASSWORD and Settings still constructs cleanly.
    postgres_user: str = ""
    postgres_password: str = ""
    minio_root_user: str = ""
    minio_root_password: str = ""

    # model_config is defined at the top of the class (Pydantic v2 style)

    @property
    def strict_env(self) -> bool:
        """True for production and staging — every safety gate applies.

        Development is the only relaxed environment, and it can only be
        entered by declaring APP_ENV=development explicitly (get_settings()
        maps an unset/unknown value to production).
        """
        return self.app_env in _STRICT_ENVS


# Accepted APP_ENV values and their aliases. Anything not in here is NOT an
# environment this code knows how to relax for, so it is treated as production.
_APP_ENV_ALIASES = {
    "production": "production",
    "prod": "production",
    "staging": "staging",
    "stage": "staging",
    "development": "development",
    "dev": "development",
}


def _normalize_app_env(settings: Settings) -> str:
    """Resolve APP_ENV to one of production/staging/development, failing closed.

    Strictness is gated on an explicit APP_ENV, never on "does this look like
    Render": the env var is what the operator declares, and an unset, empty,
    misspelled or unknown value is treated as PRODUCTION rather than as a safe
    default. Otherwise a typo (APP_ENV=prodduction) or a missing variable would
    silently drop every production gate — fail-open exactly where the gates
    matter most.
    """
    raw = (settings.app_env or "").strip().lower()
    resolved = _APP_ENV_ALIASES.get(raw)
    if resolved is None:
        logger.warning(
            "APP_ENV=%r is not one of production/staging/development — treating this "
            "process as PRODUCTION (fail closed). Set APP_ENV explicitly.",
            settings.app_env,
        )
        resolved = "production"
    settings.app_env = resolved
    return resolved


def _derive_mail_secret(jwt_secret: str, purpose: str) -> str:
    """Per-purpose subkey for an emailed token, as a hex string (V-11).

    Rotation caveat, stated so nobody is surprised: these are derived from
    `JWT_SECRET`, so rotating it invalidates outstanding verify/reset links (they
    are 24h and 1h lived, and a rotation is a security event anyway). Set
    `JWT_VERIFY_SECRET` / `JWT_RESET_SECRET` explicitly to decouple them.
    """
    from .keyderivation import derive_purpose_key

    return derive_purpose_key(jwt_secret, purpose).hex()


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    _normalize_app_env(settings)
    # Render marks pull-request previews with IS_PULL_REQUEST=true. A preview
    # copies its base service's settings, so it is the one place where the
    # production bootstrap flag and production payment keys can leak into a
    # throwaway instance that anyone with a PR can reach.
    settings.is_preview = os.environ.get("IS_PULL_REQUEST", "").strip().lower() == "true"
    # The AI console's simulated checkout settles a purchase without a payment
    # provider. "Not production" was the old scope, which left staging — a real
    # deployment with real accounts — able to mint credits. Development is the
    # only environment it may exist in, and a real deployment refuses to start
    # with it set rather than booting with a seam nobody can see.
    if os.environ.get("TCDN_AI_FAKE_CHECKOUT", "").strip().lower() in {
        "1",
        "true",
        "yes",
    } and settings.strict_env:
        raise ValueError(
            f"TCDN_AI_FAKE_CHECKOUT is development-only (APP_ENV={settings.app_env}): "
            "the simulated checkout credits an account without a payment provider. "
            "Unset it, or use APP_ENV=development for the test seam."
        )
    # Fail closed: never allow the default/placeholder JWT secret, in ANY environment.
    # An attacker who can forge JWTs can impersonate any user, including admins.
    if settings.jwt_secret == "changeme" or len(settings.jwt_secret) < 32:
        raise ValueError(
            "JWT_SECRET must be at least 32 characters and not equal to 'changeme'"
        )
    # Derive the verification/reset signing secrets if they are not set
    # explicitly. HKDF with a purpose label, not `sha256(JWT_SECRET + "__x__")`:
    # the old form was cross-protocol key reuse with weak domain separation
    # (V-11) — a value that is only "the JWT secret with a suffix" is one leak
    # away from being the session key, and the suffix convention is the only
    # thing keeping the purposes apart.
    if not settings.jwt_verify_secret:
        settings.jwt_verify_secret = _derive_mail_secret(
            settings.jwt_secret, "email-verification"
        )
    if not settings.jwt_reset_secret:
        settings.jwt_reset_secret = _derive_mail_secret(
            settings.jwt_secret, "password-reset"
        )
    if settings.strict_env:
        # ── Staging safety gate ─────────────────────────────────────────────
        # Staging runs the same production gates on purpose (APP_ENV=production,
        # TCDN_AI_ENVIRONMENT=production) so the deployed code path is the one
        # that ships. That removes the one signal config could otherwise use to
        # tell "this must never touch real money" apart from production, so
        # render.staging.yaml sets STAGING_DEPLOYMENT=true and this gate refuses
        # to boot with a Paystack LIVE key in either key slot. A live key here
        # would take real card payments and, with the payout code enabled, sign
        # real transfers — a staging flag is exactly the mistake this prevents.
        staging_deployment = os.environ.get("STAGING_DEPLOYMENT", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if staging_deployment or settings.is_preview:
            live = [
                name
                for name in ("PAYSTACK_SECRET_KEY", "TCDN_AI_PAYSTACK_SECRET_KEY")
                if os.environ.get(name, "").strip().startswith("sk_live_")
            ]
            if live:
                where = "a pull-request preview" if settings.is_preview else "staging"
                raise ValueError(
                    f"this process is {where} but "
                    + " and ".join(live)
                    + " holds a Paystack LIVE key; non-production deployments must use sk_test_ keys"
                )

        # A preview instance is reachable by anyone who can open a pull request,
        # so it must not carry the one-time admin bootstrap — it would hand out
        # admin on a throwaway database, and (worse) the same flag/token pair is
        # what promotes the FIRST admin on production.
        if settings.is_preview and settings.admin_setup_enabled:
            raise ValueError(
                "refusing to start a pull-request preview with ADMIN_SETUP_ENABLED="
                "true — /auth/setup must never be open on a preview environment. "
                "Set ADMIN_SETUP_ENABLED=false (or use previewValue in render.yaml)."
            )
        # Warn loudly (but don't crash) if placeholder credentials are detected
        if settings.minio_secret_key == "minioadmin":
            logger.warning(
                "MINIO_SECRET_KEY is the insecure default 'minioadmin' — set a real secret in production"
            )
        if settings.paystack_secret_key in ("sk_test_xxx", "sk_live_xxx"):
            logger.warning(
                "PAYSTACK_SECRET_KEY looks like a placeholder — set a real Paystack secret key in production"
            )
        # Redis is an optional dependency (fail-open fallbacks), so this is a
        # WARNING not a hard failure — but a production deploy without it
        # silently loses shared rate limits, webhook idempotency, presign
        # sessions, and the session-revocation fast path. Fail loudly so an
        # operator who forgot REDIS_URL (or left the docker-compose default)
        # sees it at startup instead of in the admin health dashboard.
        redis_url = os.environ.get("REDIS_URL", "").strip()
        if not redis_url or redis_url == "redis://redis:6379":
            logger.warning(
                "REDIS_URL is %r — Redis features (shared rate limits, webhook "
                "idempotency, presign sessions) will fall back to in-memory/DB. "
                "Set REDIS_URL to your managed Redis connection string in production.",
                redis_url or "unset",
            )
        # Per-IP rate limits resolve the client from the Nth X-Forwarded-For
        # entry from the right (TRUSTED_PROXY_HOPS). These are warnings, not
        # boot failures: a wrong count degrades rate limiting (everyone shares
        # the proxy's bucket, or limits key on the wrong hop) rather than
        # opening an attack path — the resolver itself ignores a forged leading
        # entry, which is what made the old TRUSTED_PROXIES scheme exploitable.
        if settings.trusted_proxy_hops < 1:
            logger.warning(
                "TRUSTED_PROXY_HOPS is %d — X-Forwarded-For is ignored and every request "
                "is keyed on the socket peer. Behind Render (Cloudflare + Render LB) that "
                "is Render's private proxy address, i.e. ONE shared rate-limit bucket for "
                "all users. Set TRUSTED_PROXY_HOPS=2.",
                settings.trusted_proxy_hops,
            )
        elif settings.trusted_proxy_hops != 2:
            logger.warning(
                "TRUSTED_PROXY_HOPS=%d — the verified Render chain (client → Cloudflare → "
                "Render load balancer → app) has 2 hops. Re-probe before changing this.",
                settings.trusted_proxy_hops,
            )
        if not settings.edge_proxy_auth:
            logger.warning(
                "EDGE_PROXY_AUTH is unset — requests proxied by our own Vercel frontend "
                "cannot be identified, so they resolve to the Vercel egress hop instead of "
                "the browser. Rate limits then bucket all proxied traffic together."
            )
        # Settings that make a production deploy unsafe on their own. These
        # REFUSE TO BOOT rather than logging an error: an error line scrolls past
        # in a deploy log, while the process serving the open door keeps
        # running. A refused deploy is noticed within seconds.
        unsafe: list[str] = []

        # The MediaMTX hooks (/api/internal/mediamtx/*) are internet-reachable
        # on Render: the onrender.com subdomain is public and only the Vercel
        # edge marker separates them from the world, which a direct request
        # simply omits. Without the shared secret anyone could call the publish
        # auth hook to guess stream keys or wipe a live channel's swarm state
        # via /not-ready. A placeholder secret is the same as none.
        if settings.mediamtx_hook_secret in ("", _DEFAULT_HOOK_SECRET):
            unsafe.append(
                "MEDIAMTX_HOOK_SECRET is unset or still the development default — the "
                "publicly reachable MediaMTX hook endpoints would accept unauthenticated "
                "publish/read/not-ready calls. Set a real secret (render.yaml generates one)."
            )

        # TrustedHostMiddleware falls back to allowing every Host header when
        # TRUSTED_HOSTS is empty, and with no absolute-URL generation from the
        # request there is little to gain from that latitude. Require the list
        # explicitly so host allow-listing is a decision, not a default.
        if not settings.trusted_hosts.strip():
            unsafe.append(
                "TRUSTED_HOSTS is empty — trusted host enforcement would fall back to "
                "accepting any Host header. Set it to your real hostnames "
                "(e.g. www.torrentcdn.store,torrent-cdn.onrender.com)."
            )

        # Admin bootstrap without a token is an open admin-promotion door: any
        # authenticated user can promote themselves (or anyone) while the flag
        # is up.
        if settings.admin_setup_enabled and not settings.admin_setup_token:
            unsafe.append(
                "ADMIN_SETUP_ENABLED=true without ADMIN_SETUP_TOKEN — POST /auth/setup "
                "would be open to ANY authenticated user. Set ADMIN_SETUP_TOKEN, or "
                "disable ADMIN_SETUP_ENABLED now that the first admin exists."
            )

        # APP_URL drives every user-facing link the backend emits (email
        # verification, password reset, referral URLs, billing redirects, embed
        # URLs, and the CSP media/connect-src). A stale value silently breaks
        # email verification: the link points at a dead domain and users can
        # never verify. Fail loudly instead of shipping a broken link.
        parsed = urlparse(settings.app_url)
        app_host = (parsed.hostname or "").lower()
        app_scheme = parsed.scheme.lower()  # urllib.parse already lowercases, kept for clarity
        if app_host in ("localhost", "127.0.0.1"):
            unsafe.append(
                f"APP_URL points at localhost ({settings.app_url}) in production — email "
                "verification/reset links would point at localhost. Set APP_URL to your "
                "real frontend domain."
            )
        elif app_host in ("torrentcdn.com", "www.torrentcdn.com"):
            # The apex torrentcdn.com no longer resolves (confirmed dead DNS).
            # The canonical frontend domain is www.torrentcdn.store. Correct it
            # for this process and tell the operator to fix the env var.
            logger.warning(
                "APP_URL (%s) points at the dead torrentcdn.com domain — overriding to "
                "https://www.torrentcdn.store for this process. Update APP_URL in the Render "
                "dashboard to https://www.torrentcdn.store and redeploy so the fix is permanent.",
                settings.app_url,
            )
            settings.app_url = "https://www.torrentcdn.store"
        elif not app_scheme or not app_host:
            # No scheme or no hostname (e.g. empty, "torrentcdn.store", "http://") —
            # links built from it are unresolvable.
            unsafe.append(
                f"APP_URL ({settings.app_url!r}) has no usable scheme/hostname in "
                "production — email verification/reset links would be broken. Set "
                "APP_URL to your real frontend domain, e.g. https://www.torrentcdn.store."
            )
        elif app_scheme == "http":
            # Plain http:// in production: HSTS makes browsers block http links,
            # so email verification/reset would still appear to "go nowhere".
            # Upgrade the scheme for this process and tell the operator.
            upgraded = "https://" + settings.app_url.split("://", 1)[1]
            logger.warning(
                "APP_URL uses http:// — upgraded to %s for this process. Set APP_URL "
                "to an https:// URL in the Render dashboard.",
                upgraded,
            )
            settings.app_url = upgraded

        # In production, email verification is required by default
        # (unless explicitly disabled via env var EMAIL_VERIFICATION_REQUIRED=false)
        if not os.environ.get("EMAIL_VERIFICATION_REQUIRED"):
            settings.email_verification_required = True
        # In production, two-factor authentication is required for every account
        # by default (unless explicitly disabled via env var MFA_REQUIRED=false).
        # Login then refuses to mint a session until the user enrolls: no MFA on
        # the account means the login response carries needs_setup and the client
        # walks through /auth/mfa/setup + /auth/mfa/confirm before getting a token.
        if not os.environ.get("MFA_REQUIRED"):
            settings.mfa_required = True

        # Refuse to boot. Deploying with one of these is a live misconfiguration,
        # not a preference: a startup error is seen and retried, while a running
        # process with an open /auth/setup or a localhost APP_URL silently does
        # the wrong thing for as long as it stays up.
        if unsafe:
            raise ValueError(
                "refusing to start with an unsafe production configuration:\n  - "
                + "\n  - ".join(unsafe)
            )

    # Mail configuration gate (app/mail/service.py). Runs in every environment
    # because a typo'd MAIL_PROVIDER is a bug everywhere; it only RAISES in
    # production, and only when a provider is explicitly pinned without its
    # credentials. Default auto mode never raises, so a local checkout and the
    # current Resend-only deployment keep working untouched.
    from .mail.service import validate_mail_configuration

    validate_mail_configuration(settings)
    return settings


def _fetch_reference_epoch(timeout: float = 5.0) -> float | None:
    """Best-effort fetch of an authoritative UTC epoch from a public NTP-over-HTTP source.

    Tries several reliable endpoints in order; returns the first usable epoch or
    None if every source is unreachable/malformed. Never raises — the clock
    guard must be fail-open (an NTP outage must not block or crash startup).
    """
    # 1) Cloudflare trace endpoint — plain `ts=<unix epoch>` line, no JSON
    try:
        with urllib.request.urlopen(
            "https://www.cloudflare.com/cdn-cgi/trace", timeout=timeout
        ) as resp:
            for line in resp.read().decode("utf-8", "replace").splitlines():
                if line.startswith("ts="):
                    return float(line.split("=", 1)[1])
    except Exception:
        pass

    # 2) HTTP Date header from a reliable CDN edge (NTP-synced). HTTP dates are
    #    naive UTC — pin tzinfo to UTC before .timestamp(), otherwise it is
    #    interpreted as local time and the skew reading is garbage.
    try:
        req = urllib.request.Request("https://www.google.com/", method="HEAD")
        # Some CDN edges reject requests without a User-Agent (403/400) — set one
        # so the primary reference source is reliable in production.
        req.add_header("User-Agent", "torrent-cdn-clock-guard/1.0")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            date_hdr = resp.headers.get("Date")
            if date_hdr:
                dt = parsedate_to_datetime(date_hdr)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                return dt.timestamp()
    except Exception:
        pass

    # 3) worldtimeapi JSON fallback
    try:
        with urllib.request.urlopen(
            "https://worldtimeapi.org/api/timezone/Etc/UTC", timeout=timeout
        ) as resp:
            data = json.load(resp)
            ut = data.get("unixtime")
            if ut:
                return float(ut)
    except Exception:
        pass

    return None


def check_clock_skew(settings: Settings | None = None) -> None:
    """Startup clock-skew guard (production only, fail-open).

    Compares the local clock against a public NTP-over-HTTP reference and logs
    an ERROR if the app clock deviates by more than ``clock_skew_max_minutes``.
    JWT ``exp`` (email verify 24h, password reset 1h) is minted/validated against
    the local clock, so a badly drifted instance silently breaks token lifetimes
    — fail loudly instead. Never raises: an unreachable reference logs a warning
    and the process continues.
    """
    s = settings or get_settings()
    if not s.strict_env:
        return

    threshold_seconds = s.clock_skew_max_minutes * 60
    try:
        ref_epoch = _fetch_reference_epoch()
        if ref_epoch is None:
            logger.warning(
                "Clock skew check skipped — no NTP reference reachable (fail-open)"
            )
            return
        skew_seconds = abs(time.time() - ref_epoch)
        if skew_seconds > threshold_seconds:
            logger.error(
                "CLOCK SKEW: app clock is %d seconds off real time (threshold %ds) — "
                "JWT expiries (email verify 24h, password reset 1h) will be wrong. "
                "Check instance time / NTP sync.",
                int(skew_seconds),
                threshold_seconds,
            )
        else:
            logger.info(
                "Clock skew check OK: app clock within %ds of real time",
                int(skew_seconds),
            )
    except Exception as e:
        logger.warning("Clock skew check skipped — error: %s", e)
