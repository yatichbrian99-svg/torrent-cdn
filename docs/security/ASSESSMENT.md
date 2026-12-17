# TorrentCDN — Adversarial Security Assessment

**Date:** 2026-11-14
**Scope:** whole repository (backend, frontend, mail stack, deploy/CI, TCDN-AI)
**Mode:** read-only assessment. No application code was modified to produce this document.
**Baseline:** HEAD `8aa94ba` + uncommitted working tree (mail/ImprovMX work paused, not committed)

---

## A. Executive assessment

TorrentCDN is **not** an amateur codebase. The security-relevant core — JWT handling,
password storage, MFA, API-key hashing, SSRF defences, webhook signature verification,
container hardening, CI permissions — is better than most production code I review. The
cryptography is real (Ed25519/X25519/AES-GCM/HKDF), the SSRF guard pins DNS, the AI nonce
store pops atomically, and the Posta webhook verifies HMAC in constant time over the raw
body before parsing.

The weakness is not in the primitives. It is in **where the decisions are made**: several
authorization rules are re-expressed per handler instead of being expressed once in the
dependency, and a handful of defaults fail *open* when configuration is absent. The one
high-severity finding (V-01) is exactly this shape — the dependency named `require_admin`
does not actually require an admin *session*, it requires "an admin user", which a
long-lived CDN API key can satisfy.

**Bottom line, stated plainly:**

- I am **not** claiming this system is secure.
- I am **not** claiming it is free of vulnerabilities. It is not; V-01 is exploitable.
- I am **not** claiming it is production ready. There are live deployments, but "it is
  deployed" is not a security argument.
- What I can support with evidence: the crypto and the platform hardening are sound; the
  authorization model has one real hole and a systemic pattern that will produce more; and
  the fail-open defaults are a distinct, reachable class of future incidents.

**Severity distribution** (CVSS v3.1 base, preconditions stated per finding):

| Severity | Count | IDs |
|---|---|---|
| Critical | 0 | — |
| High | 1 | V-01 |
| Medium | 3 | V-02, V-03, V-04 |
| Low | 6 | V-05 … V-10 |
| Informational | 4 | V-11 … V-14 |

**V-15** was added after this table was first written (the session token lives in
`localStorage`, so any XSS reads it — §D.2 residual risk, now its own finding at **Medium**
because the cookie migration needs CSRF protection to go with it). The counts above are the
pre-migration numbers.

V-02 and V-03 are conditional on configuration/runtime behaviour that I could not observe
from inside the repo (see §B.3). V-04 is hygiene with a real but indirect consequence.

**The three things that actually matter, in order:**

1. **V-01 — `require_admin` accepts API keys.** An attacker who holds any CDN API key for a
   user who is *already* an admin is fine; the danger is the reverse direction of the same
   flaw: an admin-scoped token type that never expires and is easy to exfiltrate (SDK in a
   browser, `localStorage`) can perform user deletion, plan changes and admin promotion.
   The mitigation is one dependency change, but the *finding* is that a test explicitly
   documents the wrong policy and passes.
2. **The fail-open configuration class** (V-03, V-06, V-10, V-12). Every one of these is
   "when the env var is missing, do the permissive thing". Production happens to be
   configured correctly. Staging, a new region, a DR restore, or a mis-typed variable name
   is not.
3. **The patch-audit story** (see §G). Several past fixes were applied at the symptom. The
   SARIF suppression filter added in `1d52f5d` is defensible and documented; the
   authorization matrix test is not — it asserts the policy that V-01 violates.

---

## B. Scope, method, and what I could not verify

### B.1 What was audited

| Area | Files / artefacts |
|---|---|
| AuthN / session / MFA | `backend/app/auth.py`, `security.py`, `mfa.py`, `routes/auth.py` |
| AuthZ | `routes/admin.py`, `routes/files.py`, `routes/upload.py`, `routes/billing.py`, dependency graph in `auth.py` |
| Public/unauthenticated surface | `routes/analytics.py`, `routes/live_internal.py`, share links, `public/sdk.js` |
| Webhooks | `routes/billing.py` (Paystack), `routes/mail.py`, `mail/security.py` |
| TCDN-AI | `ai/{nonce_store,ssrf,crypto,routes,service,attestation,redis_cache}.py` |
| Frontend | `lib/auth.ts`, `lib/api.ts`, `middleware.ts`, `proxy.ts`, `next.config.js`, `public/sdk.js` |
| Packaging | `backend/Dockerfile`, `frontend/Dockerfile`, `requirements.txt`, `constraints.txt`, `docker-compose.yml`, `Caddyfile`, `render*.yaml` |
| CI/CD | `.github/workflows/*` (7 workflows) |
| History & secrets | `git grep` across tracked files, `.gitleaks.toml`, `dist/*.zip` |
| Existing reports | `SECURITY.md`, `docs/pentest-report-2026-10-14.md`, `docs/tcdn-ai/audit/AUDIT_REPORT.md` |

### B.2 Method

Discovery → inventory → trust-boundary mapping → per-component source read → dependency
resolution and advisory lookup → patch archaeology (`git log` on the security-relevant
files) → bypass reasoning. Each finding is written as an **invariant → enforcement point →
bypass**, because "the route returns 403 when I test it the intended way" is not evidence.

Findings were only recorded where I could point at the enforcing line and describe a
concrete path around it. Anything I suspected but could not ground in code was dropped
rather than softened.

### B.3 What I could **not** verify (read this before trusting any severity)

- **Dashboard state.** I cannot read the Render, Vercel or Cloudflare dashboards, so
  "the dashboard sets X" remains an operator statement. What *is* observable has been
  observed: the live origin and the headers it returns (see O.1).
- **Residual uncertainty in the hop count.** The two entries in `X-Forwarded-For`
  (`<client>, <cloudflare edge>`) are documented by Render support and reproduced by
  third-party traces, and Cloudflare-fronting is confirmed live — but I cannot log the
  header as the *running process* sees it, because that needs a diagnostic deployed to the
  service (not done: no deploy authority in this pass, and it would have to be removed
  again). The code therefore treats the count as configuration (`TRUSTED_PROXY_HOPS`) that
  **fails closed**: an unexpected count degrades per-IP limiting to a shared bucket and logs
  a warning, and a short header falls back to the socket peer. It never falls back to a
  client-supplied entry. The 5-minute confirmation probe is in O.3.
- **The deployed dependency set.** `pip-audit -r requirements.txt` resolves fresh and is
  clean; the *stale local venv* shows 24 advisories in 5 packages. Neither number is the
  image. The image builds with `-c constraints.txt` and unpinned `>=`, so the truthful
  statement is "no known advisory against the current floors", not "the image is clean".
- **Runtime Redis behaviour.** The in-process fallbacks (V-12) are code-verified, but their
  frequency in production is not observable.
- **WAF/bot rules** in front of the public surface. Several DoS-ish findings (V-09) are
  materially mitigated by an edge WAF if one exists; I cannot see it.

Where a finding depends on any of the above, the precondition is written into the finding.

---

## C. Attack-surface map

### C.1 Trust boundaries

