# B1 — Redis-backed coordinator state: rate limits, ticket replay, attestation nonces

Design note. **No code in this document's PR.** It is the plan for the first
Track B PR and it is written against what is in the tree today, not against a
wishlist: half of this already exists and is tested, and the note marks exactly
which half.

## 1. What exists today (read from the source)

| Mechanism | Class | Key | TTL | Failure behaviour |
|---|---|---|---|---|
| Ticket replay | `ai/redis_cache.py: RedisReplayCache` | `tcdn-ai:ticket:replay:{jti}` | `SET NX EX` for the ticket's remaining life | **fail closed** — a Redis error is reported as a replay (`ReplayError`), so no ticket is spent twice |
| Attestation nonce | `ai/redis_cache.py: RedisNonceStore` | `tcdn-ai:nonce:{nonce}` | 300 s (`NONCE_TTL_SECONDS`) | issue degrades with a warning; **consume fails closed** (`AttestationError`), GETDEL or a Lua `_GETDEL_LUA` where the server is older |
| Placement/abuse rate limit | `ai/ratelimit.py: RedisRateLimiter` | `tcdn-ai:ratelimit:{key}:{window}` | 60 s fixed window | **fail open** — `note_redis_failure()` then allow the request |
| Verification dispatch cap | `ai/service.py: _claim_verification_slot` | `tcdn:ai:verification:dispatches:{day}` | 2 days | falls back to the **per-process** counter |
| Shared visibility | `RedisTransportPark` / `setifempty` | `tcdn-ai:setifempty:{key}` | — | returns `False`, caller uses the DB |
| HTTP-surface limiters | `ai/routes.py: _limiters` → `TokenBucketLimiter` | none | — | **entirely in-process** |

Two-instance coverage already exists and I am not proposing to rewrite it:
`tests/test_ai_two_instances.py` (both instances over one shared in-memory fake:
nonce minted by A consumed by B, ticket claimed by A rejected by B, one rate
window counted by A and B, idempotency key reserved by A, the daily verification
budget) and `tests/test_ai_two_instances_live.py` (the same five against a real
server on database 15, which is where the `got Future attached to a different
loop` bug was found — without it the fail-closed branch turned every ticket into
a replay whenever Redis was configured). The live file skips without
`TEST_REDIS_URL`/`REDIS_URL`; the flag-on job in `ci-fullstack.yml` sets
`REDIS_URL` and runs `tests/test_ai_*.py`, so **it does run in CI**.

`docs/security/ASSESSMENT.md` V-12 is the Info finding over exactly these
in-process fallbacks, and it asks for one thing this note must deliver: a
readiness flag that says whether shared state is actually in use.

## 2. The five decisions

### D1. Rate limits: degrade, do not allow-all — and do not 429 everyone

`RedisRateLimiter`'s fail-open is defensible only while the limit is a nicety. It
is not: `Coordinator` uses it to cap per-account placement attempts, and the
routes use a process-local bucket. The three candidates:

| Option | Redis down | Verdict |
|---|---|---|
| Fail open (today) | unlimited per-key traffic on N instances, at the moment an incident makes abuse likely | **reject** |
| Fail closed (429 all) | one Redis blip is a total AI outage — an availability failure traded for a rate-limit guarantee nobody asked for | reject |
| **Degrade to the per-instance bucket** | each instance enforces the limit locally, so the effective bound is `N × cap`; Redis recovery restores the shared bound on the next window | **accept** |

Justification, stated as the trade it is: rate limits here are anti-abuse and
anti-cost, not the authorisation of money movement — balances, holds, refunds and
the payout ledger are the money controls and they are untouched by this. A Redis
outage must not become a billing incident, and a degraded bound of `N × cap` on a
Render deployment that runs **one** coordinator instance is today's real bound
anyway. What changes is that the degradation is visible: `note_redis_failure()`
already writes `ai.redis_unavailable` audit rows on recovery via
`flush_redis_failures`, and D5 adds the readiness flag.

**The spend cap is the exception and it fails closed.** `_claim_verification_slot`
guards `verification_daily_cap`, a money cap, not a rate. If Redis cannot count,
the fallback must be "no more verification dispatches until it can", not "N
independent caps". That is a behaviour change from today and it belongs in the
PR's own test.

### D2. One namespace

The verification key is `tcdn:ai:verification:dispatches:{day}` while everything
else is `tcdn-ai:…`. Same Redis, two prefixes, and the drift is exactly how a
`KEYS tcdn-ai:*` audit misses the cap. Rename to
`tcdn-ai:verification:dispatches:{day}` **with a one-release dual read**
(check both, write the new one) so a deploy mid-day does not reset the cap and
double-spend the budget. Delete the old name in the next release.

