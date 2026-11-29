# Posta — email infrastructure for TorrentCDN

Status: **integration complete and verified locally, nothing deployed.** The
stack was run at a pinned version and a real SMTP conversation was proven
against a local sink (`smtp.md` §7). **No DNS record was changed, nothing was
deployed, and no email has been delivered to any external mailbox.** Everything
below is either code in this repo or a documented operator step.

Companion documents:

| Document | Contents |
|---|---|
| [`version.md`](./version.md) | Pinned image + digest, upgrade and rollback |
| [`smtp.md`](./smtp.md) | Outbound relay config, providers, security, measured failure modes |
| [`dns-records.md`](./dns-records.md) | Exact MX/SPF/DKIM/DMARC records and what each does |
| [`mailboxes.md`](./mailboxes.md) | The six addresses: what Posta does and does not model |
| [`backups.md`](./backups.md) | Backup, restore, DR and the restore drill |
| [`operations.md`](./operations.md) | Firewall, retention, monitoring, rollback |
| [`license-impact.md`](./license-impact.md) | AGPL/open-core analysis (technical note) |
| [`../../deploy/posta/docker-compose.yml`](../../deploy/posta/docker-compose.yml) | The stack |
| [`../../deploy/posta/.env.example`](../../deploy/posta/.env.example) | Every setting, placeholders only |

---

## 1. What Posta is, and what it is not

Upstream: <https://github.com/goposta/posta> · docs: <https://docs.goposta.dev/>

Posta is a self-hosted email delivery platform (a SendGrid/Mailgun
replacement): HTTP API for sending, SMTP delivery with retries, templates,
inbound mail, attachments in blob storage, webhooks, tracking and a dashboard.

Division of labour in this integration:

```
TorrentCDN = control plane, product, API, CDN          Posta = email infrastructure
──────────────────────────────────────────────         ─────────────────────────────
signup / reset / billing events                        SMTP hand-off + retries
chooses WHICH email to send  ───HTTP API──────────────► queue → delivery
owns the copy (backend/app/mail/templates.py)          DKIM signing, bounce handling
users never log in to Posta                            dashboard for staff, inbound store
```

**Rule enforced by the code:** nothing in `backend/app/` imports Posta except
`backend/app/mail/`. Product code calls `get_email_service()`.

## 2. Actual TorrentCDN architecture (audited 2026-11-14)

Read from the repository, not assumed:

| Concern | Reality |
|---|---|
| Backend | Python 3, **FastAPI**, `asyncpg` pool, gunicorn/uvicorn in `backend/` |
| Database | **PostgreSQL 16** (`torrentcdn`), Supabase in production, docker-compose locally |
| Redis | Optional (`REDIS_URL`); used for rate limits, idempotency, live state. Features degrade fail-open |
| Object storage | **S3-compatible** via `minio_*` settings — MinIO (dev), Supabase S3 / R2 / B2 (prod), bucket `torrent-cdn-files` |
| Frontend | **Next.js** (`frontend/`), Vercel in production |
| Existing email | **Resend only**: SDK in `app/email_service.py` (verify, reset, MFA alert) + raw `httpx` in `app/services/email.py` (welcome). No SMTP, no inbound, no templates table, no ticket tables |
| Notifications | In-app `notifications` table; no email fan-out |
| Monitoring | `/health`, `/api/health/live`, an admin health view. **No Prometheus** |
| Deploy | `docker-compose.yml` (dev, loopback-bound), Render (backend), Vercel (frontend), Caddy as edge |
| Secrets | Environment variables only; `docker-compose` uses `:?` guards for required values |

## 3. What was added

```
backend/app/mail/                 ← the abstraction (no Posta import outside this dir)
├── types.py        EmailMessage, SendResult, HealthReport, typed errors
├── security.py     header-injection guard, HTML allowlist sanitiser, HMAC verify,
│                   replay guard, attachment budget
├── templates.py    9 transactional templates (HTML + text), escaped values
├── client.py       PostaClient — POST /api/v1/emails/send, GET /healthz
├── inbound.py      email.inbound parser → validated InboundMessage
└── service.py      EmailService: send / send_template / send_transactional / health_check
backend/app/routes/mail.py        ← inbound webhook + mail health
deploy/posta/                     ← the isolated Posta stack
docs/posta/                       ← this documentation set
```

Wiring into the existing code (deliberately additive):

| File | Change |
|---|---|
| `app/email_service.py` | Verification/reset/MFA senders now call the abstraction **when Posta is primary**; otherwise the Resend path runs unchanged. `is_email_service_configured()` now counts *any* provider |
| `app/services/email.py` | Same treatment for the welcome mail |
| `app/config.py` | `mail_provider`, `posta_*`, `mail_from`, `mail_reply_to`, `mail_inbound_enabled` + startup validation |
| `app/main.py` | Mounts `routes/mail.py` |