```
Internet
  │
  ├─(1) Cloudflare / Vercel edge  ── x-edge-proxy-auth, XFF
  │        │
  │        ├─(2) Next.js frontend (proxy.ts, middleware.ts)
  │        │        └─ browser: sessionStorage JWT / localStorage 14d token
  │        │
  │        └─(3) FastAPI backend (gunicorn, non-root)
  │                 ├─ Postgres, Redis, MinIO  (loopback only)
  │                 ├─ MediaMTX  (loopback only, hook secret)
  │                 └─ TCDN-AI service (nonce/attestation, Redis-backed)
  │
  ├─(4) Paystack webhooks ── HMAC-SHA512 over raw body
  ├─(5) Posta / mail provider webhooks ── HMAC + replay guard
  └─(6) Mail: MX → ImprovMX → relay (out of scope, frozen)
```

### C.2 Unauthenticated or weakly authenticated entry points

| # | Surface | Auth | Notes |
|---|---|---|---|
| 1 | `POST /api/analytics/event` | none | writes view/P2P-byte counters (V-09) |
| 2 | Share links (`/api/files/share/...`) | bearer token in URL | `max_downloads` not atomic (V-02) |
| 3 | `/api/live/internal/*` hooks | shared secret | query-string accepted, non-constant-time (V-06) |
| 4 | `/auth/setup` | conditional | self-promotion if flag set without token (V-10) |
| 5 | Paystack webhook | HMAC-SHA512 + idempotency | verified sound |
| 6 | Posta webhook | HMAC, constant-time, replay guard | verified sound |
| 7 | `public/sdk.js` | n/a | https + host allowlist, UUID validated |

### C.3 Authenticated, state-changing, highest-value

- `POST/PUT /api/admin/users/{id}/plan` — revenue/entitlement change (V-01)
- `POST /api/admin/users/{id}/toggle-admin` — privilege escalation (V-01)
- `DELETE /api/admin/users/{id}` — destructive (V-01)
- `POST /api/admin/users/{id}/verify` — bypasses the unverified-email gate (V-01)
- `POST /api/billing/*` — money paths, JWT-only (correctly)
- `POST /api/upload/import-from-url` — SSRF sink, guarded by pinned-DNS transport

---

## D. Threat model

Assets, in the order an attacker would rank them:

| Asset | Why | Primary control |
|---|---|---|
| Admin capability | delete users, change plans, promote accomplices | `require_admin_jwt` on money/kill-switch only — **gap V-01** |
| Plan entitlements | direct revenue | billing routes are JWT-only |
| User PII / email | account takeover chain | session + `security_stamp` + Redis revocation |
| API keys | long-lived, SDK-exposed | hashed at rest; **token type confusion V-01** |
| TCDN-AI signing keys | attestation forgery | Ed25519, nonce store atomic pop |
| Share-link quotas | free-tier abuse | **non-atomic counter V-02** |
| Webhook endpoints | forged payments/mail | HMAC over raw body, replay guard |

Adversary classes considered:

1. **Unauthenticated internet** — scanners, webhook forgers, quota farmers.
2. **Authenticated low-privilege user with a CDN API key** — the interesting one, because
   V-01 turns this class into an admin class *if* the key belongs to an admin account.
3. **Compromised browser / XSS** — `localStorage` 14-day token is the prize; CSP is
   nonce-based with `strict-dynamic`, which is the right shape.
4. **Malicious or compromised third party** — Paystack, Posta, ImprovMX, npm/PyPI.
5. **Insider / misconfiguration** — the fail-open class (V-03, V-06, V-10, V-12).

Insider and misconfiguration dominate this codebase's actual risk profile. There is no
path I found from unauthenticated internet to admin without first winning a credential.

---

## E. Vulnerability register

### V-01 — Admin dependency accepts CDN API keys  ·  **High**

**Invariant.** Administrative mutations (plan changes, admin promotion, user deletion,
email verification) require a *human authenticated session* with the admin role, not a
machine credential.

**Enforcement point.** `backend/app/routes/admin.py`

```python
async def require_admin(...) -> CurrentUser:       # line 42
    ...                                            # delegates to get_current_user_id

async def require_admin_jwt(...) -> CurrentUser:   # line 51
    ...                                            # rejects non-JWT credentials
```

`require_admin` resolves identity through `get_current_user_id`
(`backend/app/auth.py:345-370`), which accepts **both** `Authorization: Bearer <jwt>` and
`Authorization: Bearer tcdn_<...>` API keys. Therefore an API key belonging to an admin
authenticates as an admin.

Routes reachable with the API-key form of `require_admin`:

| Route | Line | Effect |
|---|---|---|
| `POST/PUT /api/admin/users/{id}/plan` | 211, 224 | change subscription entitlement |
| `POST /api/admin/users/{id}/toggle-admin` | 237 | **grant admin to any account** |
| `DELETE /api/admin/users/{id}` | 284 | destroy account |
| `POST /api/admin/users/{id}/verify` | 338 | skip email-verification gate |
| admin read endpoints | — | enumerate users |

Only the money and kill-switch routes use `require_admin_jwt` (line 51). The split exists,
which means someone knew the distinction mattered — it was just not applied to the
mutating admin routes.

**Bypass.** No bypass needed: it is the documented happy path. Any `tcdn_` key minted for an
admin account, wherever it leaks (browser devtools, a support screenshot, a CI secret, an
SDK embedded in a third-party page), grants the full admin mutation set for as long as the
key lives. There is no `security_stamp`/`jti` revocation on API keys, so a session logout
does not invalidate it.

**Why this is High and not Critical.** It requires an existing admin's API key. There is no
unauthenticated path, and API keys are stored hashed. It is not a remote pre-auth takeover.

**CVSS v3.1:** `AV:N/AC:L/PR:H/UI:N/S:U/C:H/I:H/A:H` = **7.2**

**CWE:** CWE-863 (Incorrect Authorization), CWE-269 (Improper Privilege Management),
CWE-613 (Insufficient Session Expiration — no revocation path for the key class).
**OWASP:** A01:2021 Broken Access Control; API5:2023 Broken Function Level Authorization.
**ATT&CK:** T1078.004 (Valid Accounts: Cloud Accounts).

**Root cause.** Policy expressed as a *naming convention* on the dependency rather than as
the dependency's own contract. `require_admin` says "admin", not "admin session", so every
future caller re-derives what it means.

**Evidence that this was invisible to testing.** `backend/tests/test_authorization_matrix.py`
`CLASS_RULES` describes `require_admin` as *"admin JWT: require_admin() after
get_current_user_id"*. The matrix classifies routes; it never asserts that a `tcdn_` key is
**refused**. So the suite that exists specifically to prevent authorization drift was
recording the drift as the expectation.

**Recommended fix (not applied).** Make the credential class part of the dependency
signature — e.g. `require_admin_jwt` for all admin mutations, and rename what remains to
`require_admin_or_key` so the permissive variant cannot be mistaken for the strict one. Then
add a negative test per mutating route asserting `403` for a valid admin API key.

---

### V-02 — Share-link download quota is not atomic  ·  **Medium**

**Invariant.** A share link with `max_downloads = N` yields at most `N` successful
downloads.

**Enforcement point.** `backend/app/routes/files.py`

- `722-740`: reads the link, evaluates `download_count < max_downloads`, proceeds.
- `757`: `UPDATE ... SET download_count = download_count + 1` — outside any lock, in a
  best-effort block whose exceptions are swallowed.

**Bypass.** Two concurrent requests both observe `download_count = N-1` and both succeed.
Repeat with high parallelism to multiply the overshoot. The counter increment is not even
load-bearing for the decision.

**Impact.** Paid-tier quota bypass and a free-tier distribution channel for the operator's
bandwidth. No data exposure, no privilege gain.

