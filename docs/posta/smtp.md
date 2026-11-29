# Outbound SMTP for Posta

Everything in this file was verified against **Posta 0.20.1**
(`jkaninda/posta:0.20.1@sha256:dad9378…`) on 2026-11-14, either by reading that
release's source or by running it. Where something is unverified it says so.

---

## 1. The variables (exact names, from `internal/config/config.go` @ v0.20.1)

```
POSTA_SYSTEM_SMTP_HOST         relay hostname
POSTA_SYSTEM_SMTP_PORT         default 587
POSTA_SYSTEM_SMTP_USERNAME     empty = no auth (only sane for a trusted local relay)
POSTA_SYSTEM_SMTP_PASSWORD     the SMTP key, not an API key
POSTA_SYSTEM_SMTP_FROM         e.g. "TorrentCDN <no-reply@torrentcdn.store>"
POSTA_SYSTEM_SMTP_ENCRYPTION   none | ssl | starttls   (default starttls)
```

There is no `POSTA_SMTP_*` alias and no `POSTA_MAIL_*` prefix — earlier drafts of
this integration assumed otherwise. The six names above are what the binary
reads.

`IsConfigured()` requires **both** `HOST` and `FROM`; setting only one is the
same as setting neither, and mail will fail with a message about no SMTP server.

## 2. Pick a provider — nothing is hard-coded

Any provider that speaks authenticated SMTP submission works; the application
never names a vendor — there is no provider-specific code path anywhere in
TorrentCDN or Posta.

**Mailflare is not a submission relay.** Mailflare (self-hosted,
`hieunc229/mailflare`) is the *mailbox/webmail* layer: it consumes an
authenticated SMTP relay for outbound via its own `SMTP_URL`, and accepts inbound
on its own listener. It exposes no authenticated submission endpoint to hand to
Posta, so `Posta → Mailflare → internet` does not exist as a path. Posta and
Mailflare are siblings that each need an egress relay:

```
TorrentCDN → Posta → <egress relay> → internet
Mailflare  → <egress relay> → internet
Internet   → MX → publicly reachable Mailflare host   (future, needs a public IP)
```

Mailflare is deployed locally with `SMTP_URL` deliberately unset — see
`deploy/mailflare/`. The egress relay is **ImprovMX SMTP**. It is the only
candidate that can send as `torrentcdn.store` today *without a DNS change*: the
live SPF record is already `v=spf1 include:spf.improvmx.com ~all`, and ImprovMX
is also the domain's inbound provider (`MX 10 mx1.improvmx.com`). Host, ports,
username shape and encryption below are non-secret and come from ImprovMX's own
SMTP guides; the password is operator-supplied and never recorded here:

| | Egress relay — ImprovMX SMTP |
|---|---|
| Host | `smtp.improvmx.com` |
| Port / encryption | `587` + `starttls` → `POSTA_SYSTEM_SMTP_ENCRYPTION=starttls` (ImprovMX also offers `465` + `ssl`; not used here) |
| Username | the sending alias, e.g. `support@torrentcdn.store` — an *SMTP credential* created in the ImprovMX dashboard, **not** the account login |
| Password | the password set on that dashboard credential; lives only in `deploy/posta/.env` / `deploy/mailflare/.env.docker`, never in git |
| `POSTA_SYSTEM_SMTP_FROM` | `TorrentCDN <support@torrentcdn.store>` (already set; must match the credentialed alias) |
| SPF include | **nothing to add as of 2026-11-14** — `include:spf.improvmx.com` is already live |
| DKIM | still absent. ImprovMX DKIM records are a DNS change and are deferred; until they exist mail is SPF-pass but DKIM-unsigned and unaligned for DMARC |
| Prerequisite | ImprovMX SMTP is a **paid-plan** feature, and the credential is created by the operator — both outstanding |

