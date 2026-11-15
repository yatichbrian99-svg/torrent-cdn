# Security review 2 — independent adversarial assessment

**Target:** TorrentCDN, `origin/main` @ `188b7db` (PR #71 merged), branch
`review/full-pentest`.
**Scope:** the whole application as reachable from the internet, plus the
deployment configuration committed in this repository.
**Method:** map every route from the live FastAPI app → read the code path
that decides each trust question → prove the interesting ones with a local
test or a tool run. Prior reports were opened only *after* the finding list
existed, and only to answer "does this claim still hold?".
**Date:** 2026-11-15.

> This review does **not** conclude that the system is secure or
> production-ready. It states what was tested, what was found, and what was not
> looked at (see §1.4).

---

## 1. Executive summary

### 1.1 Counts

| Severity | Count | IDs |
|---|---|---|
| Critical | 0 | — |
| High | 1 | R-01 |
| Medium | 3 | R-02, R-03, R-04 |
| Low | 7 | R-05, R-06, R-07, R-08, R-09, R-10, R-11 |
| Info | 1 | R-12 |
| **Total** | **12** | |

Status split: 8 CONFIRMED (5 reproduced by an executable proof in
`backend/tests/security_review/test_review_findings.py`, 3 established by direct
code reading), 3 LIKELY, 1 HYPOTHESIS. 9 of the 12 are NEW; 3 are re-openings or
residuals of known items (R-04→V-09, R-06→V-10/A-04, R-07→F-10/F-11) and are
labelled as such rather than counted as discoveries.

### 1.2 Top five

1. **R-01 (High)** — `GET /files/public/{file_id}` serves *any* upload to
   *anyone* who knows its UUID. There is no visibility predicate anywhere in
   the query, and there is no visibility column to predicate on. Share
   revocation, expiry, download caps and password protection — all real,
   all correctly implemented on `/files/share/{token}` — are unenforceable
   against this second door. The response also hands back the owner's user
   UUID inside `minio_url`. *Sharing a file once makes it public forever.*
2. **R-02 (Medium)** — `/auth/*` is exempt from the global rate limiter, and
   `login`'s only budget is keyed `login_attempts:{ip}:{email}`. Rotating the
   email address removes the budget entirely, so one IP can drive bcrypt
   (cost 12, ~250 ms) as fast as it can send requests, and grows one Redis key
   per attempt.
3. **R-03 (Medium)** — TCDN-AI's checkout simulator is documented as
   triple-gated, the third gate being "a reference this server minted". It
   only checks the string prefix and parses the pack out of the reference, so
   on any non-production deployment with `TCDN_AI_FAKE_CHECKOUT=1` an
   authenticated console user mints unlimited credits.
4. **R-04 (Medium, re-opens V-09)** — `POST /analytics/event` remains an
   unauthenticated write into a file's counters. The added bounds (10× file
   size, 30/min/IP/file) limit *per-event* magnitude and rate, not the
   direction or the number of sources.
5. **R-06 (Low)** — `/auth/setup` promotes the caller to admin during the
   bootstrap window, and unlike every other privilege change it accepts a
   `tcdn_` API key and does not rotate sessions. A-04 removed API-key authority
   from the admin routes but not from the door that grants it.

### 1.3 What the review did *not* find

No SQL injection (all asyncpg calls are parameterised; semgrep and a manual
sweep agree). No command injection (`subprocess` is list-argv, no `shell=True`).
No SSRF (one classifier, pinned transport, per-hop revalidation). No secret
material in the working tree or in `git log --all -p` (0 hits across 485
commits). No `pull_request_target`, no unpinned action, no `curl | bash` in CI.
No JWT algorithm-confusion or missing-claim acceptance. No cross-tenant object
access on the CDN, live, notification, billing or AI console routes that I
tested by reading (the AI matrix is additionally covered by an existing
structural test).

### 1.4 Coverage — and what was not read

Read in full or in the relevant parts (backend): `main.py`, `auth.py`,
`security.py`, `mfa.py`, `config.py` (security-relevant blocks), `routes/`
(`auth`, `admin`, `billing`, `payouts`, `files`, `analytics`, `notifications`,
`verification`, `live`, `live_internal`, `upload` — upload's session, chunk,
finalize, presign-finalize handlers), `live_models.py`, `mediamtx.py`,
`ai/` (`ssrf`, `pinned_http`, `checkout_url`, `crypto`, `tickets`, `receipts`,
`verification2`, `routes_console`, `routes_openai`, `service` — settlement,
webhook, node registration, gateway measurement). Frontend: `middleware.ts`,
`proxy.ts`, `lib/security.ts`, `lib/auth.ts`, `public/sdk.js`. Infra:
`docker-compose.yml`, `Caddyfile`, every `.github/workflows/*.yml`,
`render.staging.yaml`.