### D3. INCR then EXPIRE is two round trips

`_claim_verification_slot` and `RedisRateLimiter` both do `INCR` then `EXPIRE`.
If the process dies between them the key has no TTL and the window never resets —
permanently, since nothing sweeps. Move both to one script:
`INCR k; if TTL k < 0 then EXPIRE k w end`, returning the counter. Same for the
rate limiter's `EXPIRE` on first hit. Considered and rejected: a sliding window
(sorted set) — more precise, but it changes the observed limit and needs a
second key per subject; the fixed window is already documented in
`docs/tcdn-ai/LIMITATIONS.md`-style notes and the imprecision is bounded by one
window at the boundary.

### D4. The HTTP surface has no shared limiter at all

`ai/routes.py` builds `TokenBucketLimiter`s at import, per process. On one
instance that is fine and it is what ships. On two it is a 2× limit. This PR
routes those limiters through the same factory the coordinator uses:
`build_rate_limiter(redis_client, key, cap, window)`, which returns
`RedisRateLimiter` when a client exists and `TokenBucketLimiter` otherwise. The
factory is the only place that decides, so there is one answer to "what happens
without Redis" in the codebase instead of two.

### D5. Readiness, not a slogan

`/api/ai/v1/status` (and the console view) gain
`shared_state: {"redis": true|false, "nonce_store": ..., "replay_cache": ...}`
computed from whether a client was constructed, plus
`redis_failures: {...}` from the existing `redis_failure_counts`. This is V-12's
ask. It is a *report*, not an enforcement: it does not prevent a two-instance
deploy without Redis, because there is no way for the app to know how many
instances exist. Documented as such, with the operational rule in
`docs/tcdn-ai/RUNBOOK.md`: shared state required before scaling past one.

## 3. Interfaces (what the PR adds or changes)

```python
# ai/redis_cache.py — unchanged public shapes, one new helper
class RedisReplayCache:          # claim(jti, expires_at) -> bool, fail closed
class RedisNonceStore:           # issue(nonce, node_id) -> bool, consume(nonce) -> str | None

# ai/ratelimit.py — new
def build_rate_limiter(redis_client, *, key, capacity, window_seconds) -> RateLimiter
class DegradingRateLimiter:      # wraps RedisRateLimiter + a local bucket;
    async def acquire(self, subject) -> bool
    # on Redis error: note_redis_failure(...), then the local bucket decides

# ai/service.py — new
async def _claim_verification_slot(now) -> bool   # now fails CLOSED without Redis
def shared_state(self) -> dict[str, bool]         # for /status
```

Key names, TTLs and atomicity after the PR:

| Key | Op | TTL |
|---|---|---|
| `tcdn-ai:ticket:replay:{jti}` | `SET NX EX` | ticket's remaining lifetime, floor 1 s |
| `tcdn-ai:nonce:{nonce}` | `SET NX EX` / `GETDEL` (Lua fallback) | 300 s |
| `tcdn-ai:ratelimit:{key}:{window}` | Lua `INCR`+`EXPIRE` | window + 1 s |
| `tcdn-ai:verification:dispatches:{day}` | Lua `INCR`+`EXPIRE`, dual-read old name | 2 days |
| `tcdn-ai:setifempty:{key}` | `SET NX` | caller's |

## 4. Failure behaviour table (the contract the tests pin)

| Event | Replay | Nonce consume | Nonce issue | Rate limit | Spend cap |
|---|---|---|---|---|---|
| Redis absent at boot | tickets unverifiable → **dispatch refused** (existing behaviour: fail closed) | attestation refused | warning, in-process | local bucket | **refused** (new) |
| Redis drops mid-request | **refused** (a Redis error is a replay) | **refused** | warning | local bucket + audit on recovery | **refused** |
| Redis returns | normal on next call; `flush_redis_failures` writes the `ai.redis_unavailable` rows | normal | normal | shared window resumes next window | normal |

The replay-cache fail-closed is deliberately harsh and stays that way: a ticket
that cannot be proven unspent must not be spent. The cost is that a Redis outage
stops new dispatches — an availability hit that is visible in `/status` rather
than a correctness hole that is not.

## 5. Two-instance test plan

Existing and staying green (no change needed, listed so the PR is judged against
them): `test_ai_two_instances.py` (fake, 5 cross-instance assertions) and
`test_ai_two_instances_live.py` (real Redis, database 15).

