# Posta operations: firewall, backups, monitoring, rollback

Everything here is a **runbook**. It was written from the repository's actual
`docker-compose.yml`, Posta's documented env vars, and this stack's compose file
— no step below claims to have been executed.

---

## 1. Firewall checklist

The compose file publishes exactly one port, bound to loopback:
`127.0.0.1:${POSTA_PUBLISH_PORT:-9000}`. Everything else is on the
`posta-internal` bridge with no host port.

| # | Check | Expected |
|---|---|---|
| 1 | `docker compose -f deploy/posta/docker-compose.yml ps` | Only `posta` shows a published port, on `127.0.0.1` |
| 2 | `ss -ltnp \| grep -E ':(9000\|2525\|5432\|6379)'` | `9000`/`2525` loopback only; **no** `5432`, **no** `6379` |
| 3 | Postgres reachable from the host | `docker compose exec posta-db psql -U posta -c 'select 1'` works; a host `psql -h <public-ip>` does **not** |
| 4 | Redis reachable from the host | Same test with `redis-cli -a …`; no public listener |
| 5 | Posta API from the internet | Only through the reverse proxy on 443, never `:9000` directly |
| 6 | SMTP relay exposure | Port 25 (or 2525) is reachable **only** by MX traffic — never an open relay: Posta's relay requires auth and has a per-IP rate limit |
| 7 | Inbound SMTP abuse | `POSTA_INBOUND_SMTP_RATE_LIMIT=60` per 60s per IP is set (default) |
| 8 | Dashboard access | Staff only; 2FA enabled on admin accounts; no default credentials |
| 9 | API keys | IP-allowlisted where the caller has a stable egress IP; expiry ≤ 90 days |
| 10 | Outbound webhooks | `POSTA_WEBHOOK_ALLOW_PRIVATE_NETWORKS=true` **plus** a narrow `POSTA_WEBHOOK_ALLOWED_NETWORKS` (never blanket `0.0.0.0/0`) |
| 11 | Backend webhook | `/api/internal/mail/inbound` is reachable from Posta only; HMAC secret set; 503 when unset (verified by test) |
| 12 | TLS | HTTPS for the API/dashboard; SMTP TLS (`starttls` + mounted certs) if mail is accepted on a public port |

## 2. Backups

> Detailed procedure, retention table, DR scenarios and the restore drill live
> in [`backups.md`](./backups.md). The key point: back up
> `POSTA_ENCRYPTION_KEY` **separately** from the dump — without it the stored
> relay passwords cannot be decrypted.

**Posta data is not covered by TorrentCDN's CDN backups.** Four separate things
to protect:

| What | Where it lives | How to back up | Frequency | Restore |
|---|---|---|---|---|
| Posta database (message metadata, domains, API keys, webhooks, settings) | `posta_db_data` volume | `pg_dump -Fc` off-box | daily + before any upgrade | `pg_restore` into a fresh volume |
| Inbound messages + attachments | S3 bucket `torrentcdn-mail` (or the Posta volume if no S3 configured) | bucket replication / `aws s3 sync` | daily | copy back into the bucket |
| Templates + configuration | Posta DB **and** `deploy/posta/.env` | `.env` in the secrets manager; DB dump covers the rest | on change | re-dump / re-deploy |
| Signing/verification state | DNS, not Posta | zone export | before any DNS edit | re-add records |

Example commands (host with the stack):

```bash
# Database — custom format, compressed, timestamped
docker compose -f deploy/posta/docker-compose.yml exec -T posta-db \
  pg_dump -U posta -Fc posta > posta-$(date +%F).dump

# Verify the dump is readable BEFORE trusting it
pg_restore --list posta-$(date +%F).dump | head

# Object storage (if POSTA_BLOB_PROVIDER=s3)
aws s3 sync s3://torrentcdn-mail /backups/posta-blobs --delete
```

Then, and only then, restore somewhere disposable:

```bash
docker compose exec -T posta-db createdb -U posta posta_restore_test
docker compose exec -T posta-db pg_restore -U posta -d posta_restore_test < posta-2026-11-14.dump
```

A backup nobody has restored is a hope, not a backup. Restore into the test DB
quarterly.

### Retention

| Data | Suggested retention | How |
|---|---|---|
| Outbound message metadata | 90 days | Posta: message cleanup (per-instance setting) |
| Inbound messages | 180 days (then delete bodies, keep metadata) | Posta inbound retention |
| Attachments | 90 days | bucket lifecycle rule on `torrentcdn-mail` |
| Raw `.eml` | 30 days | `POSTA_INBOUND_*` blob policy / bucket lifecycle |
| Database dumps | 30 daily, 12 monthly | backup host rotation |

Support mail is the only category likely to outlive these defaults — if a
support thread must survive 180 days, export it before deletion.

## 3. Monitoring and alerts

The TorrentCDN stack has **no Prometheus**, so this integration does not assume
one. Two probes exist today:

| Probe | Endpoint | Meaning |
|---|---|---|
| Posta liveness | `GET :9000/healthz` (container healthcheck, every 30s) | Process up |
| Posta worker liveness | same path on `posta-worker` | Worker up and consuming |
| Backend view of mail | `GET /api/internal/mail/health` | Provider reachable, no secrets in the body |
| Backend detail | `GET /api/internal/mail/status` (admin JWT) | Provider, inbound config, from-address |

What to alert on, and how, without a metrics platform:

| Signal | Detection | Alert |
|---|---|---|
| Posta down | container `unhealthy` | restart + page |
| Worker down / queue stalled | `healthz` fails, or outbound messages stay `queued` > 15 min | page |
| Database unreachable | `healthz` 5xx / `pg_isready` unhealthy | page |
| Redis unreachable | healthcheck fails; worker restarts | page |
| Outbound delivery failures | dashboard → Outbound, `status=failed`; or Posta webhook `email.failed` | daily digest |
| Inbound processing failures | dashboard → Inbound, `status=failed`; backend logs `Rejected inbound mail payload` | daily digest |
| SMTP relay rejected credentials | `email.failed` burst with auth errors | page |
| Webhook signature failures | backend logs `Rejected inbound mail webhook: bad or missing signature` | investigate (misconfig or probe) |
| Two secrets confused | backend logs the `POSTA_INBOUND_WEBHOOK_SECRET` fallback warning | set `MAIL_INBOUND_SIGNING_SECRET` explicitly |

When a Prometheus scraper is added, set `POSTA_METRICS_ENABLED=true` and scrape
the worker/server `/metrics`; no code change is needed on our side.

## 4. Deployment commands

Not executed by this integration. Run only with explicit approval.

```bash
# 1. Prepare the environment (never commit .env)
cp deploy/posta/.env.example deploy/posta/.env
$EDITOR deploy/posta/.env        # REQUIRED: DB password, Redis password,
                                 # JWT secret, encryption key, admin password,
                                 # inbound webhook secret

# 2. Validate the file before pulling anything
docker compose -f deploy/posta/docker-compose.yml config >/dev/null && echo OK

# 3. Bring it up (datastores first — health gates everything else)
docker compose -f deploy/posta/docker-compose.yml up -d
docker compose -f deploy/posta/docker-compose.yml ps

# 4. First-run admin: log in at the dashboard, immediately change the password
#    set in POSTA_ADMIN_PASSWORD, enable 2FA, create the API key.

# 5. Point the backend at it (Render dashboard, or local .env)
#    MAIL_PROVIDER=posta
#    POSTA_BASE_URL=https://posta.torrentcdn.store
#    POSTA_API_KEY=posta_…
#    MAIL_INBOUND_SIGNING_SECRET=<the signing secret Posta generated for the webhook>

# 6. Register the webhook in Posta:
#    URL   http://<backend-host>:8000/api/internal/mail/inbound
#    Event email.inbound
#    → copy the generated signing secret into MAIL_INBOUND_SIGNING_SECRET

# 7. Verify
curl -s https://localhost:9000/healthz
curl -s https://<backend>/api/internal/mail/health
```

