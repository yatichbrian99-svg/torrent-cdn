# Trust map — who is trusted to assert what

Built by reading the code path for each claim, not from existing docs. Where a
claim below is a *conclusion from code*, the file:line is given; where it is an
*assumption about the deployment*, it says so and is marked `[deployment]`.

## 1. Components and borders

```
                     ┌─────────────────────────── untrusted ───────────────────────────┐
 viewer / embed ────► │ browser (any origin, any script, any header)                   │
 owner / attacker ──► │ curl / SDK / tcdn_ API key / forged JWT                        │
 worker operator ───► │ TCDN-AI worker process (holds its own Ed25519 key)             │
 payer (Paystack) ──► │ webhook body + HMAC header                                     │
                     └────────────────────────────────────────────────────────────────┘
        │                                   │                                   │
        ▼                                   ▼                                   ▼
  Vercel edge (frontend/middleware.ts,   Render origin                     MediaMTX
  frontend/proxy.ts, app/api/*)          (backend/app/main.py)             (live ingest)
        │                                   │                                   │
        └──────── x-edge-proxy-auth ────────┤◄──── X-Hook-Secret / ?secret= ────┘
                                            │
             ┌──────────────┬───────────────┼──────────────┬────────────────┐
             ▼              ▼               ▼              ▼                ▼
         PostgreSQL      Redis          R2 / MinIO     Paystack          Resend
         (Supabase)      (cache,        (object        (payouts,         (email)
                          rate limits,   storage +
                          blocklists)    direct URLs)
```

## 2. What each border is allowed to assert

| Border | Claim the next hop relies on | Where it is enforced | Verdict |
|---|---|---|---|
| Browser → backend | "this request is the user in the Bearer token" | `auth.get_current_user_id` (`app/auth.py:345`) | **holds** — signature, `exp`/`sub`/`iat` required, lifetime cap, `mfa_pending` rejected, DB `security_stamp` + Redis `pw_change` + `jti` blocklist |
| Browser → backend (API key) | "this request is the account that owns `tcdn_…`" | `auth._resolve_api_key_user` (HMAC-peppered lookup) | holds for tenancy; **a key is accepted anywhere `get_current_user_id` is used**, including `/auth/setup` (see R-06) |
| Vercel edge → backend | "the real client IP is X; this request came through our proxy" | `security.get_client_ip` + `TRUSTED_PROXY_HOPS` | holds **when hops ≥ 1**; with `TRUSTED_PROXY_HOPS=0` [deployment: Render] the header is ignored entirely and the peer address is used — safe but it means per-IP limits key on the edge's egress IP |
| Vercel edge → backend | "the user is authenticated" (`x-edge-proxy-auth`) | `frontend/proxy.ts` injects it only when `EDGE_PROXY_AUTH` is set; backend does not consume it for authz | holds — it is a signal, not an authz decision |
| MediaMTX → backend | "this hook is from our MediaMTX" | `live_internal._verify_hook_secret` (constant-time) + `MEDIAMTX_HOOK_ALLOWED_IPS` | holds in production (fails closed with 503 without the secret) |
| Paystack → backend | "this payment succeeded" | HMAC-SHA512 over the raw body, constant-time compare | signature **holds**; the *content* is only partly re-verified: AI credits check amount+currency, CDN plans trust `metadata.plan` (R-10) |
| Worker → coordinator | "this completion produced N tokens and this output" | Ed25519 receipt, bound to job/node/account/model/manifest | holds for authenticity; **not** for magnitude in direct (non-gateway) mode — no independent count exists, so `input_tokens` is trusted up to the placement hold (R-08) |
| Backend → R2/MinIO | "the object at this URL is safe to serve" | none at read time — the URL is public | **two findings**: any file UUID resolves through `/files/public/{id}` regardless of share state (R-01), and the URL embeds the owner UUID |
| Backend → Redis | "rate-limit and revocation state is shared and durable" | `redis_cache.py`, `ratelimit.py` | holds when Redis is reachable; in-process fallbacks are per-worker and silently degrade (V-12, unchanged) |
| Backend → PostgreSQL | "the row I read is the row I enforce" | asyncpg, parameterised SQL throughout | holds — no string-built SQL found (semgrep + manual read) |

## 3. Identity and authority model

