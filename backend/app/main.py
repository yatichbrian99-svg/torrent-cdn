import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

logger = logging.getLogger(__name__)

import os
import threading

from .ai import routes as ai_routes
from .ai.errors import AIError, PayloadTooLarge
from .ai.mount import decide_ai_mount
from .ai.routes import ai_error_handler, ai_redis_error_handler
from .ai.store import AI_TABLES_DDL
from .config import check_clock_skew
from .config import get_settings as get_host_settings
from .database import (
    API_KEYS_TABLE_DDL,
    CORE_TABLES_DDL,
    LIVE_TABLES_DDL,
    NOTIFICATIONS_TABLE_DDL,
    PAYOUTS_TABLE_DDL,
    USERS_TABLE_DDL,
    close_db,
    close_redis,
    get_db_pool,
    pool_wait_budget,
)
from .log_redaction import install_access_log_redaction
from .routes import (
    admin,
    analytics,
    auth,
    billing,
    csp,
    files,
    live,
    live_internal,
    notifications,
    payouts,
    upload,
    verification,
)
from .security import enforce_max_size, get_client_ip

settings = get_host_settings()

# TCDN-AI: feature flag lives OUTSIDE the TCDN_AI_ prefix so the CDN can import
# the backend without any AI configuration present. Default is OFF. When off the
# app does not mount /api/ai/v1, does not run AI_TABLES_DDL, and does not start
# the AI background sweep.
#
# The decision itself lives in app/ai/mount.py: it reads the flag before it
# touches AI settings, so a flag-off CDN never validates (or logs about) an
# AI-only configuration, and a flag-on refusal is an ERROR that names the
# setting to fix instead of a silent absence of routes.
_ai_mount = decide_ai_mount(settings.app_env)
_ai_enabled = _ai_mount.enabled


#: How long one migration statement may wait for a lock, and how many times the
#: batch is retried when it cannot get one. `ALTER TABLE … SET NOT NULL` and a
#: backfill `UPDATE` take ACCESS EXCLUSIVE on their table; without a timeout a
#: single long-running reader turns a deploy into a boot that never finishes.
MIGRATION_LOCK_TIMEOUT_MS = 5000
MIGRATION_ATTEMPTS = 3


def _migrations_are_fatal() -> bool:
    """May a failed required migration stop the process?

    Production and staging: yes. Serving without a column the code reads turns a
    startup error into a 500 per request, which looks like a code bug and hides
    the deploy that caused it. Development and tests: no — a half-migrated local
    database should still boot so it can be looked at. (Review F-03.)
    """
    return settings.app_env.strip().lower() in {"production", "staging"}


def _is_lock_timeout(exc: BaseException) -> bool:
    """A lock wait that timed out (55P03) or a cancelled statement (57014)."""
    return isinstance(
        exc,
        (
            asyncpg.exceptions.LockNotAvailableError,
            asyncpg.exceptions.QueryCanceledError,
        ),
    )


async def _apply_cdn_migrations(conn) -> None:
    """The required CDN schema, in order. Idempotent and additive only."""
    # Create the users table FIRST (full schema) so a fresh database has
    # all columns before the ALTERs run and so NOTIFICATIONS_TABLE_DDL
    # (which REFERENCES users) can be created. Idempotent on existing DBs.
    await conn.execute(USERS_TABLE_DDL)
    # Core CDN tables must exist before the ALTER batch below touches
    # them; otherwise the batch aborts on a fresh database and takes
    # the AI schema down with it.
    await conn.execute(CORE_TABLES_DDL)
    await conn.execute(NOTIFICATIONS_TABLE_DDL)
    # API keys reference users — create after both (idempotent on existing DBs).
    await conn.execute(API_KEYS_TABLE_DDL)
    # Payout tables reference users — after users (idempotent on existing DBs).
    await conn.execute(PAYOUTS_TABLE_DDL)
    # Live tables reference users — after users (idempotent on existing DBs).
    await conn.execute(LIVE_TABLES_DDL)
    await conn.execute("""
        ALTER TABLE users ADD COLUMN IF NOT EXISTS verified BOOLEAN DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS stripe_customer_id VARCHAR(255);
        ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted BOOLEAN DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMP WITH TIME ZONE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_code VARCHAR(20) UNIQUE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by UUID REFERENCES users(id);
        ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_bonus_gb FLOAT DEFAULT 0;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_secret TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_enabled BOOLEAN DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_backup_codes TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_last_totp_step BIGINT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS security_stamp TIMESTAMP WITH TIME ZONE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS reset_token_used TEXT;
        ALTER TABLE uploads ADD COLUMN IF NOT EXISTS thumbnail_url TEXT;
        ALTER TABLE uploads ADD COLUMN IF NOT EXISTS idempotency_key TEXT;
        ALTER TABLE uploads ADD COLUMN IF NOT EXISTS content_hash TEXT;
        -- DFS M1: logical folders. NULL = root (every existing upload
        -- stays at root — no data migration). Owner-scoped uniqueness
        -- (user_id, folder_path, filename) prevents two files with the
        -- same name in the same folder for the same owner; existing
        -- duplicate rows are a pre-existing-data risk resolved lazily
        -- (rename endpoints return 409 instead of relying on the index
        -- to reject them, so legacy duplicates keep working).
        ALTER TABLE uploads ADD COLUMN IF NOT EXISTS folder_path VARCHAR(512);
        CREATE INDEX IF NOT EXISTS idx_uploads_user_folder ON uploads(user_id, folder_path);
        -- DFS M1 share links: capability URLs with expiry / password /
        -- download cap / revocation. Only the SHA-256 of the random
        -- token is stored (same pattern as api_keys.stream_key); the
        -- plaintext token appears exactly once, in the create response.
        CREATE TABLE IF NOT EXISTS share_links (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            file_id UUID NOT NULL REFERENCES uploads(id) ON DELETE CASCADE,
            owner_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT NOT NULL UNIQUE,
            password_hash TEXT,
            max_downloads INTEGER,
            download_count INTEGER NOT NULL DEFAULT 0,
            expires_at TIMESTAMP WITH TIME ZONE,
            revoked_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_share_links_file ON share_links(file_id);
        CREATE INDEX IF NOT EXISTS idx_share_links_owner ON share_links(owner_id);
        -- Live fix: the initial CREATE TABLE IF NOT EXISTS ran in production
        -- WITHOUT this column (tests mock the DB, so the mismatch slipped
        -- through); every live_channels query selects/inserts it → 500s.
        ALTER TABLE live_channels ADD COLUMN IF NOT EXISTS stream_key_prefix VARCHAR(24);
        -- Live fix: slugs were UNIQUE(tenant_id, slug) but slug-keyed
        -- lookups (public playback, MediaMTX auth hook, viewer sessions)
        -- are global — two tenants could shadow the same slug. Enforce a
        -- global unique slug; conflicting rows on upgrade are a deploy
        -- blocker to resolve manually (they cannot coexist safely).
        CREATE UNIQUE INDEX IF NOT EXISTS idx_live_channels_slug ON live_channels(slug);
        CREATE INDEX IF NOT EXISTS idx_uploads_content_hash ON uploads(content_hash);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_uploads_user_idempotency ON uploads(user_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, created_at DESC);
        -- Viewer hot path: every aggregate query filters analytics by
        -- file_id and SUMs bytes over a recent time window. Without the
        -- file_id index each poll degrades to a full-table scan as the
        -- analytics table grows (200k viewers × events). The created_at
        -- column lets Postgres prune old partitions of the index for
        -- the 7-day bandwidth-history query too.
        CREATE INDEX IF NOT EXISTS idx_analytics_file_created ON analytics(file_id, created_at DESC);
        -- R-10: durable webhook idempotency. Redis held the only copy of
        -- "this event was handled", so a flush or an eviction re-applied any
        -- event Paystack retried afterwards. Additive and ignored by every
        -- other code path: only the webhook's already-processed check reads it.
        CREATE TABLE IF NOT EXISTS webhook_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT,
            received_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        );
    """)


