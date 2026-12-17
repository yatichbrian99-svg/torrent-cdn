# TCDN-AI review guide

For a human reviewer of `fix/tcdn-ai-phase-a` (PR #89, draft). Read the slices
in order. `docs/tcdn-ai/MERGE_SLICES.md` has the commit ranges and diff stats;
this file says **what to read first**, **which functions are security-critical**,
and **which invariant each one must keep**.

Line budget: this file is kept under 300 lines on purpose.

---

## S1 — guardrails and counting

Read first (in this order):

1. `backend/app/ai/mount.py` — the single decision that mounts the AI surface.
2. `backend/app/ai/redis_cache.py` — where ephemeral state falls back in memory
   and how loudly.
3. `backend/app/ai/nonce_store.py` — single-use nonces.
4. `backend/app/ai/tokenizer_profiles.py` — canonical tokenizer lookup.

Security-critical functions:

| Function | Invariant |
|---|---|
| `mount_decision()` | One function decides every surface; flag off ⇒ no routes, no DDL. Two environments cannot disagree. |
| `RedisCache.get/set` | A missing Redis never silently becomes a per-process store in production; the fallback is logged and gated. |
| `NonceStore.consume()` | A nonce is consumed exactly once, atomically; a replay is refused, never counted. |
| `resolve_profile()` | A model without a verified tokenizer profile is not counted (and not billed from the shadow path). |

Invariants to check: no AI import runs at module import time with the flag off;
every fallback has a log line naming the consequence; nonce keys carry TTLs.

## S2 — dispatch and tokenizer truth

Read first: `service.py` (`dispatched_at`), `worker.py` (EOS delta),
`scheduler.py` (transport filter), `store.py` (shadow columns).

| Function | Invariant |
|---|---|
| `mark_dispatched()` | Dispatch is a recorded fact; no later code infers it from a receipt. |
| `WorkerAgent._compute_delta()` | The output delta is the engine's EOS behaviour, not our arithmetic. |
| `select_worker()` | Transport is a filter applied **before** scoring or holding money. |
| `record_shadow_count()` | A shadow deviation is recorded only when both bars are cleared; it never changes the bill. |

Invariants: a job's bill never depends on shadow counting; a push-only fleet is
never selected for a pull-only client and vice versa.

## S3 — the pull channel (the largest slice)

Read first:

1. `backend/app/ai/pull.py` — keys, park, claim, start, fail.
2. `backend/app/ai/pull_frames.py` — sealing, AEAD, sequence, caps.
3. `backend/app/ai/pull_worker.py` — worker loop, backoff, SSRF rules.
4. `backend/app/ai/routes.py` — pull router and its auth.
5. `backend/app/ai/routes_openai.py` — gateway consumer.

| Function | Invariant |
|---|---|
| `PullStore.open_park()` | A park is a single-use wakeup; a replaced park is never dispatched to. |
| `PullStore.claim()` | One claim per park; the claim id is random and bound to the job. |
| `authorize_pull()` / `_verified_pull_claim()` | Every start/fail/frames call carries a signature over **its own domain**, node id and job id; replay is refused. |
| `reserve_park()` / `release_park_reservation()` (C7) | One parked worker holds at most one job reservation at a time (SET NX naming the exact park); the slot is released on delivery and on every terminal path. |
| `seal_frame()` / `open_frame()` | AEAD binds job id, node id, sequence and kind; a replayed or out-of-order frame is refused; the FINAL frame is unforgeable. |
| `PullWorker._loop()` | Coordinator responses are capped; a redirect to a non-loopback/internal host is refused; every wait has a timeout. |
| `gateway.open()/events()` | The client's plaintext never leaves the gateway; a job is settled once, from the worker receipt plus the gateway measurement. |

Key names (any user-controlled text here is a bug):
`ai:pull:park:{node}`, `ai:pull:claim:{job}`, `ai:pull:start:{job}`,
`ai:pull:reserve:{node}`, `ai:pull:place:{job}`, `ai:pull:frames:{job}`,
`ai:pull:ticket:{job}`.

Invariants to check: no model name, prompt, header or account string is ever
interpolated into a key or SQL text (only UUIDs/hex ids and validated model ids);
every key has a TTL; a Redis loss is `pull_store_unavailable`, never a silent
in-memory park.

## S4 — operations, CI and evidence

Read first: `backend/scripts/ci_local.sh`, `backend/scripts/secret_scan.sh`,
`backend/scripts/pull_soak.py`, `.github/workflows/`.

| Function | Invariant |
|---|---|
| `ci_local.sh` | The local gate runs the same steps as CI, and a skipped step says so. |
| `secret_scan.sh --all-refs` | Every blob reachable from every branch, not just the tip. |
| `pull_soak.py` | Every reported number comes from the run; a missing sample is reported as missing, not as zero. |
| `ledger_invariants.py` | The whole ledger, not one job. |

Invariants: no workflow step can pass while doing nothing; soak output is
machine-readable and pasted into the report.

## S5 — verification and the C7 reservations

Read first: `verification.py`, `verification2.py`, `service.py`
(`_schedule_verification`, `record_verification`, `_place`, `claim_pull_job`).

| Function | Invariant |
|---|---|
| `_schedule_verification()` | A sampled job runs on a node with a different **node id and owner**; the second execution is paid from the platform's margin, never the customer's hold. |
| `record_verification()` | A two-way disagreement is inconclusive and penalises nobody; a third execution decides, and only then is a node penalised/suspended. |
| `resolve_executions()` | Exact hash equality; a majority with ≥ 2 matching executions identifies the faulty set. |
| `_place()` | A hold is created only after a park reservation exists; shedding happens before any money moves. |
| `claim_pull_job()` | A claim requires the matching reservation; a miss is audited with a reason and never strikes the worker. |

Invariants: billing only from settled receipts; verification never charges the
customer twice; an honest node never accumulates strikes from coordinator races
(C7/B3); seeded requests stay unsampled until measured (C7/C2).

---

## Cross-cutting review checklist

1. **Money**: every path that credits/debits goes through `ledger.py`; check
   `release_hold` on every terminal branch (abandon, fail, expire, settle).
2. **Auth**: pull uses node identity keys, gateway uses API keys, admin uses JWT
   + admin flag. No route accepts a union of them.
3. **Crypto**: signatures use domain-separated payloads; AEAD binds the job; no
   key is logged, and `secret_scan --all-refs` is clean.
4. **Redis**: keys are namespaced and TTL'd; the connection budget is checked at
   boot; no user text in keys.
5. **Failure**: every new failure has a stable code (`pull_handoff_failed`,
   `pull_capacity`, `pull_store_unavailable`, `no_eligible_worker`,
   `unsupported_parameter`) and appears in `docs/tcdn-ai/API.md`.

## What NOT to review as new behaviour

* No lease/requeue protocol: a claimed pull job is at-most-once.
* No confidential tier on pull; gateway is standard tier only.
* Billing arithmetic and pricing tables are unchanged.
* `render.yaml` is unchanged; `ENABLE_TCDN_AI` is not set in production.