Mailflare reaches the same relay through `SMTP_URL`, in
`smtps://<alias>:<url-encoded-password>@smtp.improvmx.com:465` form (the URL form
is verified from the pinned build's `.env.docker.example`; still unset).

Rejected alternatives and why: Resend, Postmark, SES and Brevo all require a
domain-verification record before they will send *as this domain*, which the
current DNS freeze forbids; a free transactional relay that verifies only a
single sender address is the fallback if the ImprovMX plan is not an option.
Unverified: whether ImprovMX issues or accepts an SMTP credential before DKIM
records exist — if it does not, this path is blocked by the same DNS freeze.

### Status: READY FOR CREDENTIAL ENTRY / BLOCKED BY EGRESS IP REPUTATION

As of 2026-11-14 the local integration is prepared but **not operational**:

- ImprovMX SMTP is selected as the relay and its non-secret settings are staged
  in `deploy/posta/.env` (`HOST`/`PORT`/`USERNAME`/`FROM`/`ENCRYPTION` set,
  `POSTA_SYSTEM_SMTP_PASSWORD` deliberately empty).
- Current local egress cannot reach the SMTP submission stage. `smtp.improvmx.com:587`
  answers `220` on connect and then refuses `EHLO` with
  `551 5.7.1 Your IP is black listed by Spamhaus.org (… /ip/102.204.13.65)` —
  measured 6 of 6 attempts. That address belongs to the ISP's rotating shared
  pool (`102.204.13.0/24`), not to this machine alone.
- Therefore credentials are intentionally **not entered yet** and **no Posta SMTP
  server row is created** (a refused relay would otherwise be stored permanently
  as `status: invalid`).
- Mailflare's `SMTP_URL` stays unset — a placeholder URL would look configured
  while failing every send.

Nothing here is "configured and working": no message has been sent, no relay has
accepted anything, and delivery remains unproven. Activation is one credential
prompt plus `deploy/posta/attach-improvmx-relay.py`, run where the egress IP can
reach the relay (see `--check`).

Requirements that matter regardless of provider: authenticated submission, TLS
(Posta refuses AUTH over cleartext to a non-localhost host), and a domain you can
publish SPF/DKIM for. Port 465 implicit-SSL and port 25 are not acceptable
choices here: 465 is not offered by every relay and 25 is commonly blocked on
cloud hosts.

## 3. Where the relay must be attached — this is the trap

Two different things are configured, and **doing only one of them produces mail
that fails with `no SMTP server configured for this account or domain`**:

1. **`POSTA_SYSTEM_SMTP_*`** — at startup Posta provisions a *system* SMTP server
   row into the **platform `system` workspace** (log line: `system workspace:
   provisioned SMTP server`). That is what delivers Posta's own account
   notifications (sign-in alerts, API-key notices).
2. **A workspace SMTP server** — the relay actually used for API sends from
   *your* workspace. Either add it in the dashboard (Settings → SMTP servers) or
   `POST /api/v1/workspaces/current/smtp-servers`:

```bash
curl -sX POST "$POSTA_BASE_URL/api/v1/workspaces/current/smtp-servers" \
  -H "Authorization: Bearer $JWT" -H "X-Posta-Workspace-Id: <id>" \
  -H 'Content-Type: application/json' \
  -d '{"host":"<relay>","port":587,"username":"<user>","password":"<smtp-key>",
       "encryption":"starttls"}'
```

Observed in testing: Posta **validates the connection when the row is saved**
(`validated_at` is set on success). If validation fails the row is stored with
`status: invalid` and `validation_error`, and the worker then skips it — so a
broken relay fails fast instead of retrying forever.

> Because the system relay is provisioned at boot, **changing
> `POSTA_SYSTEM_SMTP_*` requires restarting the Posta API container**, not just
> the worker.

## 4. Security properties (measured, not assumed)

| Property | Behaviour in v0.20.1 |
|---|---|
| TLS | `starttls` upgrades before AUTH; `ssl` is implicit TLS on 465. `ServerName` is the configured host, so certificates are verified against it. |
| No plaintext credentials | Posta's own auth path refuses `LOGIN` over an unencrypted connection unless the host is `localhost`/`127.0.0.1`/`::1`. `none` + username is therefore not a working bypass. |
| No open relay | Posta is a *client* to your relay; it never accepts unauthenticated mail for arbitrary destinations. Its inbound listener only accepts mail for verified domains and rejects others (`recipient domain is not verified`, measured). |
| Error sanitisation | `DescribeSMTPError` keeps the SMTP reply code but strips addresses/ports. Measured example: `SMTP dial failed: the connection was refused` — no host, port or credential. |
| Credential storage | `POSTA_ENCRYPTION_KEY` encrypts stored SMTP passwords (the config comment notes base64 is used when it is empty — always set it). |
| Credential logging | Grepped all container logs after a successful send, an auth-failure send and a connection-failure send: **no password, key or `psk_` token appeared**. |
| Rate limiting | Posta's own auth endpoint returned `429 TOO_MANY_REQUESTS` under repeated logins during testing. |

Two caveats, stated with what is now bounded and what is not:

- **Connect timeout — bounded on our side, upstream on Posta's.** Posta's sender
  dials with a plain `net.Dialer{}` and no timeout, and the
  `smtp_timeout_seconds` setting is **seeded but never read** in v0.20.1
  (`SMTPTimeoutSeconds()` has no callers). That gap cannot be closed without
  patching the pinned binary, so it is not closed. What *is* now bounded is the
  TorrentCDN↔Posta boundary: `POSTA_CONNECT_TIMEOUT_SECONDS` (default 5),
  `POSTA_TIMEOUT_SECONDS` (read/write, default 10) and a derived
  `POSTA_REQUEST_DEADLINE_SECONDS` (connect+read = 15) wrap every attempt in
  `asyncio.timeout`, and retries stay capped at `POSTA_MAX_ATTEMPTS`. Zero or
  non-numeric values are clamped to the defaults — there is no configuration
  that produces an infinite wait. Residual risk: a stalled SMTP session still
  occupies a *Posta worker* slot, which is why `POSTA_WORKER_CONCURRENCY` stays
  bounded and the queue should be watched.
- **Per-email error text — sanitised where we can reach it.** Posta stores the
  raw dial error against each message (`dial tcp: lookup <host> on <ip>: no such
  host`) and renders it in *its own* dashboard; a pinned, unpatched binary offers
  no hook to rewrite that text, so the Posta dashboard must stay staff-only
  behind the proxy. Everything **our** layer emits is sanitised:
  `SendResult.error`, `GET /api/internal/mail/health` and the admin
  `GET /api/internal/mail/status` run through `sanitize_error_detail()`, which
  strips hostnames, IPs, URLs, addresses and credentials while keeping the
  status code, SMTP reply and failing operation. Logs keep hostnames (they are
  restricted) but always redact credentials via `redact_secrets()`.

Neither caveat is a place where "it is probably fine" is an argument: the first
is bounded by construction, the second is bounded by what we expose.

## 5. Retries and timeouts — measured behaviour

| Setting | Default | Observed |
|---|---|---|
| `POSTA_WORKER_MAX_RETRIES` | 5 | retries increment, then the message is marked `failed` with `permanently failed after retries: …` and stops. No infinite loop. |
| `POSTA_WEBHOOK_MAX_RETRIES` | 3 | webhook fan-out only |
| `POSTA_WEBHOOK_TIMEOUT_SECS` | 10 | per webhook attempt |
| Per-server `max_retries` | 0 | stored on the SMTP server row |
| Recovery | — | after the relay came back, the queued message was delivered and appeared in the sink. `POST /workspaces/current/emails/{id}/retry` also exists for manual recovery. |
| Backend HTTP boundary | `POSTA_CONNECT_TIMEOUT_SECONDS`=5, `POSTA_TIMEOUT_SECONDS`=10, `POSTA_REQUEST_DEADLINE_SECONDS`=15 | every attempt is wrapped in `asyncio.timeout`; a hanging peer is cut off in ~15s and raises a retryable error, proven in `backend/tests/test_mail_timeout.py` |

## 6. Credentials: rotation and environment separation

- One SMTP key **per environment** (dev / staging / production). Never reuse the
  production key locally; a leaked dev key must not be able to send as the
  production domain.
- Rotate by creating the new key at the provider, updating
  `POSTA_SYSTEM_SMTP_PASSWORD` (or the workspace server), restarting the Posta
  API, sending one test message, then revoking the old key.
- The rotation window is a real risk: while both keys exist, either can send.
  Keep it short.
- Secrets live only in `deploy/posta/.env` (git-ignored, verified with
  `git check-ignore`) or the platform's secret store. Nothing is written into
  `docker-compose.yml`.

## 7. Proving delivery (and not fooling yourself)

Posta's status is **not** proof of delivery:

| Signal | What it actually means |
|---|---|
| API returns `status: queued` | the message was accepted and enqueued |
| `POSTA_DEV_MODE=true` returns `status: sent` | **nothing was sent** — the log says `dev mode: email stored but not sent`. This is a trap for test suites. |
| worker marks `sent` + `sent_at` | the relay accepted the SMTP conversation (2xx after DATA) |
| relay-level delivery | still not proven — bounces can arrive later |
| recipient mailbox has the message | the only claim that may be called "delivered" |

Use `deploy/posta/compose.test.yml` for a real SMTP conversation without sending
anything outward:

```bash
cd deploy/posta && openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout test/key.pem -out test/cert.pem -days 2 \
  -subj "/CN=mailpit" -addext "subjectAltName=DNS:mailpit"
docker compose -f docker-compose.yml -f compose.test.yml up -d
# ... send, then read the sink:
docker compose -f docker-compose.yml -f compose.test.yml \
  exec -T mailpit wget -qO- http://localhost:8025/api/v1/messages
docker compose -f docker-compose.yml -f compose.test.yml down -v
```

That harness trusts its own CA inside the containers via `SSL_CERT_FILE`; the
certificate is never installed on the host and the `.pem` files are git-ignored.

## 8. First real send — the one test that counts

Only after real credentials exist (operator action, never automated):

```bash
# 1. send one message with the staging or production relay
#    From: support@torrentcdn.store  To: <a mailbox you control>
#    Subject: TorrentCDN Mail Infrastructure Test
# 2. record: timestamp, Posta message id, Posta status, relay response,
#    whether the mailbox received it, and latency.
# 3. inspect headers at the receiver: SPF, DKIM, DMARC verdicts and d= domain.
```

Until step 2 says the mailbox received it, the correct description of the system
is "Posta accepted the message".

## 9. Current verified state (local stack, 2026-11-14)

Observed against the running pinned stack, not assumed:

| Item | State |
|---|---|
| Containers | `posta`, `posta-worker`, `posta-db`, `posta-redis` — all `Up (healthy)` |
| API | `GET :9000/healthz` → `200 {"status":"ok"}` |
| Postgres / Redis | migrations applied (64 tables); `pg_isready` accepting; `PING` → `PONG` |
| Workspace | `1` = `workspace-1` (API sends target this workspace) |
| API key | created via `POST /api/v1/workspaces/current/api-keys` (scopes `send,read`), stored only in the git-ignored `.env` |
| Domain | `torrentcdn.store` registered (id 1) — `ownership_verified=false`, `spf_verified=true`, `dkim_verified=false` (DNS still frozen) |
| Workspace SMTP servers | **0** — `GET /api/v1/workspaces/current/smtp-servers` with `X-Posta-Workspace-Id: 1` returns `total_elements: 0` (the bare `/api/v1/smtp-servers` path is a 404; the route is mounted under `workspaces/current`) |
| Egress relay | ImprovMX SMTP per §2: `HOST=smtp.improvmx.com`, `PORT=587`, `USERNAME=support@torrentcdn.store`, `FROM=support@torrentcdn.store`, `ENCRYPTION=starttls` staged in `deploy/posta/.env`; `POSTA_SYSTEM_SMTP_PASSWORD` empty and Mailflare `SMTP_URL` unset, so nothing can send yet. Readiness: `python3 deploy/posta/attach-improvmx-relay.py --check` |
| Send result | `queued` from the API, then worker sets `failed` / `no SMTP server configured for this account or domain` |

The domain registration produced this verification TXT (real, generated by the
instance):

```
TXT  torrentcdn.store  posta-verification=0037dc541de6ba271cfac642b1f4b1ec
```

Note what Posta's own flags mean: `spf_verified` is already `true` **without any
new record**, because the verifier only checks that *some* `v=spf1` TXT exists.
Ownership must be verified first — the verifier returns early otherwise, so
`dkim_verified`/`dmarc_verified` stay `false` until the TXT above is published.
None of these flags prove message-level authentication, and 0.20.1 does not sign
DKIM at all (see §5).