**CVSS v3.1:** `AV:N/AC:H/PR:N/UI:N/S:U/C:N/I:L/A:N` = **3.7** — Medium only because the
business invariant, not confidentiality, is the casualty; rated Low on pure CVSS. I keep it
Medium in the register because it is the kind of flaw that is invisible to functional tests
and trivial to script.

**CWE:** CWE-362 (Race Condition), CWE-367 (TOCTOU), CWE-799 (Improper Control of
Interaction Frequency). **OWASP:** A04:2021 Insecure Design.

**Recommended fix.** Single conditional statement:
`UPDATE share_links SET download_count = download_count + 1 WHERE id = :id AND (max_downloads IS NULL OR download_count < max_downloads) RETURNING id`
— and treat "no row" as quota exhausted. Do not increment on a path that already failed.

---

### V-03 — Client IP could be a client-supplied `X-Forwarded-For` entry  ·  **Fixed**

**Invariant.** The client IP used for rate limiting and security logging is the IP the
platform actually observed, never a value the client supplied.

**Original defect (three parts).**

1. With `TRUSTED_PROXIES` empty the **first** (left-most) `X-Forwarded-For` entry was trusted
   from any peer — pure client text. Startup only warned.
2. The pass-through path for `TRUSTED_PROXIES` could not match at all on Render: the
   allow-list held Cloudflare and Vercel ranges, but the socket peer at the app is Render's
   **private** load-balancer address (`10.x`), so every request took the "untrusted peer"
   branch and *all users shared one rate-limit bucket*.
3. The `EDGE_PROXY_AUTH` branch returned the **right-most** entry, which on this platform is
   the Cloudflare edge IP — a value shared by many users in the same colo. Rate limiting was
   keyed on the CDN, not the visitor.

**Fix (this branch).** Trust is now a **hop count**, not a CIDR list
(`backend/app/security.py:get_client_ip`):

```python
hops = settings.trusted_proxy_hops          # 0 = trust nothing
if hops < 1:
    return peer                             # peer, XFF never read
if edge_authenticated(request, secret):     # our own frontend's shared secret
    hops += settings.edge_proxy_auth_hops
entries = xff.split(",")
if len(entries) < hops:
    return peer                             # chain is not what we expect — do not guess
return normalize(entries[-hops]) or peer    # Nth from the RIGHT
```

The Nth-from-right rule is structural, not heuristic: each proxy **appends** the address it
saw, so everything a client can influence sits to the left of the entries our own
infrastructure added. `TRUSTED_PROXIES` and its CIDR machinery are deleted (a stale
Cloudflare list would silently stop matching on the next Render/CF change).

**Verified topology (2026-11-15):**

```
client → Cloudflare edge → Render load balancer → app
X-Forwarded-For: <client>, <cloudflare edge>     (2 entries)
socket peer:      10.x private Render address
```

Evidence: live response headers from `https://torrent-cdn.onrender.com/health` carry
`server: cloudflare`, `cf-ray`, `rndr-id`, `x-render-origin-server: uvicorn`; a forged
`CF-Connecting-IP` is rejected at the edge with Cloudflare `error code: 1000` (so the header
is edge-controlled, not client-controlled), while forged `X-Forwarded-For` and
`True-Client-IP` pass through untouched; Render documents/supports the append-only behaviour
(a request that arrives through Cloudflare shows `X-Forwarded-For: <client>, <cf edge>` with
`REMOTE_ADDR` a `10.x` address). `render.yaml` now sets `TRUSTED_PROXY_HOPS: "2"`; the
Vercel-proxied path (`browser → Vercel edge → Cloudflare → Render`) resolves to
`entries[-3]`, and that extra hop is only counted when `EDGE_PROXY_AUTH` matches — a client
cannot claim it.

**Tests.** `backend/tests/test_proxy_hops.py` (forged leading entry, ten different forged
prefixes resolving to one identity, short header → peer, lockout key cannot be rotated by a
forged entry, two clients get independent buckets) and
`backend/tests/test_security.py::{TestGetClientIp,TestEdgeProxyHops}` (hop matrix, IPv4 port
stripping, IPv6, junk at the counted position, edge secret +/-).

**Residual.** The count is configuration; a wrong count is a *limiting* defect, not a
spoofing one (D.3 has the probe). `TRUSTED_PROXY_HOPS=0` is safe but collapses every user
onto Render's proxy address, so production boot warns loudly when it is 0 or not the verified
2.

**CWE:** CWE-290 (Bypass by Spoofing), CWE-348, CWE-1188 (Insecure Default) — all addressed.

**Note (positive).** `x-edge-proxy-auth` is compared with `hmac.compare_digest` against a
configured secret (value-bound, and an unset secret never matches) — see V-08 for the one
place that still treats header *presence* as trust.

---

### V-04 — Runtime dependencies are not pinned or hashed  ·  **Medium (hygiene)**

**Invariant.** The artefact that runs in production is byte-identical to the artefact that
was audited.

**Enforcement point.** `backend/requirements.txt` (27 lines, `>=` lower bounds only),
`backend/constraints.txt` (`urllib3>=2.8.0`, `setuptools>=78.1.1` — security floors only),
`backend/Dockerfile` (`pip install -c constraints.txt`). No lockfile, no `--require-hashes`.

**Consequence.** `pip-audit -r requirements.txt` is a *fresh resolve*: it proves nothing
about the image. The image's actual set is whatever PyPI served at build time. A clean audit
today and a compromised or newly-vulnerable transitive package tomorrow produce the same
green check.

**Measured evidence (and why I am not calling the image vulnerable):**

- fresh resolve of `requirements.txt` → **no known vulnerabilities**;
- installed local venv → 24 advisories across `filelock 4.0.12` (13, dev/tooling only),
  `mcp 1.29.0` and `opentelemetry-api 1.37.0` (dev, pulled by Semgrep), `pip 26.1.2`
  (removed from the runtime image), and `urllib3 2.7.0` (3 advisories) — but the constraint
  floor is `urllib3>=2.8.0`, so the image resolves *above* the affected range;
- OSV check: PYSEC-2026-4175 (urllib3) requires an HTTPS forwarding proxy to be exploitable;
  CVE-2026-112940 (filelock) is a local symlink/journal attack, dev-only.

So: **no reachable advisory demonstrated.** The finding is reproducibility and audit
integrity, not a live CVE.

**CWE:** CWE-1104 (Unmaintained Third-Party Components class), CWE-1357, CWE-494.
**OWASP:** A06:2021 Vulnerable and Outdated Components; SLSA level 0.

**Recommended fix.** Compile a full lock (`pip-compile --generate-hashes`) and install with
`--require-hashes`; run `pip-audit` against the **image**, not a resolve. Keep the Trivy gate
as the deployed-artefact control it already is.

**Status 2026-11-15 — Fixed in `c4a9c66` (`build/lockfile`).** `requirements.lock` and
`requirements-dev.lock` are pip-compile output with `--generate-hashes`, compiled inside
`python:3.11.9-slim` (the lock header records the interpreter). The Dockerfile and every CI
job that installs backend dependencies use `--require-hashes`, and
`scripts/check_lockfile.py` fails `backend-lint` when a requirement is missing from the lock,
when a locked version falls outside its range, when an entry has no hash, or when
`torrentool` leaves `1.2.0`. Covered by `tests/test_lockfile.py` (13 tests, including
drift cases). Verified by building the image locally. **Rollback:** revert that one commit;
the Dockerfile returns to `-r requirements.txt` and the lockfiles are then unused but
harmless.

