# TCDN-AI — ground truth and track roadmap

Written before any code change in this pass, from the tree at `fix/audit-pass-2`
(`c1d7778`, 2026-11-15). Every row below was checked against the code, not copied
from a claim document — `LIMITATIONS.md` has at least one stale paragraph (it says
the nonce store is in-process only and the sample uses a "fixed salt"; both are
out of date), so its text is treated as a hypothesis.

**Status vocabulary.** `done` = implemented and exercised by a test I found;
`partial` = some of it exists and some stated guarantee does not hold; `missing` =
absent. **Evidence** is `file:line` for the claim, plus the test that pins it
where one exists.

**Size.** S = under a day, M = a few days, L = a week or more of focused work
before it can be called finished, XL = needs hardware or a third party.

**Blocks.** `(a)` an invited-alpha account getting a real completion end to end;
`(b)` a public beta; `(c)` neither.

---

## 0. Identifiers used in this document

**Only two registers are authoritative, and this document tracks nothing else:**

- `V-nn` — findings in `docs/security/ASSESSMENT.md`.
- `A-nn` — findings in `docs/SECURITY_AUDIT_2026-11.md`.

An earlier draft of this document also carried the numbered items from the
original brief. Those numbers have no text behind them in this tree — nothing in
`docs/` describes a numbered "item 4/5/10/12/13–17", and
`docs/SECURITY_AUDIT_2026-11.md` contains findings **A-01 … A-11** only. They are
removed rather than remapped, so no work is tracked under an identifier that
cannot be looked up. Two things the brief described in its own words were
scoped straight from the code and live in §2 and §3 below; both correspond to
register entries:

| Described in the brief | Register entry | Where the scope is |
|---|---|---|
| Presign / share-link TOCTOU | V-02 (fixed), plus the residual in §2 | §2 |
| Paystack `authorization_url` host/scheme allowlist | not a register finding — raised in `docs/tcdn-ai/FRONTEND_PLAN.md:74` | §3 |
| httpOnly cookie + CSRF | **V-15** (added to the register by this pass, from the residual-risk bullet at `docs/security/ASSESSMENT.md:796`) | §3 |

**`docs/security/ASSESSMENT.md` and `docs/SECURITY_AUDIT_2026-11.md` disagree with
the code in one place, and I chose the code.** A-10 says an unset
`TRUSTED_PROXIES` makes per-IP limits spoofable. That variable no longer exists:
V-03 was fixed in `850b434` (this branch) by replacing CIDR trust with a hop
count, so A-10 is closed by supersession, not by an unset value.

---

## 1. The 18 gaps in `LIMITATIONS.md`