Ordering rules that matter:

- **Backend before DNS.** `MAIL_PROVIDER` change alone is safe and reversible;
  DNS is the irreversible step.
- **Never enable MX before outbound is proven** (see `dns-records.md` §5).
- **One Posta API server replica.** Upstream documents that scheduled jobs and
  the retry loop are unlocked; scale `posta-worker` instead.

## 5. Rollback

| Situation | Action | Blast radius |
|---|---|---|
| Bad Posta release | Pin the previous tag in `POSTA_IMAGE`, then `up -d` | Mail pauses; nothing else |
| Posta down entirely | Set `MAIL_PROVIDER=resend` on the backend and restart | Transactional mail continues via Resend; inbound stops |
| Inbound misconfigured | Restore MX records; inbound works again at the old provider | Inbound only |
| Webhook secret leaked | Rotate in Posta, set the new value on the backend, restart backend | Inbound rejects until both sides match |
| API key leaked | Revoke in Posta (instant), create a new key, update backend env | Outbound stops until the new key is deployed |
| Corrupt DB | `pg_restore` the last dump into a fresh volume | Message history since the dump |
| Mail causing harm (spam loop, runaway sends) | `POSTA_RATE_LIMIT_HOURLY/DAILY` down, or stop `posta-worker` | Outbound pauses |
| Total reversal | `MAIL_PROVIDER=resend`, stop the Posta stack, leave DNS as it is | Posta gone; Resend behaves as before this integration |

The last row is the important one: this integration is additive, so the revert
path never requires reverting TorrentCDN code.

## 6. Secret rotation

| Secret | Rotation | Where it must be updated |
|---|---|---|
| `POSTA_API_KEY` (backend) | every 90 days | Posta dashboard (create → revoke old) + backend env |
| `MAIL_INBOUND_SIGNING_SECRET` (backend) / `POSTA_INBOUND_WEBHOOK_SECRET` (Posta ingestion) | on suspicion / quarterly | Their respective sides — these are two different secrets |
| `POSTA_JWT_SECRET` | on suspicion (invalidates all dashboard sessions) | `deploy/posta/.env` + restart |
| `POSTA_ENCRYPTION_KEY` | **not routine** — it decrypts stored SMTP credentials | re-enter those credentials after rotation |
| `POSTA_ADMIN_PASSWORD` | quarterly / on staff change | dashboard |
| DB + Redis passwords | quarterly | `.env` + `ALTER USER` / `CONFIG SET requirepass`, restart |

## 7. Production-readiness checklist

- [ ] `POSTA_ENV=production`, no placeholder values anywhere in `.env`
- [ ] All four REQUIRED secrets generated (not typed by hand)
- [ ] Dashboard behind HTTPS, admin 2FA on
- [ ] Only loopback ports published (`ss -ltnp` verified)
- [ ] Backend `MAIL_PROVIDER=posta` with `POSTA_BASE_URL` on **https**
- [ ] `MAIL_INBOUND_SIGNING_SECRET` matches the webhook secret in Posta; unsigned requests get 401
- [ ] `MAIL_INBOUND_ENABLED` matches intent
- [ ] Dedicated bucket `torrentcdn-mail` exists; CDN bucket policy unchanged
- [ ] Backups: dump taken **and restored** into a test DB
- [ ] DNS records added and verified in Posta; DMARC `rua=` receiving
- [ ] Outbound test: `SPF/DKIM/DMARC: PASS` at an external receiver
- [ ] Inbound test: real message to `support@` becomes a Posta inbound record
- [ ] Degradation tested: stop Posta → backend logs warn, requests still succeed
- [ ] Rollback rehearsed: `MAIL_PROVIDER=resend` returns mail to Resend