What the finding asked for and where it landed:
`backend/requirements.lock` (hash-locked, compiled from the resolve the image actually builds
today, with the Dockerfile's Python version), `--require-hashes` in the Dockerfile and in
every CI job that installs backend dependencies, a CI check that fails when
`requirements.txt` and the lock disagree, and `torrentool==1.2.0` kept with its comment
(1.3.0 changes every infohash). It is deliberately **not** bundled here: it changes the
install path of every build, so it needs its own revertable commit and its own image build
in `ci-fullstack`. Until it lands, this row stays Open rather than being called fixed.

---

### V-05 — GitHub Actions pinned to major tags, not commit SHAs  ·  **Low**

Seven workflows, all with global `permissions: contents: read`; `static-audit` adds
`security-events: write` and `pull-requests: write` per-job. No `pull_request_target`.
Only first-party actions (`actions/checkout@v7`, `setup-python@v7`, `setup-node@v7`) — I
verified v7 exists, so this is **not** a phantom-version finding. A mutable tag can be moved
by a compromised upstream account.

**CWE:** CWE-829, CWE-1357. **ATT&CK:** T1195.001. **SLSA:** build platform trust.
**Fix:** pin to full SHAs with a comment naming the version; let Dependabot bump them.

---

### V-06 — Live-internal hook secret: non-constant-time, query string, fail-open on absence  ·  **Low**

`backend/app/routes/live_internal.py:123-140`

- `presented == secret` — plain equality, not `hmac.compare_digest`.
- Accepts `?secret=` as a query parameter: lands in proxy access logs, Referer, traces.
- In non-production with no secret configured, returns **without authenticating at all**.

**Honest bound:** the timing side channel is not remotely practical here; the query-string
disclosure and the non-production open path are the real content.
**CWE:** CWE-208, CWE-598, CWE-1188. **OWASP:** A07:2021, A02:2021.
**Fix:** header-only, `compare_digest`, and require the secret in every environment.

---

### V-07 — MFA backup codes: unkeyed SHA-256, TOTP replay within window  ·  **Low**

Backup codes are `sha256(code)` with no pepper, unlike AI keys which use HMAC with a key.
An exfiltrated `users` table plus a 10-char code space is offline-crackable; the codes are
single-use via an atomic UPDATE (good) but the at-rest form is weaker than the rest of the
system. Separately, a TOTP value is accepted more than once inside the ±1 window.
**CWE:** CWE-916, CWE-294. **Fix:** HMAC with a KMS/app pepper; store the last accepted
TOTP counter per user.

---

### V-08 — `_reject_public` refuses on header presence  ·  **Low (defence-in-depth)**

`live_internal.py:119` rejects when `x-edge-proxy-auth` is merely present, rather than
validating it. Conservative and therefore safe, but it means a legitimate edge request that
carries a stale header fails; and it is the inverse of the value-bound check used elsewhere.
**CWE:** CWE-1287. Harmless today; worth aligning with `security.py:419-421`.

---

### V-09 — Unauthenticated analytics writes  ·  **Low**

`backend/app/routes/analytics.py:377+`. Public callers can inflate view counts and P2P
byte totals. Bounded by per-IP cap, per-file cap, size-relative bound, and sampling under
load (all present — this is a *bounded* abuse, not an unbounded one). Any edge WAF makes it
economically pointless.
**CWE:** CWE-799, CWE-20. **Fix:** none strictly required; if metrics drive money, sign the
event or accept only server-derived counters.

**Status 2026-11-15 — accepted risk, no code change.** The endpoint has to stay
unauthenticated: it is called by players embedded on third-party pages, so a session or an
API key would break the product. And the counters it writes are display-only — credits and
payouts come from separate ledgers (`ai_credits_ledger`, `payouts`), neither of which reads
an analytics row, so inflating a P2P byte total buys nothing but a nicer number on a page.

The bounds this acceptance leans on are enforced, not just described:
`tests/test_analytics.py::TestAnalyticsEventValidation` (negative bytes, per-event size cap,
and a byte total above 10× the file's size rejected as tampering) and
`::test_per_file_limit_holds_when_redis_down` (the 30/min per-IP-per-file cap survives a
Redis outage, which is the case that would otherwise leave the 600/min IP budget as the only
bound on one file). If analytics ever feeds a price, ranking, or payout, this entry has to be
reopened — that is the trigger, written down so it is not a judgement call later.

---

### V-10 — `/auth/setup` self-promotion when the flag is on and the token is absent  ·  **Low (conditional)**

With `ADMIN_SETUP_ENABLED=true` and `ADMIN_SETUP_TOKEN` unset, the endpoint allows
self-promotion; the only signal is a startup ERROR log. Requires an operator to set the flag
without the token.
**CWE:** CWE-1188, CWE-269. **Fix:** refuse to enable setup without a token — validate the
pair in `config.py`, not in a log line.

---

### V-11 — Verification/reset tokens derive from `JWT_SECRET`  ·  **Info**

`sha256(JWT_SECRET + "__verify__")` style derivation is cross-protocol key reuse with weak
domain separation: HMAC output for one purpose is computable from another if the label
scheme ever collides, and rotating the JWT secret silently invalidates live reset links (or
vice versa if the fallback path is used). **CWE:** CWE-323, CWE-1188.
**Fix:** HKDF the secret into per-purpose subkeys — the AI module already does exactly this,
so the pattern exists in-repo.

---

### V-12 — In-process fallbacks for nonce store / replay caches / rate limits  ·  **Info**

`ai/attestation.py:171-199` `configure_redis` silently no-ops on failure, leaving per-process
dicts; `ai/service.py:103-110` passes `await get_redis()`. Consequence is **fail-closed for
replay** (another worker rejects a nonce it does not know) but a silent availability and
quota-accuracy degradation, plus a ticket-claim path that needs review before TCDN-AI is
enabled in production. **CWE:** CWE-1188, CWE-636 (Not Failing Securely).
**Fix:** log at ERROR and expose a readiness flag; make the fallback explicit and opt-in.

**Status 2026-11-26 — Fixed** (all three asks). Construction-time fallbacks now log at
ERROR instead of `pass` (`ai/attestation.py::configure_redis`, `ai/tickets.py::from_redis`),
and the rate limiter’s no-op branch is no longer silent. The readiness flag is the
`ephemeral_state` payload — per store (`nonce_store`, `replay_cache`, `rate_limiter`,
`verification_counter`), a `shared` boolean, `in_process_allowed`, and a `detail` naming
exactly which stores are per process — alongside `redis_failures` counters. The fallback
is opt-in: `config.py::_validate` refuses a production boot with neither `REDIS_URL` nor
`TCDN_AI_ALLOW_IN_PROCESS_STORES=true`, `Coordinator.__init__` refuses the same
combination independently, and the opted-in case logs at ERROR and uses a real
per-process limiter rather than a no-op. Development and test behaviour is unchanged.

**Status 2026-11-27 — hardened, still Fixed.** Four corrections from the architecture
review: (1) the production rule binds only when `ENABLE_TCDN_AI` is on, so a flag-off CDN
is never refused a boot by an AI-only requirement; (2) the mount decision is
extracted (`app/ai/mount.py`) and reads the flag before constructing any AI settings —
flag-off is silent, and a flag-on refusal is an ERROR naming the setting to fix, never its
value; (3) the detailed posture moved off the public `/api/ai/v1/status` to
`GET /api/ai/v1/admin/stores` (`require_admin_jwt`, enumerated by
`tests/test_ai_admin_dependencies.py`), and the public payload is back to its pre-V-12
shape; (4) a Redis failure **after** boot now fails closed on all three paths with stable
codes — `503 ticket_store_unavailable` (previously reported as a replay),
`nonce_store_unavailable`, and `503 rate_limit_unavailable` (previously fail-open, a
deliberate reversal) — with no per-process fallback, and recovery needs no restart.
Covering tests: `tests/test_ai_ephemeral_state.py` (gate and its flag scoping, both opt-in
directions, both construction-failure paths, dev default, public/admin payload split),
`tests/test_ai_mount_decision.py` (the four-row matrix), `tests/test_ai_fail_closed.py`
and the updated assertions in `tests/test_ai_redis.py` (three refusal paths plus recovery), `tests/test_ai_status_surface.py` (HTTP public/admin split).
**Residual:** an opted-in single-instance production deployment still has per-process
replay protection, which the ERROR log and the admin posture route now make visible but
cannot make safe across instances.

---

### V-15 — Session token in `localStorage`; no CSRF model  ·  **Medium** (added 2026-11-15)

`frontend/lib/auth.ts` keeps the 14-day JWT in `localStorage`/`sessionStorage`, so a single
XSS reads a credential that no server-side revocation can invalidate (there is no token
denylist), and the same class of script can exfiltrate it from any tab. This was originally
the residual-risk bullet in §D.2 ("consider moving to httpOnly cookies with CSRF tokens"), promoted to a finding because the migration has a cost the bullet hid: a cookie is sent
by the browser automatically, so every cookie-authenticated mutation needs CSRF protection,
and the `Authorization` header path (API clients, `tcdn_` keys, the Python SDK) must stay
outside that check or API clients break.

**CWE:** CWE-522, CWE-352.
**Fix:** see the `security/session-cookie` PR — httpOnly + `Secure` + `SameSite=Lax` cookie,
Origin/Referer check plus a double-submit token on mutating routes, and a rollout flag that
defaults to today's behaviour. Not a one-commit change.

---

### V-13 — Three committed audit archives in `dist/`  ·  **Info**

`torrentcdn-audit-a7ad768.zip`, `-f119022.zip`, `-d9d76a9.zip` (1.9–7.2 MB). Repo bloat and
source disclosure to anyone with read access; also a permanent historical record.
**Fix:** move to release assets or private storage; add `dist/` to `.gitignore`.

**Status 2026-11-15 — Fixed** by `1d52f5d` (`.gitignore` now excludes `dist/` and the three
archives are no longer tracked; `git ls-files | grep '\.zip$'` is empty). They remain in
history — this finding was about working-tree exposure, not about rewriting the past, and
the archives' contents were already described in this document. Nothing was deleted from
disk: the files still exist locally, untracked.

---

### V-14 — `MINIO_ROOT_USER:-minioadmin` default in compose  ·  **Info**

`docker-compose.yml` defaults the MinIO *user* while still requiring the password via `:?`.
Low impact (loopback-bound, password mandatory) but it advertises a well-known account name.
**CWE:** CWE-1188. **Fix:** require both.

---

## F. Taxonomy mapping

| Framework | Where this codebase sits |
|---|---|
| **OWASP Top 10 2021** | A01 Broken Access Control — **the only populated category** (V-01, V-08). A02 Crypto Failures — clean (HS256 with explicit `algorithms`, Ed25519, AES-GCM, HKDF). A03 Injection — clean (no string-built SQL, no `eval`/`pickle`/`yaml.load`/`shell=True`). A04 Insecure Design — V-02, V-09. A05 Misconfiguration — V-03, V-06, V-10, V-14. A06 Vulnerable Components — V-04. A07 AuthN Failures — V-07. A08 Integrity — V-05. A09 Logging — no gap found. A10 SSRF — mitigated (pinned DNS). |
| **OWASP API Top 10 2023** | API5 Broken Function Level Authorization — **V-01**. API4 Unrestricted Resource Consumption — V-02/V-09 at the edges. API8 Misconfiguration — fail-open class. |
| **OWASP ASVS 5.0** | V2 Authentication: strong. V3 Session: strong (`security_stamp` + Redis revocation + `jti` blocklist). V4 Access Control: **fails V4.1.x at the function level** (V-01). V5 Validation: strong. V6 Crypto: strong. V8 Data Protection: strong. V12 Files: scoped. V14 Config: **fail-open defaults**. |
| **CWE Top 25 (2025)** | CWE-863 (V-01) is the headline. CWE-362 (V-02). CWE-1188 (V-03, V-06, V-10, V-12, V-14). CWE-798 absent (no hardcoded secrets). CWE-89/78/502 absent. |
| **MITRE ATT&CK** | T1078.004 Valid Accounts (V-01), T1195.001 Supply Chain Compromise (V-04/V-05), T1552 Unsecured Credentials (V-06 query-string secret). |
| **CAPEC** | CAPEC-122 Privilege Abuse (V-01), CAPEC-26 Leveraging Race Conditions (V-02), CAPEC-21 Exploitation of Trusted Identifiers (V-03), CAPEC-125 Flooding (V-09). |
| **SLSA** | Level 0–1. Tag-pinned actions, no provenance attestation, no hash-locked deps. |
| **CIS Docker / containers** | Good: pinned base digests by tag, non-root `appuser`/`node`, pip removed from runtime, `npm prune --omit=dev`, all data services loopback-bound. Missing: no read-only rootfs, no `cap_drop: ALL`, no seccomp profile. |

---

## G. Patch-quality assessment

The question I asked of each past fix: *is the root cause gone, or is the symptom suppressed?*

### G.1 Sound fixes

| Fix | Verdict |
|---|---|
| JWT secret validation at startup (raises on default/short secret) | **Root cause fixed.** No default exists to fall back to. |
| AI nonce store: atomic GETDEL/Lua consume (`ai/redis_cache.py:340-400`) | **Root cause fixed.** Check-and-delete is one operation; replay is structurally impossible, not merely detected. |
| Backup-code single use (atomic UPDATE) | **Root cause fixed** for replay; at-rest hashing is weak (V-07), a different issue. |
| SSRF guard with DNS-pinned transport + `_reject_public` | **Root cause fixed** for TOCTOU rebinding — the resolved IP is the one connected to. |
| Paystack HMAC-SHA512 over the raw body + `charge.success` gate + idempotency | **Root cause fixed.** |
| Posta webhook: constant-time HMAC, Redis `SET NX` replay guard, bounded-memory fallback | **Root cause fixed.** |
| `.github` least-privilege permissions | **Root cause fixed**, though tags remain mutable (V-05). |
| Semgrep SARIF suppression filter (commit `1d52f5d`) | **Defensible.** It strips in-source `nosemgrep` before upload so reviewed suppressions do not reappear as findings. Only one `nosemgrep` exists in `backend/app` (`routes/auth.py:562`, a dummy bcrypt hash used in a timing test) — the rest are in `backend/scripts/*`. This is documentation, not suppression of a live issue. |

### G.2 Fixes that addressed the symptom

**F-6 (mediamtx hook secret default).** The prior TCDN-AI audit flagged a default hook
secret. The current state requires `MEDIAMTX_HOOK_SECRET` via `:?` in compose and
`generateValue: true` in `render.yaml` — that part is real. But `live_internal.py:123-140`
still compares with `==`, still accepts `?secret=`, and still returns unauthenticated in
non-production when unset. **The default is gone; the security property is not fully
restored** (V-06). This is the clearest example of patch-based security in the repo.

**H3 (last-admin protection).** Logic exists, but its correctness is entangled with the
`require_admin` credential question (V-01): if an API key can call `toggle-admin`, then
"last admin cannot be demoted" is a weaker invariant than it appears, because the actor's
identity is not a session that can be audited or revoked.

**H4 (password-reset fallback).** The fallback path is reachable and shares the `JWT_SECRET`
derivation (V-11). A fix that adds a fallback without a separate key domain trades
availability for blast radius.

**M1 (analytics caps).** Per-IP, per-file, size-relative caps and load-shedding were added —
real engineering, and it bounds V-09 rather than closing it. Acceptable trade, but it should
be recorded as a *bounded* risk, not a resolved one.

**L1 (`sdk.js` https-only).** Root cause addressed: scheme and host allowlist, UUID format
validation. Good.

### G.3 The test that was supposed to catch V-01

`backend/tests/test_authorization_matrix.py` is the most important test in the repository and
it is **wrong in the one place that matters**. `CLASS_RULES` labels `require_admin` as
"admin JWT", and the matrix asserts *which class each route belongs to* — it never sends a
`tcdn_` API key to a mutating admin route and asserts a 403. So the suite enforces a
taxonomy, not a policy.

This is the general failure mode to watch: **a matrix of route → auth-class labels will always
pass**, because the labels are authored by the same person who wrote the handlers. Negative
credential tests ("this credential type must be refused here") are the only version that can
fail.

### G.4 Pattern

Where the fix was **structural** (one code path, no alternatives), it held. Where the fix was
**a check added alongside existing paths**, the permissive default survived elsewhere. The
repo consistently gets the first kind right and the second kind wrong — which is exactly
what V-01 and the fail-open class are.

---

## H. Architectural assessment

### H.1 What is structurally right

- **Two credential systems with different lifetimes.** A short-lived JWT session plus a
  long-lived hashed API key is the correct model for a CDN SDK. The design is sound; only
  the *authorization* mapping between them is wrong (V-01).
- **Revocation is real.** DB `security_stamp` plus a Redis `jti` blocklist means logout
  actually invalidates. Many systems only pretend to.
- **Dependency-injected policy.** Authorization lives in FastAPI dependencies rather than
  inline `if user.role == "admin"` in 93 handlers. That is the right shape and is why V-01 is
  a one-place fix rather than a search-and-replace.
- **Webhook handling** verifies over the raw body before parsing, gates on event type, and
  is idempotent. This is textbook.
- **Data services are loopback-bound** in compose; only the app is exposed.

### H.2 The structural weaknesses

**(a) Fail-open defaults are the default.** Rate limiting (V-03), hook auth (V-06),
admin setup (V-10), Redis (V-12), MinIO user (V-14): each degrades to *more permissive* when
configuration is missing, and each signals this with a log line. In aggregate this means the
security posture is a function of deployment discipline rather than of the code. A single
control — validate the security-relevant config set at startup and refuse to boot — would
retire most of the Low/Medium register and prevent the class from recurring.

**(b) Policy duplicated per handler.** The admin split shows two dependency names for one
concept. As routes accrete, the permissive variant will be reached for by default because
its name is the more obvious one. Names must encode the *restriction*, not the *audience*.

**(c) Token-type confusion is not modelled.** Nothing in the type system distinguishes "this
identity came from a session" from "this identity came from a key". A single enum (or a
`Principal` object carrying `credential_kind`) threaded through the dependencies would make
V-01 unrepresentable.

**(d) Frontend stores a 14-day credential in `localStorage`.** CSP is nonce-based with
`strict-dynamic`, which is the strongest realistic mitigation, but `localStorage` remains
readable by any successful XSS. `img-src https:` / `media-src https:` are broad; they do not
create XSS, but they widen exfiltration channels.

**(e) `frontend/proxy.ts` forwards all client headers** including `X-Forwarded-For`
(105-113) and sets `x-edge-proxy-auth` only when the env var exists — correct, but it means
the backend's trust decision is entirely dependent on V-03's configuration.

---

## I. Dependency assessment

| Ecosystem | State | Assessment |
|---|---|---|
| Backend runtime | 27 direct deps, `>=` bounds, `constraints.txt` floors only | No lockfile → non-reproducible (V-04). Floors are current (`urllib3>=2.8.0` is above the affected range). |
| Backend advisories | fresh resolve: **0**; installed venv: **24** across `filelock`, `mcp`, `opentelemetry-api`, `pip`, `urllib3` | The venv number is stale dev tooling. `filelock`/`mcp`/`opentelemetry-api` arrive via Semgrep; `pip` is removed from the runtime image; `urllib3 2.7.0` is below the constraint floor. **No reachable advisory demonstrated.** |
| Frontend | 577 packages, `npm audit` prod+dev → **0** | `npm ci` + `npm prune --omit=dev`; lockfile present. Best-controlled ecosystem here. |
| Transitive reachability | `filelock` has no reverse dep in runtime requirements; urllib3 advisories require an HTTPS forwarding proxy | Not exploitable in the documented deployment. |

**Verdict:** no dependency vulnerability I can demonstrate as reachable. The risk is
supply-chain reproducibility and the fact that the CI gate (Trivy) is the only thing standing
between a bad resolve and production — which is a reasonable control, but it is the *only*
one.

---

## J. Secrets assessment

- **Repository tree:** `git grep` for `sk_live_`, `sk_test_`, `ghp_`, `AIza`, `PRIVATE KEY`,
  `xox` across tracked files → **no matches**. `.gitleaks.toml` present and wired into CI.
- **Working tree:** `deploy/posta/.env` holds 5 non-secret values and an empty password; mode
  `600`; git-ignored. `frontend/torrentcdn-integration.html` is **untracked and ignored**
  (`.gitignore:62`) and contains no credential — only the public SDK URL and a public file
  UUID. Verified: `git ls-files` does not know it.
- **History:** no secret found in reachable history by grep; `dist/*.zip` (V-13) are the main
  unknown — they are audit bundles and may contain source, not credentials.
- **Logs:** Posta webhook redaction rules exist; the `?secret=` query parameter (V-06) is the
  one path where a credential can reach access logs.
- **Images:** no `ENV` secrets in either Dockerfile; no build args carrying secrets; non-root
  users.

**Verdict:** secrets hygiene is genuinely good. The weakness is not storage but *transit into
logs* (V-06) and token lifetime (V-01).

---

## K. Authentication / authorization assessment

**Authentication — strong.** bcrypt with correct cost, `nosemgrep`-annotated dummy hash for
timing equalization (`routes/auth.py:562`), HS256 with explicit `algorithms` list, required
claims, lifetime cap, `mfa_pending` tokens rejected by the normal dependency, unverified-email
gate, CORS allowlist, TrustedHost. MFA: TOTP + backup codes, both required to be present for
MFA-enabled accounts. No auth bypass found.

**Authorization — one real hole and a systemic pattern.**

| Credential class | Can read admin data | Can mutate plans | Can promote admin | Can delete users |
|---|---|---|---|---|
| Anonymous | no | no | no | no |
| User JWT | no | no | no | no |
| User API key | no | no | no | no |
| **Admin JWT** | yes | yes | yes | yes |
| **Admin API key** | **yes** | **yes (V-01)** | **yes (V-01)** | **yes (V-01)** |
| Money/kill-switch | JWT only (correct) | — | — | — |

The last row exists because someone applied the stricter dependency *there*. That is
evidence the distinction was understood; the fix is to finish applying it.

**Tenancy:** there is no multi-tenancy model to break. **Object-level authorization** (can
user A read file B) is enforced per handler in `files.py`; I found no IDOR in the paths I
read, but this is the area where the per-handler pattern is most likely to hide a future bug,
because there is no central ownership check to audit.

---

## L. Data-flow assessment

**Upload → storage.** `upload.py`: `safe_filename` → ffmpeg via argv list (no `shell=True`)
→ MinIO. **Clean.** `import_from_url` → `_download_import_url` → `pinned_http` transport with
DNS pinning and `_reject_public` → `_import_filename` sanitised. **Clean**, and this is the
highest-risk sink in the product.

**Payment.** Paystack → raw body → HMAC-SHA512 verify → `charge.success` gate → idempotency
check → entitlement write. **Clean.**

**Mail.** Posta → HMAC (constant-time, optional 300s skew) → Redis `SET NX` replay guard →
redaction → store. **Clean.**

**AI.** Client → attestation (Ed25519) → nonce pop (atomic) → SSRF-guarded fetch →
AES-GCM/HKDF at rest. **Clean**, with V-12 as the degradation caveat.

**Frontend → backend.** `proxy.ts` forwards client headers including XFF; authority over IP
therefore rests entirely with V-03's configuration. Session JWT in `sessionStorage`,
14-day token in `localStorage`.

**Analytics.** Public write path, bounded and sampled, feeds dashboards. **Integrity only**
(V-09).

No flow carries a credential into a URL, a log, or a third-party origin — except V-06's
query-string secret.

---

## M. Security regression suite (recommended, not written)

Tests that can actually fail — the criterion being *negative credential and negative
configuration*, not route classification:

1. **Every mutating admin route rejects a valid admin API key** (closes V-01's test gap).
2. **`require_admin` vs `require_admin_jwt` contract test** — a generic invariant over the
   route table: no route may accept an API key whose handler is in the administrative set.
3. **Share-link concurrency test** — N parallel downloads against `max_downloads=1`;
   assert exactly one success (V-02).
4. **Startup refusal tests** — boot with `TRUSTED_PROXIES` empty, `ADMIN_SETUP_ENABLED`
   without token, hook secret absent (prod). Assert process exits (V-03/V-06/V-10).
5. **XFF poisoning test** — send a forged first entry; assert the limiter keys on the entry
   `TRUSTED_PROXY_HOPS` from the right. Written: `tests/test_proxy_hops.py`.
6. **Webhook replay** — same signed body twice; assert second is refused (already correct;
   pin it).
7. **Nonce reuse** — same attestation nonce twice; assert second is refused
   (already correct; pin it).
8. **Image-level dependency audit** — `pip-audit` inside the built image, not a resolve (V-04).

Items 6–7 already pass; they are listed because they are the two controls most likely to be
regressed by a refactor.

---

## N. Prioritised remediation plan

**Status as of 2026-11-26.** Per-finding state with commits and covering tests is in
`docs/SECURITY_AUDIT_2026-11.md` §"Status after the 2026-11-15 pass"; V-12 was closed
separately on 2026-11-26 (see its status block). In short: P0 and the fail-closed validator
(P1.2), V-02 (P1.3), V-05 (P2.6) and V-12 (P2.9) are done; V-04 (P2.5), V-07,
V-08, V-09, V-11, V-13 and V-14 remain open; V-06 is partial (see A-06). The plan below is
kept as written so the *reasoning* is not lost; read it against that status table rather
than as a to-do list.

**P0 — before any further production change**

1. **V-01.** Route all admin mutations through `require_admin_jwt`; rename the permissive
   dependency so its permissiveness is in the name. Add test M.1/M.2. Small, contained,
   high value.

**P1 — next maintenance window**

2. **Fail-closed startup validation** covering `APP_ENV`, `TRUSTED_PROXY_HOPS`, hook secret
   and preview instances, `TRUSTED_HOSTS`, `ADMIN_SETUP_ENABLED`/`ADMIN_SETUP_TOKEN` pairing,
   `MINIO_ROOT_USER`. One config validator, refuse to boot. Done in this branch for
   `APP_ENV`, the hop count, the hook secret, `TRUSTED_HOSTS` and previews; retires V-03,
   V-06's open path and V-10, and prevents their recurrence.
3. **V-02.** Single conditional `UPDATE ... RETURNING`.
4. **V-06 hardening.** Header-only secret, `hmac.compare_digest`.

**P2 — engineering hygiene**

5. **V-04.** Hash-locked requirements; audit the image.
6. **V-05.** SHA-pin actions; enable Dependabot.
7. **V-07.** HMAC-pepper backup codes; TOTP last-counter storage.
8. **V-11.** HKDF per-purpose subkeys (reuse the AI module's pattern).
9. **V-12.** Explicit, logged, readiness-visible fallbacks.

**P3 — housekeeping**

10. **V-13** (`dist/` out of git), **V-08** (align header check), **V-09** (accept as bounded,
    or sign events if metrics ever drive money).

### Residual risk after the plan

Even with P0–P3 complete, the following remain true and are **not** fixed by it:

- A compromised admin **session** still has full admin power for its lifetime. There is no
  step-up re-authentication on destructive admin actions; adding it is a product decision.
- Any successful XSS can read the 14-day `localStorage` token. CSP is the only real defence;
  consider moving to httpOnly cookies with CSRF tokens if the SDK flow allows it.
- Object-level authorization remains per-handler with no central ownership chokepoint. The
  current code is correct as far as I read it, but the structure cannot prove absence of IDOR.
- Supply chain is pinned-and-audited, not attested. No SLSA provenance.
- Platform hop counts are configuration, not a contract. If Cloudflare or Render changes how
  many proxies front the service, per-IP limiting degrades until `TRUSTED_PROXY_HOPS` is
  re-probed (O.3); it does not become spoofable again, because the resolver never reads a
  client-influenced entry.
- `dist/*.zip` history is permanent; if those archives ever contained a credential, only
  rotation helps.

### What this assessment does not support

It does not support any statement that TorrentCDN is secure, vulnerability-free, or
production ready. It supports: the cryptographic and platform layers are sound; the access
control layer has one exploitable hole and a fail-open configuration class; and the fix for
the hole is small.

---

## O. Deployment review — Render (verified live where possible)

Scope: what the deployment platform does to a request before the app sees it, what the app
now assumes about that, and which parts are only observable in a dashboard. Verified on
2026-11-15 against `https://torrent-cdn.onrender.com`.

### O.1 What the platform does (observed, not assumed)

| Observation | How it was established | Consequence for the app |
|---|---|---|
| Cloudflare sits in front of Render | `/health` returns `server: cloudflare`, `cf-ray: …-NBO`, `cf-cache-status: DYNAMIC`, plus `rndr-id` / `x-render-origin-server: uvicorn` | every request has ≥1 edge hop before Render's own |
| Render's own proxy adds a second hop | documented append-only behaviour; the app's socket peer is a private `10.x` address, never the client | `X-Forwarded-For` is `<client>, <cloudflare edge>` — 2 hops |
| The client can still write into `XFF` | forged `X-Forwarded-For: 203.0.113.77` reaches the app unchanged (HTTP 200) | the left of the chain is untrusted; only the Nth-from-right entry counts |
| `CF-Connecting-IP` / `True-Client-IP` are NOT client-controlled | forged `CF-Connecting-IP: 203.0.113.88` → **403**, Cloudflare `error code: 1000`; forged `True-Client-IP` → 200 but unused by the app | no need to read them, and nothing may read them directly (V-03's constraint) |
| HTTPS is terminated at the edge (Cloudflare → Render TLS → app over the private network) | the app is never addressed over plain HTTP from the internet; no `http://` origin is allow-listed anywhere | the app adds no redirect of its own; HSTS is emitted by the app, TLS redirect is the platform's |

`gunicorn` is started with `--forwarded-allow-ips 127.0.0.1` pinned in `backend/Dockerfile`.
That is deliberate: with `*`, uvicorn's worker would rewrite `request.client.host` from a
header any client can send, which would defeat the hop-count resolver entirely. Pinned to
loopback the rewrite never happens and the resolver sees the true peer plus the untouched
chain.

### O.2 Configuration the app now refuses to start without

`get_settings()` gates strictness on an explicit `APP_ENV` — **never** on "does this look like
Render". Unset, empty, misspelled or unknown values resolve to **production** (fail closed);
`prod`/`dev`/`stage` are accepted aliases; `staging` is a first-class strict environment.

Production/staging boot now refuses when:

- the JWT secret is missing, `changeme`, or shorter than 32 characters (pre-existing);
- `MEDIAMTX_HOOK_SECRET` is empty or still the development default — the
  `/api/internal/mediamtx/*` hooks are internet-reachable on `onrender.com`, and the
  "did this come from Vercel" marker is absent from a direct request;
- `TRUSTED_HOSTS` is empty — otherwise `TrustedHostMiddleware` accepts any `Host` header and
  the shipped default `*.vercel.app` wildcard would let any Vercel deployment through;
- `ADMIN_SETUP_ENABLED=true` without a token (pre-existing);
- `APP_URL` is localhost / scheme-less / the dead `torrentcdn.com`;
- `STAGING_DEPLOYMENT=true` (or a pull-request preview, `IS_PULL_REQUEST=true`) and a Paystack
  `sk_live_` key is present;
- `IS_PULL_REQUEST=true` and `ADMIN_SETUP_ENABLED=true` — `/auth/setup` must never be open on
  an instance any pull request can reach (a preview does **not** inherit `sync: false`
  dashboard values, so it cannot inherit the production token either).

It warns (does not refuse) when `TRUSTED_PROXY_HOPS` is 0 or differs from the verified 2, and
when `EDGE_PROXY_AUTH` is unset — both are limiting-correctness problems, not spoofing holes.

`render.yaml` / `render.staging.yaml` set `APP_ENV`, `TRUSTED_PROXY_HOPS`, JWT secret
(`generateValue`) and `MEDIAMTX_HOOK_SECRET` (`generateValue`) explicitly; neither relies on a
code default. `EDGE_PROXY_AUTH` is `sync: false` and must be set to the **same** value on the
Vercel project — without it, browser traffic through the Vercel rewrite resolves to the Vercel
egress hop (one shared bucket), which is why it is called out in the checklist below.

Previews: `render.yaml` omits `previews.generation`, and Render's default when the field is
absent is that **preview environments are disabled** for the Blueprint. No preview
environment exists to inherit production secrets. If previews are ever enabled, `sync: false`
values are not copied into them by design, and the two `IS_PULL_REQUEST` guards above remain
in force.

### O.3 Operational checklist (dashboard-only — I cannot see these)

Run these in the Render / Vercel / Cloudflare dashboards. Nothing below was verified from the
repository.

1. **Confirm the hop count (5 minutes).** On a temporary branch add a route that returns
   `{len(xff.split(",")): …, last_two: xff.split(",")[-2:], peer: request.client.host}` (no
   client IPs beyond what the caller sent, no secrets), deploy it to **staging**, and request
   it through both paths: direct `curl https://<staging>.onrender.com/<route>` and through the
   frontend rewrite. Expect **2** entries direct (and `peer` starting `10.`), **3** through the
   frontend. Remove the route before merging. If the direct count is 1, set
   `TRUSTED_PROXY_HOPS=1` on that service and re-probe; if it is 3, investigate what else is
   in front before changing anything.
2. **`EDGE_PROXY_AUTH`.** Same long random value on the Render service and the Vercel project,
   and no third copy. If it is unset, browser traffic shares one rate-limit bucket.
3. **`TRUSTED_PROXY_HOPS=2`** on the production service and **`=2`** on staging (both
   `onrender.com` origins are behind Cloudflare; staging has no Vercel rewrite in front).
4. **`TRUSTED_HOSTS`** — the shipped value is `.onrender.com,.vercel.app,.torrentcdn.store,localhost`.
   The `localhost` entry and the `*.vercel.app` wildcard are broader than this deployment
   needs; narrowing them requires confirming what `Host` the Vercel rewrite sends.
5. **`APP_ENV`** set explicitly on every service (value `production`; staging may keep
   `production` for code-path parity or use `staging`, which is now equally strict).
6. **`ADMIN_SETUP_ENABLED` / `ADMIN_SETUP_TOKEN`** removed from every service now that the
   first admin exists.
7. **Environment groups / preview overrides.** If any env group is shared between the
   production service and anything else, split it: a shared group is the one way production
   secrets reach a non-production service, and no code guard can see that.
8. **`onrender.com` exposure.** `renderSubdomainPolicy: disabled` (needs a custom domain) would
   remove the public bypass path around the frontend for everything, not just the hooks. Not
   changed in this pass: it is a routing decision, and the Vercel rewrite targets the
   `onrender.com` host.
9. **Redis / Postgres.** The production Redis is Render Key Value with `ipAllowList: []`
   (external connections blocked; private network only) — keep it that way. **Postgres is
   Supabase, i.e. not on Render's private network**: it is reached over the public internet
   with TLS and credentials. Restrict it at Supabase (network restrictions / pooler) rather
   than assuming isolation.
10. **Health endpoints.** `/health` returns `{"status":"healthy"}` and nothing else;
    `/api/health/live` is unauthenticated but detail-free; the verbose dependency view is
    behind admin auth. Confirm no dashboard/uplink adds version or build metadata.
11. **Secrets in history.** `git log --all -p` scanned for high-signal token shapes
    (`sk_live_`, `whsec_`, `AKIA`, `ghp_`, `re_`, `AIza`, `xox[baprs]-`, private-key headers,
    `rnd_`, JWT-shaped blobs) returns **no hits**; the only `.env*` files ever committed are
    `.env.example` files containing placeholders (`minioadmin`, `changeme`, `sk_test_…`), and
    no `.pem`/`.key`/`.p12` was ever tracked. Nothing to rotate from history. The
    `docs/tcdn-ai/evidence/11-secret-scan/history-scan.txt` false positives are test
    fixtures, not credentials.

### O.4 Not claimed

This review does not claim the deployment is secure or production ready. It claims: the
request path is understood, the app's assumptions about it are now explicit and fail closed,
the client-IP resolver can no longer be moved by a client-supplied header, and the remaining
decisions are listed above as operator checks rather than left implicit.

---

*Prepared from source at HEAD `8aa94ba` with an uncommitted working tree. No application code
was modified. Findings V-02 and V-03 carry runtime preconditions stated inline; V-04 is
hygiene and no reachable advisory was demonstrated.*