async def run_startup_migrations() -> None:
    """Apply the required schema, before the app accepts requests.

    Three properties (review F-03/F-04):

    * **all or nothing** — the whole batch runs in one transaction, so a failure
      leaves the database exactly as it was rather than half-migrated;
    * **bounded** — `lock_timeout` caps a statement's wait and the batch is
      retried with backoff, so a deploy that races a slow transaction retries
      instead of hanging until the platform kills it;
    * **loud** — in production and staging a required migration that still fails
      is FATAL: log ERROR, re-raise out of the lifespan, process exits, and the
      platform keeps the previous instance serving. The old warning-then-serve
      behaviour turned a migration failure into per-request 500s.
    """
    logger.info(
        "startup migrations: applying (lock_timeout=%sms)", MIGRATION_LOCK_TIMEOUT_MS
    )
    last_error: BaseException | None = None
    for attempt in range(1, MIGRATION_ATTEMPTS + 1):
        try:
            pool = await get_db_pool()
            async with pool.acquire() as conn, conn.transaction():
                # A bound parameter, not an f-string: the static SQL audit (and
                # the habit it enforces) is right that SQL text should never be
                # assembled, and `set_config` takes the value as a parameter and
                # is transaction-scoped (`is_local = true`) exactly like
                # SET LOCAL. The audit cannot see through string formatting, and
                # it should not have to.
                await conn.fetchval(
                    "SELECT set_config('lock_timeout', $1, true)",
                    f"{MIGRATION_LOCK_TIMEOUT_MS}ms",
                )
                await _apply_cdn_migrations(conn)
            logger.info("startup migrations: applied")
            last_error = None  # a previous attempt may have failed
            break
        except Exception as exc:  # classified below; re-raised if fatal
            last_error = exc
            if not _is_lock_timeout(exc) or attempt == MIGRATION_ATTEMPTS:
                break
            delay = 2 ** (attempt - 1)
            logger.warning(
                "startup migrations: could not get a lock (attempt %d/%d), "
                "retrying in %ss: %s",
                attempt,
                MIGRATION_ATTEMPTS,
                delay,
                type(exc).__name__,
            )
            await asyncio.sleep(delay)

    if last_error is not None:
        if _migrations_are_fatal():
            logger.error(
                "startup migrations FAILED (%s: %s) — refusing to start. The "
                "database is unchanged (one transaction) and the previous instance "
                "keeps serving; fix the cause and redeploy.",
                type(last_error).__name__,
                last_error,
            )
            raise RuntimeError(
                "required startup migration failed: "
                f"{type(last_error).__name__}: {last_error}"
            ) from last_error
        logger.warning(
            "startup migrations skipped after %s: %s — serving without the schema "
            "they add (development only)",
            type(last_error).__name__,
            last_error,
        )

    # TCDN-AI: additive, idempotent schema for the coordinator. Kept in its own
    # try block so a failure in the CDN migrations can never leave the AI
    # feature enabled but schema-less — and gated on the flag, because the
    # flag-off promise is that this deployment does not touch the AI schema at
    # all. It used to run unconditionally (and log the failure at DEBUG when the
    # flag was off), which created 17 ai_* tables in a database that was
    # supposedly not running TCDN-AI.
    if _ai_enabled:
        try:
            pool = await get_db_pool()
            async with pool.acquire() as conn:
                await conn.execute(AI_TABLES_DDL)
                logger.info("TCDN-AI startup migrations completed")
        except Exception as e:
            logger.error("TCDN-AI schema migration failed: %s", e)

        # C5/L2: the pull store holds live work, not cache. Refuse to boot when
        # its eviction policy would let Redis discard a park, claim or frame
        # stream — the failure mode is a job that silently disappears, which is
        # worse than a deployment that does not start. This runs at startup, so
        # it is checked once, before the first park, not on a request path.
        from .ai.config import get_ai_settings
        from .ai.pull_redis import PullRedisPolicyError, probe_pull_redis

        ai_settings = get_ai_settings()
        if ai_settings.pull_transport_enabled:
            try:
                await probe_pull_redis(ai_settings)
            except PullRedisPolicyError as exc:
                logger.error("TCDN-AI pull store refused: %s", exc)
                raise RuntimeError(
                    f"TCDN-AI pull store refused to mount: {exc}"
                ) from exc