New in this PR:

1. **`test_ai_ratelimit_degrade.py`** — a limiter whose Redis raises: `cap=3`,
   4th acquire on the same instance is refused, and a *second* instance with its
   own local bucket is refused on its own 4th (proves `N × cap`, not unlimited).
   Then Redis recovers and the shared window is enforced again. Also asserts one
   audit entry, not one per request (no log flood).
2. **`test_ai_verification_cap_fail_closed.py`** — Redis raises on `INCR`: no
   dispatch is claimed, and the in-process counter is **not** used. This is the
   test that fails against today's code, so it is written first.
3. **`test_ai_redis_atomic_script.py`** — the Lua path: `INCR` then a killed
   connection (monkeypatched `expire` raising) must still leave a TTL on the key.
   Against the current two-call code this leaves `TTL == -1`, which is the bug.
4. **`test_ai_two_instance_keyspace.py`** — after a full two-instance run, every
   key the coordinator wrote starts with `tcdn-ai:` (a `SCAN` on database 15 in
   the live lane; a fake-Redis key-list assertion in the fast lane). Catches D2
   regressions and future key drift.
5. **Real-Redis additions to the live lane**, same file: the degrade test and the
   fail-closed cap test repeated against a real server, because the fake does not
   reproduce `redis.asyncio` error types (this is exactly how the loop-affinity
   bug was found).

Not planned: a two-*process* test (two uvicorn workers behind a round-robin).
It needs a supervisor, a port allocator and a load generator to assert what the
two-object test already asserts, and the only new information would be HTTP-level
races that the ASGI transport cannot produce either. Recorded here as a gap with
that reason, not as "covered".

## 6. Files this touches, and the overlap

| File | Change | Also touched by |
|---|---|---|
| `backend/app/ai/ratelimit.py` | `build_rate_limiter`, `DegradingRateLimiter`, Lua `INCR` | — |
| `backend/app/ai/redis_cache.py` | key rename helper, Lua `INCR`, no public shape change | — |
| `backend/app/ai/service.py` | fail-closed spend cap, `shared_state()`, limiter factory | **#71** (same file, different functions) |
| `backend/app/ai/routes.py` | limiters through the factory, `/status` fields | — |
| `backend/app/ai/config.py` | window/limit settings if they move out of constants | — |
| `docs/security/ASSESSMENT.md` | V-12 status (partially mitigated) | **#72** (same file, different sections), **#73** (stacked on #72) |
| `docs/tcdn-ai/RUNBOOK.md` | shared-state operational rule | **#71** (same file) |
| `backend/tests/test_ai_ratelimit*.py`, `test_ai_verification_cap*.py`, `test_ai_redis*.py`, `test_ai_two_instances*.py` | new/updated | **#71** touches `tests/` |

Merge order implication: `service.py` is the one hot file — #71 must land first,
and this PR branches off the post-#71 main and rebases if B2 or B3 also touch it
(they do; B2 and B3 are queued behind this one for that reason).

## 7. Scope split (settled 2026-11-15)

The hardcoded `relay_reachable: True` / `queue_depth: 0` in
`scripts/ai_worker.py` ships as its **own small PR** with the failing test first
(a worker whose relay is unreachable must report `healthy=false` and be skipped
by placement). It is a worker-payload bug with a placement consequence; it does
not need a Redis schema change to fix.

**D2 (one namespace) and D3 (atomic `INCR`+`EXPIRE`) land here, in B1**, not in
that PR. B1 is what changes the key schema, and it already carries the
`redis_cache.py` / `ratelimit.py` surface and the two-instance harness; splitting
a cross-key rename into a worker-payload PR would need two unrelated test lanes
changed for one change. Ordering inside B1: D2 with its dual-read window first
(it touches live keys), then D3, then D1/D4/D5.

## 8. Things I could not verify from the repo

- **Whether Render runs one instance or more.** Nothing in `render.yaml` sets a
  replica count, and the dashboard is the source of truth. Every `N × cap`
  argument above depends on `N`, so the answer changes the risk, not the design.
- **The real Redis version in production.** `GETDEL` needs 6.2+; the Lua fallback
  exists for older servers but I cannot see which version the managed instance
  runs. Staging's `/status` should print it before this ships.
- **Whether anything outside `app/ai` reads the `tcdn:` prefix.** I only checked
  `app/ai/**` and `app/**` for the literal; a Redis-side dashboard or an external
  scraper is not visible from here.