| # | Gap | Status | Evidence | Size | Depends on | Blocks |
|---|---|---|---|---|---|---|
| 1 | Direct-to-VRAM loading | **missing** | `app/ai/shards.py:314` `GpuDirectSink`; every method raises `HardwareUnavailable` (`:335`, `:341`, `:344`, `:347`). `DiskSink` (`:243`) writes to a directory | XL (needs CUDA + a GPU host) | hardware | (c) |
| 2 | P2P weight transport | **partial** | `ShardPeer` protocol `app/ai/shards.py:353`; `HttpsOriginPeer` `:371` (https-only, allowlist via `ssrf.py`, size-capped, no cross-host redirects). No libtorrent/JS-sidecar adapter exists — `grep -rn "ShardPeer("` finds only in-process peers | L | none for one worker | (b) if the swarm is the pitch |
| 3 | Confidential tier on real hardware | **missing** | `app/ai/attestation.py:104` `_FailClosedVerifier` always raises `attestation_verifier_unavailable` (`:125`); `SimulatedVerifier` (`:73`) refuses when production | XL | SEV-SNP/TDX/NVIDIA verifiers + hardware | (c) |
| 4 | Verification is probabilistic, sampling at placement | **partial** | Sampler `app/ai/verification2.py:310`; gateway-mode shadow execution wired in `service.py`; SDK mode records `not_dispatched_sdk_mode` (`service.py:905`). Seeded HMAC sampling secret exists (`verification_sampling_secret()`), so the "fixed salt" wording in LIMITATIONS is stale. Still decided at placement, and compared by exact hash | M | tokenizer for scoring near-misses (gap 18) | (c) |
| 5 | In-process coordination state | **partial** | Redis implementations exist and are wired: `RedisRateLimiter` (`app/ai/service.py:149`, `ratelimit.py:150`), `RedisNonceStore` (`redis_cache.py:291`), Redis ticket claim (`redis_cache.py:261`), shared daily cap (`service.py:180+`). Two-instance tests exist (`tests/test_ai_two_instances.py`, `test_ai_two_instances_live.py`). **But**: with no Redis the limiter is `NoOpRateLimiter` — not even an in-memory limiter — and `TicketService.from_redis` silently falls back to in-process on any exception (`service.py:154-175`), and production does not refuse to boot without Redis | M | none | (a) no — single instance works; **(b) yes** |
| 6 | Admin surface shares the listener | **missing** | AI console router mounted on the same app: `app/main.py:939-941` | M | deployment change | (b) |
| 7 | No alerting rules | **missing** | No rules file; `grep -rln alert` over `backend/app/ai` finds only log strings. Audit rows exist and are queryable | M | metrics/log pipeline | (b) |
| 8 | No engine bundled; vLLM unverified; no model served | **partial** | `OllamaBackend`/`VLLMBackend` are HTTP clients (`app/ai/worker.py:158`, `:222`); `EchoBackend` (`:86`) refuses when `TCDN_AI_ALLOW_DEV_STUB_BACKEND=false` (`:94`). Ollama is exercised in CI; vLLM only against Ollama's wire shape. **No model manifest, no price row and no live-worker gate**: `Coordinator.list_models` (`app/ai/service.py:248`) returns every priced model from the store (`store.py:1141`, `:2242`), regardless of whether any worker serves it | M + GPU | GPU host, engine choice | **(a) yes** |
| 9 | SQL tested on real Postgres; multi-instance untested | **partial** | Postgres/Redis lanes in `.github/workflows/ci-fullstack.yml` (`ai-store` job); `tests/test_ai_postgres.py`, `test_ai_migrations.py`, `test_ai_schema_contract.py`; cross-instance behaviour now has `tests/test_ai_two_instances*.py` | S | gap 5 | (c) |
| 10 | Only the Python SDK exists | **missing** | `backend/tcdn_ai_sdk/` only; spec at `docs/tcdn-ai/SDK-PORT-SPEC.md` | L | none | (c) |
| 11 | Worker heartbeat/rotation not a daemon | **done** | `app/ai/supervision.py:40` `supervise` with capped backoff; wired at `scripts/ai_worker.py:248`; stale nodes are skipped in placement (`app/ai/scheduler.py:74` `unhealthy`) | — | — | — |
| 12 | Free-credit abuse: email yes, device/phone no | **partial** | Verified-email + per-account + per-IP + monthly budget in `app/ai/service.py:1582-1743` and `signup_policy.py`. A per-device cap exists but keys on a **client-supplied `X-Device-Id` header**, falling back to UA+language (`signup_policy.py:174-199`) — a farmer rotates the header to dodge that one cap; no phone verification anywhere (`grep phone` over `app/ai` is empty) | M | SMS provider for phone | (c) until credits matter |
| 13 | Seeder payouts stop short of issuance | **partial** | `verify_transfer_receipt` (`app/ai/payouts.py:69`), largest-remainder split, fraud controls, `pool:seeders` accrual all exist; **no ingest route and no statement export** — no caller outside tests | M | none | (c) for inference; blocks the host economy |
| 14 | Gateway mode exposes prompts to the coordinator | **by design** | `app/ai/routes_openai.py:1`; tier forced standard, `confidential` refused | — | SDK for E2E | (c) — but it is a product claim, not a bug |
| 15 | Gateway: chat completions only | **missing** | `app/ai/gateway.py:209,216,239,252` return `400 unsupported_parameter` for tools/JSON mode/logprobs/`n>1`; no embeddings route | M | engine support for logprobs | (c) unless the alpha needs tool calls |
| 16 | Streaming errors after first token are in-band | **done** (documented) | SSE `error` event; no receipt ⇒ no bill; hold expires and releases | — | — | — |
| 17 | Worker must be reachable; NAT/CGNAT cannot receive jobs | **missing** | Coordinator dials the worker (`app/ai/service.py:541`, `:712`); worker serves inbound `POST /v1/jobs` (`app/ai/worker.py:667`). No outbound/WebSocket/long-poll mode: `grep -rn "outbound\|websocket\|long_poll" app/ai` matches only `ssrf.py` prose. Design only in `docs/tcdn-ai/WORKER_NETWORKING.md` (row 3.4) | L | none | **(a) yes — most idle GPUs are behind NAT** |
| 18 | Token count is frames + `len//4`, not a tokenizer | **missing** | `app/ai/gateway.py:127` `max(1, len(text) // 4)`; frames counted from the stream. No tokenizer module ships (`tiktoken` absent from `requirements.txt`) | M | model choice (gap 8) | (c) — billing accuracy, capped by the lower-of rule |

### What that means