# Keep shared secrets out of the access log. Installed at import, before the
# first request; the hook paths carry ?secret= for MediaMTX compatibility.
install_access_log_redaction()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Uvicorn configures logging around import order differently under
    # --reload and under gunicorn, so attach again on startup (idempotent).
    install_access_log_redaction()

    # Startup: run migrations before accepting requests
    await run_startup_migrations()

    # Startup: clock-skew guard (production only, non-blocking, fail-open).
    # JWT exp (email verify 24h, password reset 1h) is minted/validated against
    # the local clock; a badly drifted instance silently breaks token lifetimes.
    # Runs in a daemon thread so an unreachable NTP reference can never delay
    # readiness, and so tests (which run in development mode) never hit the network.
    if settings.strict_env:
        threading.Thread(target=check_clock_skew, daemon=True).start()

    # Pre-warm the public-file metadata cache so the first viewers after a
    # deploy don't all miss Redis simultaneously (each miss = 1 DB query;
    # 10K concurrent viewers = 10K DB queries in the cold-cache window).
    # Best-effort, non-blocking — runs in a background task so startup
    # isn't delayed by the DB round-trip.
    async def _warm_cache():
        try:
            from .routes.files import warm_public_file_cache

            await warm_public_file_cache()
        except Exception as e:
            logger.warning("Cache warm failed: %s", e)

    asyncio.create_task(_warm_cache())

    # Startup: end any plan whose paid period expired while we were down.
    # A subscription cancelled during a deploy must not keep its entitlements
    # until the next webhook happens to arrive. Not started in development, so
    # the tests (TestClient lifespan) stay hermetic — same rule as the orphan
    # storage sweep below.
    async def _sweep_expired_plans():
        try:
            from .routes.billing import downgrade_expired_plans

            ended = await downgrade_expired_plans()
            if ended:
                logger.info("Downgraded %s expired plan(s) at startup", ended)
        except Exception as e:
            logger.warning("Plan expiry sweep failed: %s", e)

    if settings.app_env != "development":
        asyncio.create_task(_sweep_expired_plans())

    # Production-only background task: periodically delete storage objects that
    # were PUT but never finalized (presign session expired / DB insert failed).
    # Never started in development so the tests (TestClient lifespan) stay
    # hermetic and never list/delete from storage.
    orphan_sweep_task = None
    if settings.strict_env:
        orphan_sweep_task = asyncio.create_task(upload.run_orphan_sweep_loop())
        logger.info(
            "Orphan storage sweep started (every %ss)",
            upload.ORPHAN_SWEEP_INTERVAL_SECONDS,
        )
    # Analytics ingestion drainer: batch-INSERTs buffered viewer events every
    # ~2s (one INSERT per ~500 events instead of one per request). Keeps the
    # DB write rate flat no matter how many concurrent viewers post events.
    from .routes.analytics import ensure_analytics_flusher

    ensure_analytics_flusher()
    # TCDN-AI: expire jobs whose worker died before reporting, and release the
    # customer's hold. Without this, a crashed worker leaves credits reserved
    # forever. Runs only when the feature flag is on. The host app keeps this
    # off in development and in tests (the database may not be reachable there,
    # and a background task that opens a real pool during a TestClient startup
    # hangs the suite). The receipt path still releases the hold when a late
    # receipt arrives.
    ai_expiry_task = None
    ai_canary_task = None
    if _ai_enabled:
        ai_expiry_task = asyncio.create_task(ai_routes.expire_jobs_loop())
        # C8/V2b: known-answer canaries, dispatched through the same gateway
        # path as customer traffic. Schedules nothing until the operator has
        # registered probe ground truth (scripts/canary_register.py).
        ai_canary_task = asyncio.create_task(ai_routes.canary_loop())

    # Live state monitor: drives OFFLINE→STARTING→LIVE transitions from the
    # actual MediaMTX/stream activity, expires stale peer/segment state, and
    # rolls Redis live counters into durable live_analytics_events rows.
    # Every tick isolates failures per channel — one broken channel must never
    # crash the monitor (and never affect another channel's state).
    from .live_state import start_live_monitor

    start_live_monitor()
    yield
    # Shutdown
    if orphan_sweep_task is not None:
        orphan_sweep_task.cancel()
        try:
            await orphan_sweep_task
        except asyncio.CancelledError:
            pass
    if ai_expiry_task is not None:
        ai_expiry_task.cancel()
        try:
            await ai_expiry_task
        except asyncio.CancelledError:
            pass
    if ai_canary_task is not None:
        ai_canary_task.cancel()
        try:
            await ai_canary_task
        except asyncio.CancelledError:
            pass
    await close_db()
    await close_redis()


# API docs (Swagger UI / ReDoc / OpenAPI schema) are development-only.
# Exposing the full schema in production gives attackers a precise route map
# before their first request (OWASP API3:2019 — Excessive Data Exposure).
# Enabled outside production by default, or explicitly via ENABLE_API_DOCS=true.
docs_enabled = not settings.strict_env or settings.api_docs_enabled

app = FastAPI(
    title="Torrent CDN API",
    description="P2P CDN platform powered by WebTorrent",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if docs_enabled else None,
    redoc_url="/redoc" if docs_enabled else None,
    openapi_url="/openapi.json" if docs_enabled else None,
)