**Not read** (so not covered by any verdict above): `frontend/app/**` page
components and route handlers beyond the two middleware files; `frontend/lib/*`
other than the two named; `backend/app/ai/gateway.py`, `worker.py`,
`attestation.py`, `store.py` internals beyond the settlement invariants;
`backend/app/routes/csp.py` beyond its route signature; the DB migration and
schema files; `backend/app/receipts.py` beyond the field binding; the Resend /
email templates; `deploy/tcdn-ai/**`; `docs/**` except the three prior security
documents used for §4; all of `backend/tests/**` except as cited. Two open PRs
(#72 `security/open-findings`, #73 `build/lockfile`) are **not** in this
baseline — where their fixes would have changed a finding, the finding says so.

Tools run: `semgrep` 1.182.1 (`tool-output/semgrep.json`, 20 findings, 18
false positives — see §3.3), `bandit` 1.9.4 (`tool-output/bandit.json`, 63
findings, 0 exploitable), route introspection
(`tool-output/routes-introspection.json`, 128 routes), a tree secret scan and a
full-history secret scan (`tool-output/secret-scan-*.txt`). `gitleaks`,
`trufflehog`, `pip-audit`, `hadolint`, `actionlint`, `zizmor` are **not
installed** in this environment, so those checks were done with purpose-written
scripts or by inspection; that is a coverage gap, stated plainly.

---

## 2. Findings

| ID | Severity | Status | Title | CVSS 3.1 |
|---|---|---|---|---|
| R-01 | **High** | CONFIRMED | Any upload is world-readable by UUID; share controls unenforceable; owner UUID leaked | 7.5 `AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N` |
| R-02 | Medium | CONFIRMED | `/auth/login` has no per-IP budget: bcrypt amplification and unbounded Redis keys | 5.3 `AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:L` |
| R-03 | Medium | CONFIRMED (test) | Simulated checkout credits a reference the server never minted | 6.5 `AV:N/AC:L/PR:L/UI:N/S:U/C:N/I:H/A:N` |
| R-04 | Medium | CONFIRMED (test) | Unauthenticated analytics writes still forge delivery counters (re-opens V-09) | 5.3 `AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:L/A:N` |
| R-05 | Low | CONFIRMED (test) | `/api/health/live` returns the monitor's raw error text | — |
| R-06 | Low | LIKELY | `/auth/setup` self-promotion accepts API keys and skips session rotation | — |
| R-07 | Low | CONFIRMED (test) | `get_optional_user_id` performs no revocation or logout check (dead code) | — |
| R-08 | Low | LIKELY | Direct-mode AI billing trusts the worker's `input_tokens` with no independent measure | — |
| R-09 | Low | LIKELY | Payout daily cap is check-then-act; no MFA on money actions | — |
| R-10 | Low | HYPOTHESIS | CDN billing webhook trusts `metadata.plan`; idempotency is Redis-only | — |
| R-11 | Low | CONFIRMED | `/upload/chunk/*` is exempt from the global limiter and has none of its own | — |
| R-12 | Info | CONFIRMED | Stale public-route allowlist entries; inconsistent AI Redis namespace | — |

All file:line references are to `origin/main` @ `188b7db`.

---

## R-01 — Any upload is world-readable by UUID, and share controls cannot revoke it · **High** · CONFIRMED

**CVSS 3.1:** 7.5 `AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N`
**CWE:** CWE-284 (Improper Access Control), CWE-639 (Authorization Bypass
Through User-Controlled Key)

**Where.** `backend/app/routes/files.py:275` (`get_public_file`), query at
`:348`:

```sql
SELECT id, filename, minio_url, torrent_magnet, file_size_mb
FROM uploads WHERE id = $1
```

Compare `access_share_link` at `:697`, which joins `share_links` and enforces
`revoked_at`, `expires_at`, `max_downloads`/`download_count` and
`password_hash`, with an atomic claim on the way out.

**Root cause.** Download authorization is modelled per *channel* (a share link),
not per *file*. `uploads` has no visibility state at all — no `is_public`, no
`shared`, no `revoked_at` — so the embed endpoint and the share endpoint cannot
agree on whether a file is public. The embed player needs an unauthenticated
metadata fetch, so `/files/public/{file_id}` was added with the file UUID as
its only capability, and that capability is never withdrawn. The handler even
documents the leak it accepts: *"minio_url contains the user_id UUID in the
path… To hide the user_id would require a proxy endpoint"*.

**Impact.**

* Anyone who has ever seen a file's UUID — in an embed `<iframe src>`, in a
  share page's network tab, in a support screenshot, in a browser history —
  keeps permanent access to the bytes, and to a direct R2 URL, with no account.
  Revoking the share link (`DELETE /files/links/{link_id}`), letting it expire,
  or hitting its download cap changes nothing: those controls live in
  `share_links`, which this path never reads.
* The response discloses the owner's user UUID (`minio_url` path) and the
  filename, which is more than the documented "aggregate, low-sensitivity"
  intent of the public surface.
* `GET /analytics/public/{file_id}` (`backend/app/routes/analytics.py:550`)
  takes the same shape — `WHERE id = $1`, no visibility predicate — so it also
  answers "does this UUID exist?" for any file, and serves its view/P2P
  aggregates.
* Download caps and per-link passwords are advertised product controls. A user
  who relies on them is misled, which is the part that makes this High rather
  than a design opinion.

**Preconditions.** Knowledge of a file UUID. No authentication, no interaction,
no special configuration.

**Proof.** Code path above, plus a structural test that pins the absence:
`test_public_file_lookup_has_no_visibility_predicate` drives the route, captures
the SQL it issued, and asserts there is no `share_state` / `revoked_at` /
`expires_at` predicate and that the owner UUID is in the response body. It passes
on `main` and is the test to invert when the fix lands. The exploit itself is a
single unauthenticated GET once a UUID is known, so nothing further needs to be
demonstrated to establish reachability — only that the check is missing.

**Fix.** Add the missing state, then enforce it:

1. Migration: `uploads.share_state` (`private` | `public`) default `private`,
   and `public_since`/`public_revoked_at`.
2. `/files/public/{id}`: `WHERE id = $1 AND share_state = 'public'`; anything
   else is a 404 (not 403 — same reasoning as the AI routes' object-level rule).
3. `DELETE /files/{id}`-adjacent endpoint or `PATCH /files/{id}` field to flip
   `share_state` back to `private`, and make link revocation optionally do it.
4. Serve bytes through a proxy (`/files/download/{unsigned_token}`) or a
   short-TTL signed URL so the R2 object path stops embedding the owner UUID.
   The signed-URL route is the smaller change and also fixes the leak.
5. Same predicate on `/analytics/public/{file_id}`.

**Regression test.** `test_public_file_lookup_has_no_visibility_predicate`
(inverted once fixed: assert the predicate is present and a private file 404s).
Add a cross-tenant test: owner A private → anonymous GET is 404; after
`share_state = 'public'` → 200; after revoke → 404 again.

**NEW.** No prior report covers this. `docs/security/ASSESSMENT.md` lists
A01 (broken access control) as "the only populated category" and names only
V-01/V-08; this is a second, larger instance of the same category.

---

## R-02 — `/auth/login` has no per-IP budget: bcrypt amplification and unbounded Redis keys · **Medium** · CONFIRMED

**CVSS 3.1:** 5.3 `AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:L`
**CWE:** CWE-770 (Allocation of Resources Without Limits), CWE-307 (Improper
Restriction of Excessive Authentication Attempts)

**Where.** `backend/app/routes/auth.py:512` (`login`), budget key at `:523`:

```python
rate_key = f"login_attempts:{ip}:{data.email}"
```

and the exemption that removes the safety net, `backend/app/main.py:541`
(`"/auth/"` in the global-limiter skip list).

**Root cause.** The lockout is per *(IP, email)* — the right key for slowing one
account's brute force, the wrong key for bounding what one host can spend.
The global limiter was deliberately removed from `/auth/*` on the stated
assumption that *"every auth endpoint already carries a DEDICATED, tighter
per-IP control"* (`main.py:526`); for `login` that premise does not hold,
because the dedicated control is per-email.

**Impact.** Each request runs bcrypt cost 12 — ~250 ms of a single vCPU — and
for an *unknown* address it deliberately runs a dummy hash to keep the timing
uniform. One host sending `{"email": f"u{i}@x.test", "password": "x"}` at even
4 req/s keeps a small instance's CPU pinned, and the Redis effect is one key
per attempt (5-attempt counter key, 15-minute TTL): millions of keys if the
attacker wants a memory problem instead. Practical severity is Medium rather
than High because the edge (Cloudflare/Render) absorbs pure volume and the
impact is recoverable; the underlying sink is nonetheless unbounded and
unauthenticated.

**Preconditions.** None.

**Proof.** Code reading: the only limiter on the path is keyed with the
attacker-chosen email, and the global limiter is skipped for `/auth/`. Not
load-tested — no DoS was attempted, per the rules of engagement.

**Fix.** In `login`, before any bcrypt work: a second counter keyed
`login_attempts_ip:{ip}` (e.g. 30/15 min) *in addition to* the per-email one,
and cap the number of distinct email keys created per IP per window. Cheaper
still: require a body-level token/PoW or a cookie set by the login page. Do not
re-enable the global limiter for `/auth/*` — the comment's NAT reasoning is
valid; add a *tight* auth-specific budget instead.

**Regression test.** `tests/test_auth_login_ip_budget.py`: 31 logins from one
IP with 31 distinct emails → the 31st is 429; 5 attempts on one email → 429
(unchanged).

**NEW.**

---

## R-03 — Simulated checkout credits a reference the server never minted · **Medium** · CONFIRMED (test)

**CVSS 3.1:** 6.5 `AV:N/AC:L/PR:L/UI:N/S:U/C:N/I:H/A:N`
**CWE:** CWE-472 (External Control of Assumed-Immutable Web Parameter),
CWE-345 (Insufficient Verification of Data Authenticity)

**Where.** `backend/app/ai/routes_console.py:528` (`simulate_checkout`), gate at
`:89` (`_ref_is_simulated`) and `:96` (env flag). The module docstring at `:21`
claims it is "triple-gated: development/test environment,
`TCDN_AI_FAKE_CHECKOUT=1`, and a reference this server minted in simulated
mode".

**Root cause.** The third gate is implemented as a string test:

```python
def _ref_is_simulated(reference: str) -> bool:
    return reference.startswith("tcdnai-sim-")   # shape, not provenance
```

The pack is then parsed out of the same string (`tcdnai-sim-<pack>-<hex>`), and
the balance is credited. Nothing compares the reference with a checkout record
the server wrote. A comment asserts the stronger property; the code never had
it.

**Impact.** On any non-production deployment running with the flag (the shape
the TCDN-AI end-to-end journey needs), any authenticated console user mints
arbitrary credits: choose `scale`, repeat. Production is protected only by the
environment check — the flag *and* non-prod are both required, so the exposure
is staging/demo/CI environments, which are exactly where real Paystack keys are
sometimes still present. That is why this is Medium and not Low.

**Preconditions.** Authenticated console account; `APP_ENV != production` and
`TCDN_AI_FAKE_CHECKOUT=1`.

**Proof.** `test_simulate_checkout_credits_a_reference_the_server_never_minted`
in `backend/tests/security_review/test_review_findings.py` — invents a
reference, calls the handler, asserts the balance went up and the response says
`paid`. Passes today.

**Fix.** Make the gate real: when `POST …/billing/checkout` runs in simulated
mode, persist `(reference, account_id, pack, created_at, state='pending')`;
`simulate` must load that row `WHERE reference = $1 AND account_id = $2 AND
state = 'pending'` and flip it to `paid` in the same transaction as the credit.
Missing row → 404. Also stop parsing the pack out of the reference. If a
persisted simulated checkout is unwanted, delete the endpoint and let the
journey use the webhook with a fake provider.

**Regression test.** The existing test inverted: invented reference → 404 and
balance unchanged; a reference returned by `checkout` → 200 and credited once
(second call is idempotent).

**NEW.**

---

## R-04 — Unauthenticated analytics writes still forge delivery counters · **Medium** · CONFIRMED (test) — re-opens V-09

**CVSS 3.1:** 5.3 `AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:L/A:N`
**CWE:** CWE-799, CWE-20

**Where.** `backend/app/routes/analytics.py:377` (`POST /analytics/event`).

**Root cause.** The beacon is unauthenticated by design (logged-out embed
viewers must post it), and the client is trusted for `event_type`,
`bytes_p2p`, `bytes_origin` and the view counter. V-09 accepted this as a
bounded abuse: per-IP cap, per-file cap, 10× file-size magnitude bound, sampling
under load. Those bound *how much one event can claim* and *how fast one IP can
claim it*; they do not make the claim true, and 30/min/IP/file is a rate, not a
proof.

**Impact.** Any anonymous party can move the numbers an owner sees on the
dashboard and that `/analytics/public/{file_id}` publishes: views, P2P offload
percentage, bandwidth saved. Today these appear to be informational; the moment
any settlement, ranking or abuse decision consumes `bytes_p2p`, it becomes a
money finding. V-09's own mitigation line says exactly this: *"if metrics drive
money, sign the event or accept only server-derived counters."*

**Preconditions.** None; only a file UUID.

**Proof.** `test_analytics_view_inflation_needs_no_account` — anonymous POST,
`200 {"detail": "Event tracked"}`, no credential of any kind.

**Fix.** Derive the counters server-side where they matter: the CDN already
sees the requests that would prove a peer or an origin fetch. If the client
number must stay, sign the event with a per-file key minted into the embed page
and cap the signed claim at the file size; treat unsigned events as
view-only and mark them `unverified` in the owner's dashboard.

**Regression test.** `tests/test_analytics_signed_events.py`: unsigned
`peer_joined` does not increment P2P bytes; a signed event beyond file size is
clamped.

**BYPASS-adjacent of V-09** (`docs/security/ASSESSMENT.md:457`). Re-reported
because the accepted-risk note assumes the counters are informational, and the
dashboard presents them as measurements; the status is unchanged from V-09's
"fix: none strictly required".

---

## R-05 — `/api/health/live` returns the monitor's raw error text · **Low** · CONFIRMED (test)

**Where.** `backend/app/main.py:964` (route), `:1003`
(`"last_error": h.get("last_error")`).

**Root cause.** The endpoint is unauthenticated and passes the monitoring loop's
exception string through verbatim.

**Impact.** Information disclosure: internal hostnames/ports and failure
topology (`mediamtx http://10.0.3.17:9997 …`, backend URL in a hook message).
Useful for targeting; not a step on its own. The docstring promises "counts and
heartbeat ages only, no ids or secrets" — the payload contradicts it.

**Proof.** `test_health_live_leaks_monitor_error_text` — an anonymous GET returns
the injected error string containing an internal `host:port`.

**Fix.** Return a boolean/`degraded` flag plus a stable error *code*; log the
detail. If operators need the text, put it behind `require_admin_jwt`.

**Regression test.** Same test inverted: response must not contain `://`, digits
in a `host:port` shape, or any key named `last_error`.

**NEW.** (F-03 in the October pentest noted this path was 404; it exists now,
and the disclosure came with it.)

---

## R-06 — `/auth/setup` self-promotion accepts API keys and skips session rotation · **Low** · LIKELY

**Where.** `backend/app/routes/auth.py:810` (`setup_first_admin`), dependency
`get_current_user_id`; compare `admin_toggle_admin`
(`backend/app/routes/admin.py`, `revoke_user_sessions` on the privilege change).

**Root cause.** The bootstrap door is gated on configuration
(`ADMIN_SETUP_ENABLED`, optionally `ADMIN_SETUP_TOKEN`, and `admin_count = 0`),
not on the strength of the caller's credential. Two consequences:

* It accepts **any** credential `get_current_user_id` accepts, which includes a
  `tcdn_` API key. A-04 deliberately removed API-key authority from the admin
  routes; this endpoint grants that authority, so the removal is incomplete.
  API keys have wider exposure than a browser JWT: they are pasted into SDKs,
  embed pages and `POST /api/live/token` bodies.
* It does **not** call `revoke_user_sessions`, unlike `toggle-admin`. Every
  token the account already holds (including one in an old backup) keeps
  working and *gains* admin, because `is_admin` is read per request.

**Impact.** With the flag on and no admin present — a fresh deployment, or one
whose only admin was removed by direct DB surgery — a leaked API key becomes
full admin. It requires an operator misconfiguration (V-10's precondition),
which is why this is Low and not higher.

**Preconditions.** `ADMIN_SETUP_ENABLED=true`, `admin_count = 0`, a stolen
`tcdn_` key.

**Proof.** Code reading of the dependency graph (`require_jwt_only` is absent
from this route) and of the absence of a rotation call. Not exploited.

**Fix.** Use `get_current_user_id_jwt_only` on `/auth/setup`, call
`revoke_user_sessions(user_id)` after promotion, and (A-07 style) make
`ADMIN_SETUP_ENABLED` without `ADMIN_SETUP_TOKEN` a boot failure rather than a
log line.

**Regression test.** `tests/test_admin_setup_scope.py`: API key → 403;
promotion rotates `security_stamp` (a pre-existing token is rejected).

**BYPASS/residual of V-10 + A-04.**

---

## R-07 — `get_optional_user_id` performs no revocation or logout check · **Low** · CONFIRMED (test)

**Where.** `backend/app/auth.py:435` (`get_optional_user_id`) vs
`:279` (`_token_revoked_by_password_change`), both used by
`get_current_user_id` at `:345`.

**Root cause.** The optional dependency decodes and returns `sub` without the
password-change stamp check and without the `jti` blocklist check. It has **zero
call sites today** (`grep -rn get_optional_user_id backend/app` → definition
only), so nothing is exploitable now; it is a loaded gun in the drawer.

**Impact.** The first route that uses it for an identity-bearing action
inherits a revoked-token hole — precisely the class F-10/F-11 closed.

**Proof.** `test_optional_auth_ignores_password_change_revocation`: a token
minted before a stamp bump is rejected by `get_current_user_id` (401) and
accepted by `get_optional_user_id` (returns the user id). Passes today.

**Fix.** Delete it, or implement it as `try: return await get_current_user_id(...)
except HTTPException: return None` with an allowlist of the exceptions.

**Regression test.** The same test, inverted.

**BYPASS-adjacent of F-10/F-11** (session revocation), latent.

---

## R-08 — Direct-mode AI billing trusts the worker's `input_tokens` · **Low** · LIKELY

**Where.** `backend/app/ai/service.py:1387` (`_reconcile_and_settle`):
`billed_input = receipt.input_tokens`; gateway authority only applies
`if self.settings.gateway_billing_authority and measurement is not None`
(`:1436`); cap at the hold (`:1456`).

**Root cause.** In gateway mode the coordinator counted the prompt itself, so an
over-claim can be disproved and the node is suspended by
`_account_node_billing(overclaim=True)`. In direct (non-gateway) placements
there is no measurement, so the only bound is the customer's own hold, and
`overclaim` is never true — the node-level overclaim detector is blind on that
path.

**Impact.** A malicious worker returns a cheap/incorrect completion, claims
`input_tokens` up to the hold, is paid for the full hold, and the customer is
charged it. Loss per job is bounded by the hold (good design), but it is
repeatable and undetected. Requires a worker-scoped key, which is
admin-provisioned (`POST /api/ai/v1/admin/api-keys`) — hence Low.

**Fix.** Count the prompt on the coordinator side in direct mode too (it holds
the ciphered prompt; the tokenizer can run on it before handing it out), or
price direct mode on measured output only and treat input as a fixed per-job
fee. Either way, feed the same overclaim accounting in both modes.

**Regression test.** `tests/test_ai_node_billing.py` extension: a direct-mode
receipt claiming 100× the placed prompt is billed at the placed prompt count
and the node's overclaim counter increments.

**NEW.**

---

## R-09 — Payout daily cap is check-then-act; no MFA on money actions · **Low** · LIKELY

**Where.** `backend/app/routes/payouts.py:485`:

```python
if int(spent_today) + cents > settings.payout_daily_cap_cents:
```

then the transfer is initiated. Second-admin approval and a write-ahead row are
present and good; the `spent_today` read is not serialised against concurrent
requests.

**Impact.** Two concurrent payouts each pass the check, together exceeding the
daily cap by up to one transfer. Real money, but bounded by one transfer and
gated behind an authenticated owner plus a second admin — Low.

**Fix.** `SELECT … FOR UPDATE` on the day's ledger row, or a single conditional
insert (`WHERE spent + new <= cap RETURNING`) exactly as A-03 did for plan caps.
Consider requiring MFA (`/auth/mfa/verify` style) on `/billing/payouts` and
recipient creation; money actions currently need only a session token.

**Regression test.** `tests/test_payout_daily_cap_race.py`: two concurrent
`POST /billing/payouts` at cap-1 → exactly one succeeds.

**NEW** (A-03 fixed the same pattern elsewhere; this instance was missed).

---

## R-10 — CDN billing webhook trusts `metadata.plan`; idempotency is Redis-only · **Low** · HYPOTHESIS

**Where.** `backend/app/routes/billing.py` webhook handler (`charge.success`).

**Root cause.** The signature is the real control and it is correct
(HMAC-SHA512 over the raw body, `hmac.compare_digest`, no re-serialisation).
Beyond that, the handler applies the plan named in `metadata` without checking
that the amount paid matches the server's price for that plan, and records the
event id only in Redis. The AI webhook (`ai/routes_*`) *does* re-verify amount
and currency.

**Impact.** A valid, signed Paystack event for a smaller amount (a test charge,
a future prorated plan, a plan key that ever becomes client-settable) grants the
named plan. Replay after a Redis flush re-applies the same plan — harmless —
but the asymmetry with the AI path is the smell: one of the two is right.

**Preconditions.** A signed Paystack event whose metadata names a plan it did
not pay for. If `metadata.plan` is only ever set server-side from a
server-priced checkout, this is not exploitable today — hence HYPOTHESIS, not
LIKELY. Verify in a Paystack test-mode transaction before deciding.

**Fix.** Recompute the expected amount from the plan and refuse a mismatch
(copy the AI path); persist the event id in Postgres, not only Redis.

**Regression test.** `tests/test_billing_webhook_amount.py`: signed event with a
plan/amount mismatch → 400 and no plan change.

**NEW**, related to A-04's "money paths re-verify" intent.

---

## R-11 — `/upload/chunk/*` is exempt from the global limiter and has no limiter · **Low** · CONFIRMED

**Where.** `backend/app/main.py:542` (`"/upload/chunk/"` in the exemption
tuple), `backend/app/routes/upload.py:1615` (`upload_chunk`) — the only budget
is the 8 MB body cap (`main.py:686`) and the session's declared size.

**Impact.** Unlimited authenticated 8 MB POSTs. Each is bounded in disk by
`index * MAX_CLIENT_CHUNK_SIZE + len(data) <= session["file_size"]`, so this is
not a storage bomb; it is request-rate CPU/bandwidth, and a way to keep a
pending chunk session alive. Low.

**Fix.** Count chunk posts against the same per-IP upload budget (the exemption
was added for the browser's retry traffic, not to remove the budget), or gate
on `upload_id` creation time and total bytes.

**Regression test.** `tests/test_upload_chunk_budget.py`.

**NEW.**

---

## R-12 — Consistency and hygiene · **Info** · CONFIRMED

Two small things that will mislead the next reviewer:

* `backend/tests/test_authorization_matrix.py` declares four public patterns
  that match no route (`/auth/refresh`, `/api/share/*`, `/api/public/*`,
  `/metrics`) via `NOT_ROUTED`. They are excluded from the "stale allowlist"
  assertion, so a genuinely stale entry would now pass unnoticed. `/auth/refresh`
  does not exist at all.
* `backend/app/ai/service.py:666` writes
  `tcdn:ai:verification:dispatches:{day}` while everything else in the AI module
  is namespaced `tcdn-ai:` (`app/ai/redis_cache.py:36`). Harmless today,
  but it means an operator's `tcdn-ai:*` key audit misses this key, and a
  namespace collision is now possible.

**Fix.** Delete the dead patterns (and the `NOT_ROUTED` exemption with them);
use `REDIS_PREFIX` for the dispatch counter.

---

## 3. Verification of prior claims

### 3.1 Summary

| Prior ID | Claim | Verdict after reading the code |
|---|---|---|
| V-01 | Admin dependency accepts CDN API keys (High) | **VERIFIED FIXED** — every `/admin/*` route carries `require_admin_jwt`; `tests/test_admin_jwt_only.py` enforces it. Residual: the *grant* door still accepts API keys (R-06). |
| V-02 | Share-link download quota not atomic | **VERIFIED FIXED** — `access_share_link` does an atomic claim; the cheap pre-check is explicitly labelled as advisory. |
| V-03 | Client IP from client-supplied XFF | **VERIFIED FIXED** — hop-count model; at `TRUSTED_PROXY_HOPS=0` the header is ignored. |
| V-04 | Dependencies not pinned | **NOT RE-VERIFIED** — `requirements.txt` hash pinning is PR #73's subject, outside this baseline. |
| V-05 | Actions pinned to tags | **VERIFIED FIXED** — every `uses:` in `.github/workflows` is a 40-char SHA. |
| V-06 | Hook secret: non-constant-time, query string, fail-open | **PARTIALLY FIXED** — `compare_digest` + IP allowlist + 503 in production; the query-string form necessarily remains (A-06). |
| V-07 | MFA backup codes unkeyed SHA-256, TOTP replay | **NOT RE-VERIFIED** — out of the read set. |
| V-08 | `_reject_public` refuses on header presence | **NOT RE-VERIFIED**. |
| V-09 | Unauthenticated analytics writes (Low) | **STILL PRESENT**, bounded as described → R-04. |
| V-10 | `/auth/setup` self-promotion with flag on and token absent | **PARTIALLY FIXED** — A-07 makes the flag-without-token combination refuse to boot; the promotion path still accepts API keys and skips rotation → R-06. |
| V-11 | Verification/reset tokens derive from `JWT_SECRET` | **NOT RE-VERIFIED** (no cross-protocol collision demonstrated). |
| V-12 | In-process fallbacks for nonce/replay/rate-limit state | **STILL TRUE** — and the deployed environment reports `REDIS_URL` unset, so it is the *active* mode, not a fallback. |
| V-13 | Audit archives committed in `dist/` | **STILL TRUE** — three zips present. |
| V-14 | `minioadmin` default in compose | **OPEN** (A-09). Password still mandatory via `:?`, ports bound to loopback. |
| V-15 | Tokens in `localStorage` | **STILL TRUE** — `frontend/lib/auth.ts:29`. |
| A-01 | Import SSRF via embedded IPv4 | **VERIFIED FIXED** — one classifier in `ai/ssrf.py`, transitional prefixes refused wholesale, pinned transport with per-hop revalidation. |
| A-02 | Unlimited concurrent imports | **VERIFIED** — per-account concurrency cap returns 429. |
| A-03 | Plan-cap check-then-increment | **VERIFIED FIXED** — conditional upsert in the same transaction. |
| A-04 | Admin API-key authority | **VERIFIED FIXED** for `/admin/*`; incomplete for the grant path (R-06). |
| A-05 | Non-constant-time hook secret | **VERIFIED FIXED**. |
| A-06 | Hook secret in the query string | **PARTIAL** — as documented; residual is a deployment change. |
| A-07 | Production misconfigurations logged, not refused | **VERIFIED FIXED** — observed directly: the app refuses an unsafe production boot during route enumeration. |
| A-08 | Actions pinned by tag | **VERIFIED FIXED**. |
| A-09 | `minioadmin` default in production | **OPEN** as documented. |
| A-10 | `TRUSTED_PROXIES` unset | **CLOSED** — the variable is gone; hop count supersedes it. |
| A-11 | Dev hooks unauthenticated | **ACCEPTED** as documented; production fails closed. |
| F-10 | JWT without `iat` bypasses revocation | **VERIFIED FIXED** — `decode_access_token` requires `sub`/`exp`/`iat`. |
| F-11 | Logout does not revoke | **VERIFIED FIXED** — `jti` blocklist plus DB stamp. Residual: `get_optional_user_id` (R-07). |
| F-14 | Signed token for a non-existent user authenticates | **NOT RE-VERIFIED**. |
| F-15 | NUL byte → 500 + stack trace | **VERIFIED FIXED** by reading the pattern (input validation before DB binding); not re-triggered. |

Of the 30 prior claims checked here: **14 verified fixed**, 3 partial (V-06,
V-10, A-06), 1 closed by supersession (A-10), 7 still open or still true
(V-09, V-12, V-13, V-14, V-15, A-09, A-11 — of which A-09/A-11 were already
accepted as open), and **5 could not be re-verified inside this read set**
(V-04, V-07, V-08, V-11, F-14). The five are a coverage statement, not a doubt
about the original work.

### 3.2 Fix-verification method

For each row: locate the code the fix claims to touch, read it, and check the
claimed invariant from the outside in (dependency attached to the route → the
predicate in the query → the failing case). Where a prior report named a test,
the test file was checked for existence, not for content; none was run except
the suite's own `conftest` fixtures, reused by the new proofs.

### 3.3 Tool noise (so the next reviewer does not re-triage it)

* **semgrep** — 20 findings: 11 "logger credential" hits (`logger.info("… %s",
  api_key)` style; the values are key *ids*, and none is a secret), 7 SHA-1 hits
  that are BitTorrent infohashes (required by the protocol), 2
  "directly-returned-format-string" in `routes/files.py:584,590` (fixed strings
  in an HTTP detail, no interpolation of user input). **0 actionable.**
* **bandit** — 63 findings, 6 High = B324 SHA-1 (infohash again). Mediums:
  B104 bind-all (`config.py:189`, a default that production overrides), B310
  `urlopen` with fixed URLs (`config.py:579/596/608`), B108 `/tmp` thumbnail
  path (`upload.py:679`, `mkstemp`-adjacent temp name), B603/B607 `ffmpeg`
  list-argv (`upload.py:680`, no shell). **0 actionable.**
* **Secret scan** (`tool-output/scan_secrets.py`, outputs in
  `tool-output/secret-scan-tree.txt` / `secret-scan-history.txt`) — tree: 3
  hits, all benign: `backend/app/routes/upload.py:440` reads
  `settings.minio_secret_key` (no literal), `.github/zap/seed.py:34` is the ZAP
  job's disposable seed password (an ephemeral scanned environment, not a live
  credential — worth knowing it is committed), `backend/tests/test_mfa.py:34`
  is the public RFC 6238 test vector. History (`git log --all -p`, 485
  commits): 7 hits, all of the same three kinds plus a comment in
  `backend/scripts/live_ai_journey.py:138`. **No live secret in the tree or in
  history.** gitleaks/trufflehog were not available, so this is a
  high-signal-prefix + entropy substitute, not their rule set.

---

## 4. Attack chains

**C1 — Permanent public access (R-01), no account required.**
An owner shares a file once, then revokes the link and sets a download cap.
Anyone who kept the embed URL (`/embed/<file_id>`) or the share page's network
log requests `GET /files/public/<file_id>` and receives `minio_url` +
`torrent_magnet`. The bytes are read directly from R2; the share row's
`revoked_at`, `expires_at`, `max_downloads` and `password_hash` are never
consulted. The owner's dashboard shows the link as revoked. Chain ends there
today; it combines with R-04 (inflate the file's public stats) and R-05 (learn
the internal topology) for targeting.

**C2 — Stage-to-prod credit minting (R-03).**
Staging runs with `TCDN_AI_FAKE_CHECKOUT=1` so the e2e journey can run. A
reviewer or contractor with a console account in staging invents
`tcdnai-sim-scale-<hex>`, credits the account, and uses staging credentials to
exercise anything that trusts an account balance. No production money moves;
the integrity of the demo and any shared staging account does not survive.

**C3 — Cheap availability hit (R-02 + R-11).**
One host loops `/auth/login` with rotating emails (bcrypt) and, if it holds any
account, `/upload/chunk` with 8 MB bodies. Neither path is in the global
budget. A 1-vCPU instance is saturated by the first loop alone. *Not executed* —
no DoS was attempted.

**C4 — Revoked-session reuse, if a future route reaches for R-07.**
A stolen token is revoked by a password change; a route added later uses
`get_optional_user_id` for its identity and accepts the token. Today the
dependency is unused, so the chain is hypothetical.

---

## 5. Prioritised remediation

Small, independently reviewable PRs, in this order. Nothing here requires
touching TCDN-AI's cryptography or the payment signature path, both of which
are sound.

| # | PR | Contents | Findings |
|---|---|---|---|
| 1 | `security/file-visibility` | migration (`share_state`), predicate on `/files/public/{id}` and `/analytics/public/{id}`, `PATCH /files/{id}` field, signed-URL download route | R-01 (the 404 predicate alone is ~15 lines and stops the bleed; the signed URL can follow) |
| 2 | `security/auth-login-budget` | per-IP counter in `login`, distinct-email cap per IP | R-02 |
| 3 | `security/ai-checkout-provenance` | persist simulated checkouts; `simulate` requires the row; stop parsing the pack from the reference; fix the docstring | R-03 |
| 4 | `security/admin-setup-jwt-only` | `get_current_user_id_jwt_only` on `/auth/setup` + `revoke_user_sessions`; boot-fail on flag-without-token | R-06 |
| 5 | `security/health-live-redaction` | stable error code instead of `last_error` | R-05 |
| 6 | `security/payout-cap-atomic` | conditional insert / row lock on the daily cap; MFA gate on payouts | R-09 |
| 7 | `security/billing-webhook-amount` | recompute plan price, refuse mismatch, persist event id in Postgres | R-10 (after confirming with a test-mode transaction) |
| 8 | `security/analytics-signed-events` | per-file event key in the embed page, signed P2P claims | R-04 |
| 9 | `chore/delete-dead-auth-dep` | delete `get_optional_user_id` (or delegate to `get_current_user_id`) | R-07 |
| 10 | `security/ai-direct-mode-metering` | count the prompt coordinator-side in direct mode; feed the overclaim counter | R-08 |
| 11 | `chore/review-hygiene` | chunk-post budget; drop the four stale allowlist patterns; `REDIS_PREFIX` for the dispatch counter | R-11, R-12 |

Items 4, 5, 9 and 11 are under an hour each. Item 1 is the only one with a
migration and a data-shape decision (default `private` will 404 existing embeds
until owners re-share — that is the correct default, and it needs a product
call and a one-off backfill for files currently embedded).

---

## 6. Fix prompt (ready to paste)

> You are fixing the findings in `docs/security/review/SECURITY_REVIEW_2.md`.
> Work on a branch off `main`, one PR per item in §5 in the listed order, and do
> not merge. For each item: read the current code path first, fix the cause (not
> the symptom), and add the regression test named in the finding — a test that
> fails on `main` and passes after the change. Do not weaken existing
> assertions, do not add lint/type suppressions, and do not touch application
> code outside the finding's blast radius.
>
> Start with **R-01** (`backend/app/routes/files.py:275`, query at `:348`):
> `GET /files/public/{file_id}` serves any upload to anyone who knows the UUID,
> and no share control (`revoked_at`, `expires_at`, `max_downloads`,
> `password_hash` in `share_links`) is consulted. Add a visibility column to
> `uploads` (default `private`), predicate both `/files/public/{id}` and
> `/analytics/public/{id}` on it, return 404 — never 403 — for anything not
> explicitly public, add the owner-side endpoint to set and unset it, and stop
> serving `minio_url` with the owner UUID embedded (short-TTL signed URL).
> Backfill only files that are currently embedded, and write the cross-tenant
> test described in the finding.
>
> Then **R-02** (`backend/app/routes/auth.py:512`, key at `:523`): login's only
> budget is `login_attempts:{ip}:{email}`, and `/auth/*` is exempt from the
> global limiter (`backend/app/main.py:541`), so rotating the email makes bcrypt
> cost unbounded per IP. Add a per-IP budget checked before any bcrypt work,
> keep the per-email lockout as-is, and cap distinct email keys per IP per
> window. Do not re-enable the global limiter for `/auth/*` — the NAT rationale
> in the comment is valid.
>
> Then **R-03** (`backend/app/ai/routes_console.py:528`, `_ref_is_simulated` at
> `:89`): the docstring claims the reference was minted by this server; the code
> only checks the `tcdnai-sim-` prefix and parses the pack out of the string, so
> any authenticated console user mints credit on a non-production box with
> `TCDN_AI_FAKE_CHECKOUT=1`. Persist the checkout when it is created, require
> `WHERE reference = $1 AND account_id = $2 AND state = 'pending'` in a
> transaction with the credit, 404 otherwise, and correct the comment.
>
> Report at the end: each finding's status closure, the test that proves it, and
> anything you found that this review missed.