- **(a) invited alpha, one real completion:** blocked by **8** (nothing to serve)
  and **17** (no way to reach a NAT'd GPU). Everything else is either done or
  degradable: a single coordinator instance with Redis satisfies the rate-limit
  and replay guarantees (#5), and the origin peer covers weights (#2).
- **(b) public beta:** adds **5** (multi-instance limits are fail-open without
  Redis), **6** (admin surface), **7** (no alerting), **2** (real swarm), **17**.
- **Nothing in the alpha path needs** confidential hardware (#3), direct-to-VRAM
  (#1), the TS SDK (#10) or gateway parameter parity (#15).

---

## 2. Presign / share-link TOCTOU

**What the brief asks:** re-check ownership, share state and quota at issue time;
bind the URL to key + content type + length; short expiry; test concurrent
revoke/delete vs presign.

**What exists now** (verified, not assumed):

| Control | State | Where |
|---|---|---|
| Ownership re-check at presign | **partial** — the presign path reads the file row with `owner_id = $user` (see `app/routes/upload.py` presign handler) but the object key is composed from ids, and the row is not re-read between the check and the URL being returned | `backend/app/routes/upload.py` |
| Share-link quota atomicity | **done** | `app/routes/files.py:754-762` — one `UPDATE … WHERE … RETURNING`, loser gets 410 (this closed V-02) |
| URL bound to content type / length | **partial** — `Content-Type` is not part of the presigned signature (only the key is), so a presigned PUT accepts any type; length is bounded by the route's size cap, not by the signature | presign query construction |
| Expiry | **present** — a short TTL is configured; the exact value must be read before claiming "short" | `backend/app/routes/upload.py` presign TTL setting |

Concrete risk if the above holds: a **revoked share link** whose presigned URL was
already handed out keeps working until its TTL elapses, because the URL authorises
the storage key, not the share row — the revocation check exists at *issue* time
only. That is the TOCTOU this item is about.

## 3. Two controls scoped from code (V-15 and the checkout redirect)

**Paystack `authorization_url` — no host/scheme allowlist.** The checkout route
returns the provider's `authorization_url` to the browser for redirect
(`docs/tcdn-ai/FRONTEND_PLAN.md:74` describes the contract). Nothing validates
that the URL is `https://checkout.paystack.com/...` (or the account's configured
host) and not `http://` or an arbitrary host. Impact is limited — the URL comes
from a signed provider response, and an attacker who could rewrite it can already
rewrite the amount — but a redirect target taken from a third-party response and
handed to a browser is exactly the class the brief asks to close. Size **S**.

**Session token in an httpOnly cookie.** Today the token is in
`sessionStorage`/`localStorage` (14-day token), so any XSS reads it;
`docs/security/ASSESSMENT.md:796` already lists this as residual risk. Moving it
to an httpOnly + `Secure` + `SameSite` cookie requires CSRF protection on every
cookie-authenticated mutation while keeping the `Authorization` header path for
API clients and the SDK. That is a cross-cutting auth change across
`frontend/lib/auth.ts`, `frontend/proxy.ts`, `backend/app/auth.py` and every
mutation route. Size **L**, and it needs a browser-level test suite to be worth
anything. It is not a one-commit item.

## 4. Security findings in this tree

| Finding | Status | Evidence |
|---|---|---|
| V-01 admin dependency accepts CDN API keys | **fixed** | `require_admin_jwt` (`a427120`), tested `tests/test_admin_jwt_only.py` |
| V-02 share quota non-atomic | **fixed** | `app/routes/files.py` — one conditional `UPDATE … RETURNING` |
| V-03 client IP from a client-supplied XFF entry | **fixed** | `850b434`; hop-count resolver, tests `tests/test_proxy_hops.py` |
| V-04 dependencies not pinned/hashed | **fixed** | hash-locked lockfiles, `--require-hashes` everywhere (#73), drift gate in `backend-lint` |
| V-05 actions pinned by tag | **fixed** | `34a4a77`, `tests/test_workflow_pinning.py` |
| V-06 hook secret: constant-time / query string / fail-open | **partial** | constant-time done (`0dca920`); still `?secret=` (A-06); fail-closed in production (`live_internal.py`) |
| V-07 backup codes stored as an unsalted digest | **fixed** | `86e0287` — HKDF-keyed HMAC, legacy hashes verify and upgrade; a replayed TOTP step is refused |
| V-08 `_reject_public` refused on header presence | **fixed** | `85d6ba6`, completed in #72 — value-bound comparison; presence fallback only when no secret is set |
| V-09 unauthenticated analytics writes | **accepted** | display-only counters, bounds tested in `tests/test_analytics.py`; reopens if they ever price anything |
| V-10 `/auth/setup` self-promotion | **fixed** | token required (`a45e5f1`) + preview guard (`6fed27c`) |
| V-11 verify/reset secrets derived from the signing key | **fixed** | `ef6393b` — HKDF per-purpose keys (`app/keyderivation.py`) |
| V-12 in-process fallbacks | **open (info)** | now logged; see gap 5 |
| V-13 audit archives in `dist/` | **fixed** | `1d52f5d` — `dist/` ignored, no zip tracked |
| V-14 `minioadmin` default in compose | **fixed** | `cf2c79b` — `MINIO_ROOT_USER` required; the app-level default is still A-09 |
| V-15 session token in `localStorage`, no CSRF model | **open** | `frontend/lib/auth.ts`; `docs/security/ASSESSMENT.md` V-15; migration plan is the `security/session-cookie` PR |
| A-01/A-02/A-03/A-04/A-05/A-07/A-08 | **fixed** | see `docs/SECURITY_AUDIT_2026-11.md` fix column |
| A-06 hook secret in the query string | **mitigated** | access-log redaction (`app/log_redaction.py`); value still in URLs |
| A-09 `minioadmin` | **open** | needs a storage-enabled flag |
| A-10 `TRUSTED_PROXIES` unset | **closed by supersession** | `850b434` removed CIDR trust entirely |
| A-11 dev hooks unauthenticated | **accepted** | network isolation; production 503 |

---

## 5. Render blueprint and boot gates

Checked `render.yaml` and `render.staging.yaml` against every gate
`get_settings()` now enforces. **No service would crash-loop from the blueprints as
written.** Detail:

| Service | `APP_ENV` | `APP_URL` | `TRUSTED_PROXY_HOPS` | `MEDIAMTX_HOOK_SECRET` | `TRUSTED_HOSTS` |
|---|---|---|---|---|---|
| `torrentcdn-backend` (web) | ✅ | ✅ | ✅ `2` | ✅ `generateValue` | ✅ |
| `torrentcdn-staging-ai` (web) | ✅ | ✅ | ✅ `2` | ✅ `generateValue` | ✅ |
| `torrentcdn-keepalive` (cron) | n/a | n/a | n/a | n/a | n/a |
| `torrentcdn-redis`, `torrentcdn-staging-{db,redis}` | n/a — no application code runs | | | | |

The cron runs `backend/scripts/keepalive_pinger.py`, which imports only the standard
library and never `app.config`, so the boot gates cannot affect it.

**Previews.** `render.yaml` omits `previews.generation`; Render's documented default when the
field is absent is that preview environments are **disabled** for the Blueprint, and the
service-level `previews.generation` is omitted too, so no PR previews are created either.
Nothing exists today that could inherit production secrets. If previews are ever enabled,
`sync: false` values are not copied into them by design, and the `IS_PULL_REQUEST` guards in
`app/config.py` refuse `/auth/setup` and live Paystack keys regardless.

**What could still crash-loop after merge — dashboard state, not the files:**

1. A service whose dashboard `APP_URL` is the dead `https://torrentcdn.com`: *corrected in
   process with a warning*, not fatal, but the links it emits stay wrong until fixed.
2. A service with `APP_ENV` unset (created outside the blueprint): becomes production and
   then needs the five variables above — a missing one is a boot failure.
3. A service with `ADMIN_SETUP_ENABLED=true` and no token: refused (pre-existing gate).
4. A dashboard `TRUSTED_HOSTS` that overrides the blueprint with `""` or `*`: the empty
   value is refused; `*` is accepted by the middleware and is a finding, not a boot failure.
5. Staging keeps `APP_ENV=production` on purpose (code-path parity); the new `staging` value
   is available and equally strict if that changes.

The operator steps for all five are in `docs/SECURITY_AUDIT_2026-11.md` §"Post-merge
operations checklist".

## 6. Track map

| Track | Focus | Gate to start |
|---|---|---|
| **A** | Finish the security branch (PR #71) | this document |
| **B** | Invited alpha: one real model, end to end | A merged; a GPU host; Redis in staging |
| **C** | Host economy | B (a working worker exists to pay) |
| **D** | Product completeness | B (a completion to build a product around) |
| **E** | Design only | nothing — no code |

Within B, the order that reaches a completion fastest is **B1 (Redis fail-closed)
→ B3 (supervision, already done) → B4 (engine + one model) → B5 (tokenizer) →
B2 (NAT worker) → B6 (end-to-end)**. B2 is the highest product value (most idle
GPUs are behind NAT) but it is not required to prove a completion on one
public worker, so it does not block the first milestone; B4 and a reachable host
do.

**Not claimed anywhere in this document:** that the platform is secure, that any
gap is "solved" by documentation, or that a CI green run proves runtime
behaviour. Everything marked done reflects a test I found or a line I read; the
parts that need a GPU, a live Paystack account or a dashboard are marked as such
and left to the manual steps in the track reports.