# CORS
# NOTE: torrentcdn.com / api.torrentcdn.com were REMOVED — the domain is no
# longer owned, so a stale allow-list entry would grant credential-bearing
# cross-origin reads to whoever re-registers it (CORS + allow_credentials).
# With allow_credentials=True the allow-list must only ever contain origins we
# control; any env-supplied origins (CORS_ORIGINS) get the same scrutiny.
# The apex (the bare torrentcdn.store host, no www) is intentionally NOT
# allow-listed: it 308-redirects to www, so no page is ever served from the
# apex origin and its Origin header never legitimately occurs
# (backend/scripts/check_domains.sh enforces this).
cors_origins = [
    "http://frontend:3000",
    "https://torrent-cdn.vercel.app",
    "https://www.torrentcdn.store",
]
# Allow localhost only in development — production never serves pages from
# localhost, so an allow-list entry would grant credential-bearing cross-origin
# reads to anyone who discovers the direct backend URL.
if not settings.strict_env:
    cors_origins.append("http://localhost:3000")

extra = os.getenv("CORS_ORIGINS", "")
if extra:
    cors_origins.extend([o.strip() for o in extra.split(",")])

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Range", "Origin", "Accept"],
)

# Trusted host middleware — restrict in production, allow all in development
if settings.strict_env:
    # Build trusted hosts from env var + auto-detect common platforms
    trusted_hosts = [h.strip() for h in settings.trusted_hosts.split(",") if h.strip()]
    # Auto-add the hostname from APP_URL (frontend domain, e.g. torrent-cdn.vercel.app)
    parsed = urlparse(settings.app_url)
    if parsed.hostname:
        trusted_hosts.append(parsed.hostname)
        if not parsed.hostname.startswith("."):
            trusted_hosts.append(f".{parsed.hostname}")
    # Always allow Render's onrender.com domain (where this backend runs)
    trusted_hosts.extend(["onrender.com", "*.onrender.com"])

    # Allow localhost and testserver for health checks and CI/TestClient
    trusted_hosts.extend(["localhost", "127.0.0.1", "testserver"])
else:
    trusted_hosts = ["*"]

app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts)


# Content Security Policy middleware
class CSPMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        self._is_production = settings.strict_env
        self._csp = self._build_csp(self._is_production)
        self._csp_report_only = settings.csp_report_only
        self._report_uri = settings.csp_report_url
        self._reporting_endpoint = f'csp-endpoint="{self._report_uri}"'

    def _build_csp(self, is_production: bool) -> str:
        # Script sources — same-origin only. WebTorrent is self-hosted and pinned
        # at /vendor/webtorrent.min.js (with SRI), so no third-party script CDNs
        # or inline scripts are allowed.
        script_src = "'self'"

        # Brave/Chrome compatible fallback: strict-dynamic disables 'unsafe-inline'
        # when supported, so we keep 'unsafe-inline' for older browsers
        # that don't support strict-dynamic

        # Derive media/connect sources from the configured app_url
        if is_production:
            app_origin = settings.app_url.rstrip("/")
            minio_src = app_origin
        else:
            minio_src = "http://localhost:9000"

        return (
            "default-src 'self'; "
            f"script-src {script_src}; "
            "style-src 'self' 'unsafe-inline' fonts.googleapis.com; "
            "font-src 'self' fonts.gstatic.com; "
            "img-src 'self' data: blob:; "
            f"media-src 'self' blob: {minio_src}; "
            "connect-src 'self' "
            "wss://tracker.webtorrent.dev "
            "wss://tracker.openwebtorrent.com "
            "wss://tracker.files.fm:7073 "
            f"{minio_src}; "
            "frame-src 'self'; "
            "worker-src 'self' blob:; "
            "base-uri 'self'"
        )

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)

        # Skip report endpoint itself to avoid loops (handle trailing slash)
        if request.url.path.rstrip("/") == self._report_uri.rstrip("/"):
            return response

        # Base CSP directives (built once at startup) + reporting directives appended per-request
        csp = self._csp + f"; report-uri {self._report_uri}; report-to csp-endpoint"

        header_name = (
            "Content-Security-Policy-Report-Only"
            if self._csp_report_only
            else "Content-Security-Policy"
        )
        response.headers[header_name] = csp
        response.headers["Reporting-Endpoints"] = self._reporting_endpoint

        # Additional security headers
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        # Every API response is dynamic JSON consumed by the SPA — never let a
        # shared intermediary (Vercel edge, CDN, corporate proxy) cache it.
        # Sensitive payloads (/auth/me, /files, /billing, /admin/*) must never
        # be served stale to a different user from a cache.
        # EXCEPTION: routes that explicitly set a shared-cache policy (the
        # public viewer hot path — /files/public/*, /analytics/public/*) set
        # their own Cache-Control BEFORE this middleware runs; only default
        # responses that didn't opt in get the no-store blanket. Without this
        # guard the blanket clobbered the short-TTL CDN caching that keeps
        # 200k-viewer metadata/stats floods away from the origin.
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        # API responses are JSON consumed via CORS-enabled fetch — CORP is safe
        # here and blocks no-cors cross-origin embedding of API payloads.
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = (
            "accelerometer=(), "
            "ambient-light-sensor=(), "
            "autoplay=(), "
            "camera=(), "
            "display-capture=(), "
            "document-domain=(), "
            "encrypted-media=(), "
            "fullscreen=(), "
            "gamepad=(), "
            "geolocation=(), "
            "gyroscope=(), "
            "interest-cohort=(), "
            "magnetometer=(), "
            "microphone=(), "
            "midi=(), "
            "payment=(), "
            "picture-in-picture=(), "
            "publickey-credentials-get=(), "
            "screen-wake-lock=(), "
            "speaker-selection=(), "
            "usb=(), "
            "web-share=()"
        )

        # HSTS — only in production
        if self._is_production:
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains; preload"
            )

        return response