| Principal | Credential | Lifetime | Revocable | Notes |
|---|---|---|---|---|
| User (browser) | HS256 JWT (`sub`, `iat`, `exp`, `jti`) | short | yes — `security_stamp`, `pw_change`, `jti` blocklist | `localStorage` (known V-15); `get_current_user_id_jwt_only` used by admin routes only |
| User (programmatic) | `tcdn_` API key, HMAC-peppered at rest | until rotated | yes — delete/reissue | shown once; also passed in a JSON body by `POST /api/live/token` |
| Admin | JWT **whose `is_admin` is re-read from the DB per request** | as JWT | yes | `A-04` fix verified: no admin route accepts an API key |
| AI inference | AI API key + scopes (`inference`/`worker`) | until revoked | yes | scope check in `Coordinator.require_scope` |
| AI worker | node Ed25519 key, registered with a `worker`-scoped key | long | node suspension | node is bound to the registering account |
| Share recipient | 32-char `token_urlsafe(24)`, stored hashed | expiring/revocable/capped | yes | password option; atomic download claim |
| Live viewer | playback token, channel-bound, 600 s | short | expiry only | minted by `POST /api/live/token` (API key in body) or owner |
| MediaMTX | shared hook secret | operator-managed | restart | query-string form still required by MediaMTX 1.11 (A-06, partial) |
| Payment provider | HMAC-SHA512 shared secret | operator-managed | rotate | no replay window beyond Redis idempotency |

## 4. Attacker goals and verdicts

Each goal is stated as "the attacker wants X"; the verdict is what the code
actually allows. `CONFIRMED` = proved by reading the path (and, where marked,
by a test in `backend/tests/security_review/`).

| # | Goal | Verdict | Where |
|---|---|---|---|
| G1 | Read another tenant's **private** file | **Allowed if the UUID is known** — `/files/public/{id}` has no visibility predicate and returns the direct R2 URL | R-01, CONFIRMED |
| G2 | Keep access after the owner revokes/expires a share link | **Allowed** — revocation only affects `share_links`, not `/files/public/{id}` | R-01, CONFIRMED |
| G3 | Download a share link past its cap / without its password | **Blocked** — atomic claim, constant-time password check, 410 on revoked/expired | strong control |
| G4 | Take over another account's live channel | **Blocked** — every channel route filters `owner_id` | strong control |
| G5 | Become a CDN admin | **Blocked** except through the documented setup window, which also accepts an API key (R-06) | R-06, LIKELY |
| G6 | Steal/forge a session token | **Blocked** — no `alg` confusion (explicit `algorithms`), `sub`/`iat` required, revocation enforced | strong control |
| G7 | Replay a webhook to mint credits or plans | Signature holds; AI credits are amount-checked and Redis-idempotent; CDN plan path trusts `metadata.plan` and its idempotency is Redis-only | R-10, HYPOTHESIS |
| G8 | Get paid for tokens never delivered | **Partly allowed** — direct-mode placements have no independent token count; the loss is capped at the placement hold | R-08, LIKELY |
| G9 | Mint AI credits without paying | **Allowed on any non-production deployment with `TCDN_AI_FAKE_CHECKOUT=1`** — the reference is never checked against a server record | R-03, CONFIRMED (test) |
| G10 | Falsify a file's delivery metrics | **Allowed** — unauthenticated beacon writes bounded counters | R-04, CONFIRMED (test); prior V-09 |
| G11 | Enumerate valid file ids | **Rate-limited** (120/min + 404 tracker) but not blocked; UUID space makes guessing impractical | R-01 note |
| G12 | Reach internal services / cloud metadata via import-by-URL | **Blocked** — one SSRF classifier, pinned transport, per-hop revalidation, transitional prefixes refused | strong control (A-01 fix verified) |
| G13 | Exhaust the origin's CPU with unauthenticated requests | **Partly allowed** — `/auth/*` is exempt from the global limiter and `login` is keyed per IP+email, so bcrypt cost is unbounded per IP | R-02, CONFIRMED (code) |
| G14 | Break out of the container / read secrets from the repo or history | **Blocked** — non-root images, no secret material in the tree or in `git log --all -p` | strong control |
| G15 | Abuse CI to run code with repository tokens | **Blocked** — no `pull_request_target`, all actions SHA-pinned, `contents: read` | strong control (A-08 verified) |

## 5. Deployment assumptions this review depends on

These come from the production/staging boot warnings recorded in
`app/config.py` during the review (`APP_ENV=production` with the deployed env):

1. `REDIS_URL` unset → every Redis-backed control (rate limits, share-token
   replay cache, `pw_change` fast path, AI replay cache) falls back to
   per-process state, and the authoritative DB `security_stamp` path carries
   revocation alone. Recorded as V-12; still true.
2. `TRUSTED_PROXY_HOPS` unset (0) → `X-Forwarded-For` is ignored, so per-IP
   limits key on the peer address. Safe against header forgery, but it means
   every client behind the Vercel proxy shares one bucket.
3. `EDGE_PROXY_AUTH` unset → the `x-edge-proxy-auth` header is not sent by the
   frontend, and the backend does not require it. No control depends on it.

If any of these changes, the affected verdicts above must be re-derived; none
of them is a finding on its own.