### Behaviour that did not change

With no `POSTA_*` variables set, `MAIL_PROVIDER` auto-resolves to **Resend** and
every existing path behaves exactly as before — same sender, same SDK call, same
dev-mode logging. The 18 pre-existing email tests pass untouched.

## 4. Decisions and why

### Database — dedicated instance (option B)

Posta gets **its own Postgres container and volume** (`posta_db_data`).

- Its migrations are owned by upstream and run at boot; pointing them at
  `torrentcdn` risks touching `users`, `uploads`, `notifications`.
- TorrentCDN's production DB is a pooled Supabase instance; Posta opens its own
  connections and does schema work — exactly the traffic a shared pooler should
  not carry.
- A separate instance also means `pg_dump` for mail is independent, so an email
  restore can never roll back CDN data.

Cost of this choice: one more container and one more backup target (§
`operations.md`). Accepted.

### Redis — dedicated instance

Posta's queue is its reliability story; TorrentCDN's Redis is a cache that is
allowed to disappear. Sharing a logical DB would not isolate them (Posta's
worker `FLUSHDB`/key sweep semantics are upstream's business, not ours), so:
own container, own password, `noeviction`.

### Storage — dedicated bucket, `torrentcdn-mail`

Attachments and raw `.eml` files are user content with a different retention
policy and different access pattern from CDN media. A **separate bucket** (not a
prefix of `torrent-cdn-files`) keeps the CDN bucket's public-read/presigned
policy away from mail. If no S3 credentials are supplied, Posta keeps blobs on
its own volume — acceptable for a small install, worse for backup.

### Provider selection

```
MAIL_PROVIDER=""      → posta if POSTA_BASE_URL+POSTA_API_KEY, else resend, else none
MAIL_PROVIDER=posta   → posta only; missing credentials = startup failure in production
MAIL_PROVIDER=resend  → legacy path
MAIL_PROVIDER=none    → send nothing (explicit off switch)
```

### Inbound: MX at the edge, webhook into the backend

Posta offers two inbound modes: its own SMTP listener on port 2525
(`POSTA_INBOUND_SMTP_*`), or an upstream MX/mailbox provider POSTing normalised
messages to `/api/v1/inbound/webhook`. This integration documents the **SMTP
listener** as the primary path (it is the "Posta receives the mail itself"
shape the product wants) and keeps the webhook path available for an upstream
provider. Both converge on the same place: Posta stores the message and fires
`email.inbound` to TorrentCDN.

## 5. Environment variables

### Backend (TorrentCDN)

| Variable | Required | Meaning |
|---|---|---|
| `MAIL_PROVIDER` | no | `auto` (default), `posta`, `resend`, `none` |
| `POSTA_BASE_URL` | for Posta | e.g. `http://posta:9000` (private) or `https://posta.torrentcdn.store` |
| `POSTA_API_KEY` | for Posta | `posta_…` workspace API key — **secret** |
| `POSTA_WORKSPACE_ID` | no | only for JWT/management calls; sending keys imply it |
| `POSTA_TIMEOUT_SECONDS` | no | default `10` |
| `POSTA_MAX_ATTEMPTS` | no | default `3` (retries on 429/5xx/network) |
| `MAIL_INBOUND_SIGNING_SECRET` | for inbound | HMAC-SHA256 secret **Posta signs its webhooks to us with** (from the webhook you create in Posta). Not Posta's own `POSTA_INBOUND_WEBHOOK_SECRET`, which authenticates mail *into* Posta — two directions, two secrets |
| `MAIL_INBOUND_ENABLED` | no | default `true`; `false` closes the webhook (503) |
| `MAIL_FROM` | no | default `TorrentCDN <notifications@torrentcdn.store>` |
| `MAIL_REPLY_TO` | no | reply-to for transactional mail |

Validation: `MAIL_PROVIDER=posta` with no credentials **raises at startup in
production** and warns in development. Development with no mail config at all
still boots — that is unchanged.

### Posta

See [`deploy/posta/.env.example`](../../deploy/posta/.env.example) — every
setting, with `REQUIRED` marked and generation commands given.

## 6. Local development

```bash
cp deploy/posta/.env.example deploy/posta/.env
# fill in the four REQUIRED secrets:
#   openssl rand -hex 32   (x3)      +  a 12+ char admin password
docker compose -f deploy/posta/docker-compose.yml up -d
docker compose -f deploy/posta/docker-compose.yml ps       # both healthy
```

Then:

1. **Dashboards** — `http://127.0.0.1:9000`, log in with `POSTA_ADMIN_EMAIL` /
   `POSTA_ADMIN_PASSWORD`. This is the operational UI for mail; TorrentCDN does
   not rebuild it.
2. **A development API key** — dashboard → workspace → **API keys** → create.
   The full key is shown **once**; the prefix as observed is `psk_…` (the docs
   say `posta_…`). Write it into your local
   `backend/.env` as `POSTA_API_KEY`, with `POSTA_BASE_URL=http://localhost:9000`.
3. **A test domain** — use a subdomain you own, or `.test` plus
   `POSTA_DEV_MODE=true` (Posta stores without sending). For real sends the
   domain must be ownership-verified in Posta (SPF + DKIM), exactly as in
   `dns-records.md`.
4. **Send a test email** — dashboard → send, or
   ```bash
   curl -s -X POST http://localhost:9000/api/v1/emails/send \
     -H "Authorization: Bearer $POSTA_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"from":"TorrentCDN <notifications@torrentcdn.store>","to":["you@example.com"],
          "subject":"Test","html":"<p>Hello from Posta</p>"}'
   ```
5. **Inspect delivery** — dashboard → Outbound: queued → sent/failed, with
   attempt history. The worker must be running (`posta-worker` healthy).
6. **Test inbound** — point your test domain's MX at the host, then either send
   from another account or POST to Posta's ingestion webhook. **Verified
   2026-11-14 against `jkaninda/posta:0.20.1`:** the ingestion endpoint binds a
   FLAT body, although the published docs show it nested under `body` — the
   nested form returns `400 field Body.From is required`. Use:
   ```bash
   curl -s -X POST http://localhost:9000/api/v1/inbound/webhook \
     -H "X-Posta-Inbound-Secret: $POSTA_INBOUND_WEBHOOK_SECRET" \
     -H "Content-Type: application/json" \
     -d '{"from":"you@example.com","to":["support@torrentcdn.store"],
          "subject":"Test","text":"hello"}'
   ```
   With the domain not yet verified this answers `403 recipient domain is not
   verified` — that is the correct next check, not a malformed request. Once the
   domain is verified in Posta, expect `202 {"accepted":true}` and a row in the
   dashboard's Inbound view.

   This is an upstream-docs discrepancy, not our bug; the backend's own
   `email.inbound` parser follows the *webhook payload* shape (documented and
   covered by tests), which is a separate contract from this ingestion body.
7. **Check the backend sees it** — the `email.inbound` webhook (configure it in
   Posta: URL `http://backend:8000/api/internal/mail/inbound`, event
   `email.inbound`; copy the generated signing secret into
   `MAIL_INBOUND_SIGNING_SECRET`) should return 202, log
   `Inbound mail accepted: …`, and create an in-app notification for admins.
   `GET /api/internal/mail/health` answers `{"status":"healthy"}`.

Never use production credentials locally. The compose stack is a different
database, a different Redis, and a different storage bucket by construction.

## 7. Tests

```bash
cd backend
.venv/bin/python -m pytest tests/test_mail_service.py tests/test_mail_inbound.py \
  tests/test_mail_metrics.py -q
```

87 tests, no network and no real email: `httpx.MockTransport` stands in for
Posta. They cover all fifteen required cases — initialisation, API auth,
transactional send, invalid recipients, timeout, provider-unavailable, retry,
signature verification, inbound handling, unauthorised webhook rejection, rate
limiting, template rendering, sanitisation, attachment limits and config
validation. Existing email tests (18) run unchanged alongside them.

## 8. Known limits (honest list)

- **No ticket system.** Inbound support mail lives in Posta (threads, bodies,
  attachments); TorrentCDN records only an in-app notification and logs. This is
  the contract's "expose the Posta dashboard rather than duplicate it".
- **Retries are per-request.** `POSTA_MAX_ATTEMPTS` retries the HTTP call; a
  message that Posta accepted is Posta's queue's responsibility (its own
  `POSTA_WORKER_MAX_RETRIES`).
- **Metrics are process-local.** The backend has no Prometheus stack, so
  `app/mail/metrics.py` keeps dependency-free counters exposed on the admin-only
  `GET /api/internal/mail/status`. They are per process, not cluster-wide.
  `POSTA_METRICS_ENABLED` stays off until something scrapes `/metrics`.
- **Single API server replica.** Upstream warns the Posta server runs scheduled
  jobs and the retry loop without a lock; scale workers, not servers.
- **Nothing here is deployed.** No DNS change, no production credentials
  touched, and no message has reached an external mailbox. Local containers were
  run only against a throwaway sink.