# Rate limiting middleware (120 requests per 10 seconds per IP)
class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Global rate limiting — 300 requests per 10 seconds per IP (30 req/s
    sustained). Uses Redis when available, falls back to in-memory.
    Excludes /health, /auth/*, and the already-route-limited public
    endpoints from rate limiting (each carries its own dedicated control).
    """

    def __init__(self, app):
        super().__init__(app)
        self._window = settings.rate_limit_window_seconds  # 10s
        self._limit = settings.rate_limit_global  # 300 requests
        # In-memory fallback: {ip: [(timestamp, count), ...]}
        self._memory_store: dict[str, list[float]] = {}
        # Bounded-store hygiene: the client IP feeds this dict (via X-Forwarded-
        # For, which a direct-to-backend attacker can rotate freely), so a key
        # whose whole window has expired must eventually be dropped — otherwise
        # an attacker could grow memory without bound. Pruning is opportunistic
        # (only once the store passes this threshold) so the hot path stays O(1)
        # while a degraded/Redis-down state can't balloon.
        self._prune_threshold = 512

    async def dispatch(self, request: Request, call_next):
        # Skip rate limiting for static/no-state endpoints: health check, CSP
        # report collector, API docs (404 in production), and security.txt.
        # None of them touch the DB or Redis, so there is nothing to protect.
        path = request.url.path.rstrip("/")
        if path in {
            "/health",
            "/csp-report",
            "/docs",
            "/redoc",
            "/openapi.json",
            "/.well-known/security.txt",
        }:
            return await call_next(request)

        # Chunked-upload chunk PUTs are exempt from the GLOBAL per-IP limiter:
        # a real file legitimately ships dozens-to-hundreds of ≤4MB chunks in a
        # burst (a 100MB video = 25+ requests), which would blow the budget and
        # 429 mid-upload. These endpoints carry their own route-layer budget
        # instead (R-11: `_check_chunk_rate_limit`, 1200 chunk PUTs/min per account),
        # plus JWT auth, session-ownership + index-bounds checks, a per-chunk size
        # cap, and the per-IP upload limiter (10/hour) + usage gate at finalize.
        # Session CREATION stays under the global limiter, so an attacker can't
        # mint unbounded sessions either. Before R-11 this exemption was the hole:
        # the path had no rate control of its own at all.
        #
        # The public, already-route-limited endpoints are exempt for the same
        # reason: /analytics/event (600/min route limiter), /analytics/public/*
        # and /files/public/* (120/min route limiters) are legitimately fired
        # at high frequency — the embed player posts chunk_downloaded up to
        # 1/sec per viewer, and the demo page polls stats every 5s — and each
        # already carries its own dedicated per-IP limiter in the route. If
        # they also counted against the global burst budget, a single active
        # viewer (or a handful of NAT'd viewers behind one office/school/mobile
        # IP) would 429 unrelated requests for everyone on that IP.
        #
        # /auth/* is exempt for the same reason — every auth endpoint already
        # carries a DEDICATED, tighter per-IP control than this burst cap:
        # login (5 failed attempts / 15 min per IP+email), register (10/hr per
        # IP), forgot-password (1/60s per IP), MFA confirm (5/15 min per IP),
        # and the rest (me, api-key, referral, reset-password, verify, setup,
        # logout) are gated by a non-brute-forceable token or a session. The
        # global budget was double-counting these and 429'd LEGITIMATE logins
        # on busy shared/NAT IPs with a "Try again in 10s" that never cleared
        # while other traffic on the same key kept the bucket full — a user
        # who cannot log in at all is a worse outcome than any burst these
        # dedicated limiters don't already cover.
        if (
            path == "/auth"
            or path.startswith(
                (
                    "/auth/",
                    "/upload/chunk/",
                    "/analytics/public/",
                    "/files/public/",
                    # Live viewer hot path: the player fires a session join + a
                    # heartbeat + an availability report every ~5s per viewer, all
                    # gated by the route's own short-TTL token limiter. The global
                    # budget would double-count them exactly like /auth/*.
                    "/api/live/session",
                    "/api/live/heartbeat",
                    "/api/live/segment/availability",
                    # Playback-info + public status are the OTHER two calls every
                    # viewer fires (page load + keepalive polls), gated by the same
                    # route-level token limiter. Missing from this list they 429'd
                    # the whole 1,000-viewer load test at the global 120/10s budget
                    # (all viewers behind one IP in the test — but the same shape
                    # as a NAT'd office/school IP in production).
                    "/api/live/play/",
                    "/api/live/segment/availability",
                    # MediaMTX → backend auth hook: publishes from NAT'd or
                    # shared-egress publishers (bore.pub relays, cloud relays) all
                    # arrive at this backend from the relay's IP — the global
                    # per-IP budget would 429 the hook for UNRELATED publishers
                    # (observed live: every OBS retry through bore.pub 429'd for
                    # 10s windows). The route self-gates instead: a valid shared
                    # secret passes; wrong/missing secrets get a tight per-IP
                    # limiter inside the route (see live_internal._check_hook_secret).
                    "/api/internal/mediamtx/",
                )
            )
            or path == "/analytics/event"
        ):
            return await call_next(request)

        import time

        client_ip = get_client_ip(request)
        now = time.time()

        # Try Redis first
        redis = None
        try:
            from .database import get_redis

            redis = await get_redis()
        except Exception:
            pass

        if redis is not None:
            try:
                rate_key = f"ratelimit:{client_ip}:global"
                count = await redis.get(rate_key)
                ttl = await redis.ttl(rate_key)
                # A counter with no expiry is a LATCHED bucket: the window it
                # was opened in can never end, so once it reaches the limit that
                # address is refused for ever ("Try again in 10s" that never
                # clears). It happens when the INCR lands but the EXPIRE does
                # not — a Redis blip, a connection reset between the two, or a
                # restored snapshot. The capacity run found it: the loopback
                # key sat at exactly 300 with TTL -1 and every heartbeat and
                # job from that address was 429'd until the key was deleted by
                # hand. Treat an expiry-less key as expired: drop it and make
                # this request the first of a new window.
                latched = ttl is None or ttl < 0
                if count is not None and int(count) >= self._limit and not latched:
                    retry_after = max(1, ttl)
                    return JSONResponse(
                        status_code=429,
                        content={
                            "detail": f"Rate limit exceeded. Try again in {retry_after}s."
                        },
                        headers={"Retry-After": str(retry_after)},
                    )
                if latched:
                    await redis.delete(rate_key)
                    count = None
                await redis.incr(rate_key)
                # Refresh the expiry on every latched/missing key, not only
                # when GET returned None: the window must always have one.
                if count is None:
                    await redis.expire(rate_key, self._window)
            except Exception:
                # Redis failed mid-request (get_redis()'s liveness ping can't
                # cover the window between the check and these commands). Degrade
                # to the in-memory limiter below — Redis is optional by design,
                # and a dead Redis must throttle, never 500 the request (a 500
                # here previously crashed EVERY non-exempt request — including
                # /auth/login — into a plain-text error the frontend showed as
                # "Login failed. Please try again.").
                logger.warning(
                    "Global rate-limit Redis error — using in-memory fallback for %s",
                    client_ip,
                )
                redis = None
        if redis is None:
            # In-memory fallback — sliding window
            timestamps = self._memory_store.get(client_ip, [])
            cutoff = now - self._window
            # Remove expired timestamps
            timestamps = [t for t in timestamps if t > cutoff]
            if len(timestamps) >= self._limit:
                retry_after = int(timestamps[0] + self._window - now) + 1
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": f"Rate limit exceeded. Try again in {retry_after}s."
                    },
                    headers={"Retry-After": str(retry_after)},
                )
            timestamps.append(now)
            self._memory_store[client_ip] = timestamps

            # Opportunistic prune: once the store outgrows the threshold, drop
            # every key whose newest entry has fully expired (same pattern as
            # the per-route fallback limiters). Keeps memory O(live IPs) even
            # under rotated-XFF abuse while staying off the hot path.
            if len(self._memory_store) > self._prune_threshold:
                expired = [
                    k
                    for k, v in self._memory_store.items()
                    if not v or now - v[-1] > self._window
                ]
                for k in expired:
                    del self._memory_store[k]
                enforce_max_size(self._memory_store)

        return await call_next(request)


# ── Request size limits ─────────────────────────────────────────────────────
#
# The old middleware only looked at Content-Length, with a single 2GB ceiling.
# A chunked request has no Content-Length at all, and any client can declare 5
# then send 5GB — so the limit was advisory in both directions. This counts the
# bytes as they arrive and rejects at the cap, before a route can buffer them.
MB = 1024 * 1024

#: (path pattern, method pattern or None, cap). First match wins; the default
#: applies to everything else. JSON routes get a generous 1 MiB, which is far
#: more than any of them accept; the media paths get their own ceilings.
_BODY_LIMITS = (
    # A direct multipart upload: the product's whole point. Matches the old 2GB
    # ceiling, now actually enforced while streaming.
    (re.compile(r"^/upload/?$"), "POST", 2048 * MB),
    # One chunk of a chunked upload (the route also caps its own chunk size).
    (re.compile(r"^/upload/chunk/"), "POST", 8 * MB),
    # Signed provider webhooks: small JSON, and a large body is an attack.
    (re.compile(r"^/billing/webhook$"), "POST", MB),
    (re.compile(r"^/api/ai/v1/billing/webhook$"), "POST", MB),
)
_DEFAULT_BODY_LIMIT = MB


class _BodyTooLarge(Exception):
    """Raised from the counting receive() to unwind the app cleanly."""


def _is_body_too_large(exc: BaseException) -> bool:
    """True if this exception is (or wraps) our size breach.

    Starlette's BaseHTTPMiddleware runs the inner app in a task group and
    re-raises whatever escapes as an ``ExceptionGroup``, so by the time the
    unwind reaches this (outermost) middleware the original exception is one
    level down.
    """
    if isinstance(exc, _BodyTooLarge):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_is_body_too_large(inner) for inner in exc.exceptions)
    return False


def _body_limit_for(path: str, method: str) -> int:
    for pattern, expected_method, limit in _BODY_LIMITS:
        if pattern.search(path) and expected_method in (None, method):
            return limit
    return _DEFAULT_BODY_LIMIT


class MaxBodySizeMiddleware:
    """Pure-ASGI body cap that counts what actually arrives.

    Deliberately not BaseHTTPMiddleware: that buffers the request to build a
    ``Request``, which is the allocation this middleware exists to prevent.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        limit = _body_limit_for(scope.get("path", ""), scope.get("method", "").upper())
        state = {"received": 0, "started": False, "rejected": False}

        async def send_wrapper(message):
            if state["rejected"]:
                # Our 413 is already on the wire; the app's own error response
                # (FastAPI turns the receive failure into a 400) is discarded.
                return
            if message["type"] == "http.response.start":
                state["started"] = True
            await send(message)

        async def counting_receive():
            message = await receive()
            if message["type"] == "http.request":
                state["received"] += len(message.get("body", b""))
                if state["received"] > limit:
                    # Answer here rather than relying on the exception: several
                    # request-body readers (FastAPI's included) catch anything
                    # raised out of receive and turn it into a generic 400.
                    state["rejected"] = True
                    await self._reject(scope, receive, send)
                    raise _BodyTooLarge
            return message

        try:
            await self.app(scope, counting_receive, send_wrapper)
        except BaseException as exc:
            if not _is_body_too_large(exc):
                raise
            if state["rejected"]:
                return
            if state["started"]:
                # A response was already streaming; the only safe move is to stop.
                return
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope, receive, send) -> None:
        """413 with the static security headers.

        This middleware is outermost (see add_middleware order below), so the
        CSP middleware never sees this response and cannot decorate it. The
        headers below are the subset that does not depend on a per-request
        nonce — a JSON error body has no scripts to whitelist.
        """
        # The TCDN-AI gateway promises OpenAI-shaped errors (SDKs branch on
        # error.code), so its oversized-body response must keep that envelope
        # even though it is produced out here, before any AI route runs.
        if scope.get("path", "").startswith("/api/ai/v1"):
            body = PayloadTooLarge("Request body too large").as_body()
            response = JSONResponse(body, status_code=PayloadTooLarge.status_code)
        else:
            response = JSONResponse({"detail": "Request too large"}, status_code=413)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; frame-ancestors 'none'"
        )
        await response(scope, receive, send)


# CSPMiddleware must be OUTERMOST (added last in Starlette's prepend-order)
# so 429 rate-limit and 413 body-size rejections — which short-circuit BELOW
# it — still carry the full security-header set (CSP, no-store, X-XSS, …).
# Order matters (Starlette prepends, so the last added is outermost):
#   MaxBodySize → RateLimit → CSP → app
# MaxBodySize is outermost because it is the only pure-ASGI middleware here; a
# BaseHTTPMiddleware above it runs the app in a task group, which re-wraps the
# "too large" unwind into an ExceptionGroup and loses the clean 413. CSP used to
# be outermost for the same reason the comment below gives — this middleware
# attaches the static security headers to its own 413 instead.
app.add_middleware(RateLimitMiddleware)
app.add_middleware(CSPMiddleware)
app.add_middleware(MaxBodySizeMiddleware)


# ── Server header ──────────────────────────────────────────────────────────
# ZAP's 10036 ("Server leaks version information") fired on every URL in the
# authenticated pass. The value is not cosmetic: uvicorn advertises `uvicorn` and
# gunicorn appends `gunicorn/<version>`, so the exact runtime is published to
# every client. This replaces the ASGI-side header with a product name and no
# version (backend/gunicorn_conf.py does the same for gunicorn's own header).
SERVER_HEADER = "torrentcdn"


class _NulPathMiddleware:
    """Refuse a NUL byte in the request path before anything routes.

    asyncpg's text codec raises ``ValueError("A string literal cannot contain
    NUL (0x00) characters")`` for a bound value with a NUL. Any route that
    passed a path parameter straight into SQL therefore answered
    ``a%00b`` with a 500: ``POST /api/ai/v1/nodes/a%00b/attestation-nonce`` and
    ``GET /api/live/play/a%00b`` were the two the X5 corpus found. A NUL can
    never be part of a node id, job id or channel slug, so it is rejected at
    the edge with the same stable 400 the surface uses for invalid input.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if "\x00" not in path and b"%00" not in scope.get("raw_path", b""):
            await self.app(scope, receive, send)
            return
        if path.startswith(("/api/ai/", "/v1/")):
            body: dict = {
                "error": {"code": "invalid_request", "message": "Invalid request"}
            }
        else:
            body = {"detail": "Invalid request"}
        payload = json.dumps(body).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 400,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})


class _ServerHeaderMiddleware:
    """Pure ASGI: set the Server header without BaseHTTPMiddleware.

    Every 500 in the 2026-10-30 ZAP run (``/api/live/session``, ``/heartbeat``,
    ``/segment/availability``, one each per pass) stopped at
    ``BaseHTTPMiddleware.coro`` inside an ``ExceptionGroup`` raised by its task
    group, with the application's own frames missing from the log. A plain ASGI
    wrapper rewrites the ``http.response.start`` message instead: no task group,
    no response wrapper, and an inner exception keeps its real traceback.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_server(message):
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"server"
                ]
                headers.append((b"server", SERVER_HEADER.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_server)


class _DbPoolWaitBudgetMiddleware:
    """One bounded DB-pool wait per HTTP request (C10 P0).

    A pure-ASGI middleware on purpose: it must run in the same task as the
    downstream app so the ContextVar it sets is visible to every acquire the
    request makes, including ones made after BaseHTTPMiddleware has spawned its
    child task (contexts are inherited). Before this, a route that acquires
    twice — ``/admin/health/status`` — waited the full
    ``db_pool_acquire_timeout`` per acquire, so an exhausted pool turned one
    request into a 20 s stall with no 5xx to show for it. Background loops and
    the lifespan never pass through here, so they keep the per-acquire bound.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with pool_wait_budget():
            await self.app(scope, receive, send)


# Added after CSPMiddleware, and add_middleware prepends, so this is outermost:
# the short-circuiting 429/413 rejections carry it too.
app.add_middleware(_ServerHeaderMiddleware)
# The pool-wait budget wraps everything above it (added last = outermost), so
# no middleware or route can spend more than one request's pool wait.
app.add_middleware(_DbPoolWaitBudgetMiddleware)
# Outermost of all: a NUL in the path is refused before routing, auth or SQL.
app.add_middleware(_NulPathMiddleware)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """L2 FIX: Return a generic error for JSON parse / validation failures.

    FastAPI's default handler returns the Pydantic schema (field names,
    types, input values), which reveals the framework (FastAPI/Pydantic)
    and the expected request body shape. A generic message prevents this
    reconnaissance while still giving the caller enough to retry correctly.
    """
    # Distinguish JSON decode errors (malformed body) from schema errors
    # (missing/wrong fields) — the caller needs to know which one.
    errors = exc.errors()
    is_json_error = any(e.get("type") == "json_invalid" for e in errors)
    if is_json_error:
        detail = "Invalid JSON in request body"
    else:
        detail = "Invalid request"
    return JSONResponse(
        status_code=422,
        content={"detail": detail},
    )


@app.exception_handler(asyncio.TimeoutError)
async def _timeout_handler(request: Request, exc):
    # Graceful degradation under saturation. The only asyncio.TimeoutError that
    # can reach this handler is the bounded DB-pool acquire wait in
    # database.get_db_pool (every other timeout in the app is an httpx/
    # Paystack/import timeout — separate exception types — or is caught where
    # it is raised). When the pool is exhausted past db_pool_acquire_timeout
    # seconds, return a retryable 503 (the frontend treats 502/503/504 as
    # transient and retries) instead of hanging the request until the client
    # or gunicorn's --timeout 120 gives up.
    return JSONResponse(
        status_code=503,
        # A stable machine code (docs/tcdn-ai/API.md): capacity, not a defect.
        # Without it a saturated pool and a real bug were both "a 5xx".
        content={
            "code": "db_pool_exhausted",
            "detail": "Service is busy — please retry in a moment.",
        },
        headers={"Retry-After": "5"},
    )


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    # Any unhandled exception — route, dependency, OR middleware (FastAPI
    # registers this on the OUTERMOST ServerErrorMiddleware, so it also catches
    # BaseHTTPMiddleware failures) — returns a structured JSON error instead of
    # Starlette's default plain-text "Internal Server Error". The frontend's
    # apiErrorMessage/showError read data.detail, so a bare 500 previously fell
    # through to the generic "Login failed. Please try again." fallback even
    # though the real problem was server-side; a JSON detail surfaces an actual
    # message (and the api layer's retry logic can branch on it).
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal Server Error"},
    )


# Routes
app.include_router(auth.router)
app.include_router(upload.router)
app.include_router(files.router)
app.include_router(analytics.router)
app.include_router(billing.router)
app.include_router(payouts.router)
app.include_router(csp.router)
app.include_router(admin.router)
app.include_router(verification.router)
app.include_router(notifications.router)
app.include_router(live.router)
app.include_router(live_internal.router)
if _ai_enabled:
    # TCDN-AI coordinator API + its separate admin surface. Mounted only when the
    # feature flag is on, so a deployment without AI config can still import and
    # run the CDN backend.
    app.include_router(ai_routes.router)
    app.include_router(ai_routes.admin_router)
    # Pull transport (C3) is a separate router so flag-off means the paths are
    # absent from the route table, not merely refusing requests.
    ai_routes.include_pull_routes(app, ai_routes.get_ai_settings())
    # Account-scoped console API (JWT, not API key) behind the same flag: the
    # dashboard is a browser, and the gateway's routes are key-authenticated on
    # purpose. Flag off ⇒ none of these paths exist.
    from .ai import routes_console as ai_console_routes

    app.include_router(ai_console_routes.router)
    # The simulated-checkout seam is a test seam: it registers credits without a
    # provider. Staging and production do not register the path at all (the AI
    # settings validator also refuses to boot them with the flag on), so the
    # production route table cannot reach it.
    if ai_console_routes.simulation_route_enabled():
        app.include_router(ai_console_routes.simulation_router)
    # OpenAI-compatible surface (gateway mode), mounted at the app root so an
    # unmodified OpenAI client can use base_url=".../v1". Same flag, same auth.
    from .ai import routes_openai as ai_openai_routes

    app.include_router(ai_openai_routes.router)
    app.add_exception_handler(AIError, ai_error_handler)
    # A Redis pool/socket failure is capacity, not a defect: 503 with a stable
    # code and Retry-After, never the generic 500 (C6b/A3).
    from redis.exceptions import RedisError as _RedisError

    app.add_exception_handler(_RedisError, ai_redis_error_handler)


SECURITY_TXT = """Contact: https://www.torrentcdn.store
Contact: https://github.com/yatichbrian99-svg/torrent-cdn/security
Expires: 2027-08-02T00:00:00.000Z
Preferred-Languages: en
Acknowledgments: https://github.com/yatichbrian99-svg/torrent-cdn
"""


@app.get("/health")
async def health_check():
    # No service name here — keep the endpoint free of implementation fingerprinting.
    return {"status": "healthy"}


@app.get("/api/health/live")
async def live_health():
    """Live pipeline health — the coarse status a monitoring probe needs.

    Deliberately UNAUTHENTICATED but detail-free (same posture as /health):
    exposes only the overall state machine booleans, never MediaMTX URLs,
    keys, or internal topology. Component-level diagnostics live on the
    admin health dashboard (which already reports Redis/DB checks).

    Distinguishes APPLICATION health (monitor loop, Redis) from MEDIA-PIPELINE
    health (MediaMTX reachable + segment discovery flowing) — an operator must
    be able to tell "backend broken" from "ingest broken" at a glance.
    """
    from .database import get_redis
    from .live_state import get_live_monitor_health

    h = get_live_monitor_health()
    redis_ok = False
    try:
        redis_ok = (await get_redis()) is not None
    except Exception:
        redis_ok = False
    mediamtx_ok = bool(h.get("mediamtx_reachable"))
    media_pipeline_ok = mediamtx_ok or bool(h.get("active_channels"))
    app_ok = bool(h.get("monitor_running"))
    return {
        "status": "healthy"
        if (app_ok and (media_pipeline_ok or not h.get("mediamtx_configured")))
        else "degraded",
        "application": {
            "monitor_running": app_ok,
            "redis": redis_ok,
        },
        "media_pipeline": {
            "mediamtx_configured": bool(h.get("mediamtx_configured")),
            "mediamtx_reachable": mediamtx_ok,
            "segment_discovery_active": media_pipeline_ok,
        },
        "active_channels": int(h.get("active_channels") or 0),
        # A stable code and a timestamp, never the monitor's raw message: this
        # route is unauthenticated, and that string is whatever the exception
        # carried (has included the MediaMTX URL and driver text). Same posture as
        # the rest of this payload — booleans and codes, no internals. The message
        # itself stays in the server log and behind
        # live_state.get_live_monitor_error_detail() for an authenticated surface.
        "last_error_code": h.get("last_error_code"),
        "last_error_at": h.get("last_error_at"),
    }


@app.get("/.well-known/security.txt", include_in_schema=False)
async def security_txt():
    """RFC 9116 security contact for researchers (also served on the frontend)."""
    return Response(content=SECURITY_TXT, media_type="text/plain; charset=utf-8")
