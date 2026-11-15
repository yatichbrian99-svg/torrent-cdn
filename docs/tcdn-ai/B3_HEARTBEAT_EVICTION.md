# B3 — Heartbeat daemon and node eviction: design note

Design note. **No code in this document's PR.** Third in Track B, after B1
(shared state) and B2 (pull transport), and it inherits both.

## 1. What exists today

**Worker side** — `scripts/ai_worker.py`, `_heartbeat_loop` (line 103): every 30 s
it POSTs a signed envelope to `/api/ai/v1/nodes/heartbeat`, and a failed beat
**re-raises** so `supervise` (`ai/supervision.py`) restarts it with capped
exponential backoff. That part is right: a node whose beats stopped used to keep
printing to stderr while the coordinator quietly dropped it from placement, which
looked exactly like an idle node.

**Coordinator side** — `routes.py: heartbeat` → `service.py: heartbeat` →
`store.update_node_heartbeat(node_id, load=…, healthy=payload.relay_reachable,
at=now)`; liveness is a filter (`HEARTBEAT_TIMEOUT_SECONDS = 120`) applied when
candidates are listed, and `/status` computes presence from the same age.

Three defects, all visible in the source:

1. **`healthy` is a lie.** `ai_worker.py` sends `"relay_reachable": True`
   hardcoded, and the coordinator stores `healthy=payload.relay_reachable`. Every
   node that beats at all is therefore healthy, and the field can never be false.
2. **The payload lies too.** `queue_depth: 0`, `free_vram_gb: 0`,
   `loaded_models: sorted(agent.config.models)` — the first two are placeholders,
   so any future scheduler that reads them reads fiction.
3. **Nothing is ever evicted.** There is no retirement, no offline transition, no
   audit row when a node disappears. A node that never comes back stays in the
   table and in the console forever, and its row is what billing and reputation
   history hang off, so deleting it would lose evidence — but keeping it
   indistinguishable from a live node is worse.

## 2. The daemon (worker side)

- **Scheduling:** compute the next deadline from a monotonic clock
  (`next += interval`) instead of `sleep(interval)` after the request, so a slow
  beat does not accumulate drift. Interval 30 s default, ±10 % jitter so a fleet
  started together does not beat together.
- **Timeout:** 10 s per request (today 20 s, which is ⅔ of the interval — one slow
  beat eats the next).
- **Payload honesty:** `queue_depth` = the worker's real in-flight count,
  `loaded_models` from config, `free_vram_gb` only when it can be read, otherwise
  omitted rather than zero (0 reads as "no VRAM free", which is a different fact).
- **`relay_reachable` is replaced by `transport` + `parked`.** Once B2 exists, the
  question "can the coordinator reach this node" is answered by whether it holds a
  live park, not by a boolean the worker asserts about itself. In the push era the
  field was a proxy for reachability the worker could not actually observe; a
  node cannot tell you whether *you* can dial it.
- **Failures:** keep the re-raise + supervisor restart, add a consecutive-failure
  counter and a single structured log line per state change rather than one per
  attempt. On 401/403 (revoked key) stop retrying and exit non-zero: a revoked key
  will never start working, and an infinite backoff loop hides the real cause.
- **The daemon must not die on shutdown:** cancellation propagates, the loop
  returns, the supervisor does not restart a factory that returned on purpose
  (`test_ai_supervision.py` already pins this).

## 3. Presence, as a derived state rather than a stored boolean

Age of `last_heartbeat` is the only input. Derived at read time, never trusted
from the payload:

| Age | State | Placement |
|---|---|---|
| ≤ 90 s | `present` | eligible |
| 90–120 s | `lagging` | eligible, but the console shows it (a node on the edge of the gate is the one an operator wants to see before it fails) |
| > 120 s | `absent` | excluded — this is today's `HEARTBEAT_TIMEOUT_SECONDS` filter, kept |

The 120 s gate stays exactly where it is. What is new is a **transition record**:
`node.offline` / `node.online` audit rows written once per transition, not once
per sweep, using a stored `presence` value on the node row (memory + Postgres
`store.py`). Stored rather than Redis-held because correctness must not depend on
Redis here — B1 already fails closed where it must, and presence is exactly the
kind of state that should survive a cache flush. Redis is used only to debounce
the sweep across instances (B1's `setifempty`, TTL 60 s, key
`tcdn-ai:presence-swept:{node_id}`) so two instances do not write two transitions
for one event.

## 4. Eviction

- **Trigger:** `absent` continuously for `NODE_EVICTION_SECONDS` (default
  604 800 = 7 days). Configurable, and deliberately long: a volunteer's GPU is
  off for a week over a holiday, and evicting them is a support ticket.
- **Two stages, because the decision asked for both an automatic 7-day eviction
  and an admin-triggered retirement with an audit row.** Stage 1, the sweep, sets
  `presence='evicted'`: the node leaves placement, `/status` and the console's
  default view, with no human involved. Stage 2, `retired_at`, is an admin action
  (`node.retired` audit row) for nodes that are not coming back — it is the
  durable statement, so it is the one that is attributable to a person.
- **Holds and earnings are never touched by either stage.** A node with an
  unsettled job, a pending payout or a non-zero balance is skipped, with the
  reason logged once, and the admin action refuses rather than overriding. **The row is kept** —
  `record_node_billing`, reputation and settlement history reference it, and
  hard-deleting a node would either cascade or orphan money records. `retired_at`
  copies the idiom `ai/keyring.py` already uses for keys (`retired_at` +
  verification window), so there is one retirement concept in the codebase.
- **Un-retire:** a fresh signed heartbeat clears `retired_at` and writes
  `node.revived`. Registration is not required — the node id is derived from the
  identity key, so the same key proves the same node. (A *new* identity is a new
  node, which is already true today.)
- **Never evicted:** nodes with an unsettled job, a pending payout, or a
  non-zero balance. The sweep skips them and logs why, once.
- **Sweep:** a `node_reaper_loop` next to the existing `expire_jobs_loop`
  (60 s), one `UPDATE … WHERE last_heartbeat < now - eviction AND retired_at IS
  NULL AND (no unsettled jobs)` per instance, debounced by the Redis key above.
  Idempotent by construction: the `retired_at IS NULL` predicate makes a repeated
  sweep a no-op.
- **Operator surface:** `/api/ai/v1/status` and the console node view gain
  `presence`, `last_heartbeat_age`, `retired_at`, `retired_reason`. An admin
  action to retire immediately (`POST /admin/ai/nodes/{id}/retire`) needs its
  negative authz test (non-admin caller, another owner's node) like every other
  admin action.

## 5. What the false `healthy` flag is hiding

A hung worker process that keeps beating is `present` and `healthy` and will be
selected. The cheapest real signal: **a monotonic work counter in the beat**
(`jobs_completed_since_boot`, `started_at`). If the counter is static across three
beats while jobs are being dispatched to that node, the coordinator marks
`suspect` (not `absent` — it did not go away, it stopped progressing).
**Decided: `suspect` leaves placement**, with the transition logged once and the
console showing it. That makes the work counter part of this release rather than
a follow-up, and it needs its own test (static counter + dispatched jobs → the
node is not selected on the next placement). Until it exists, "healthy" means
"beating", nothing more — which is exactly why it is in scope.

## 6. Files this touches, and the overlap

| File | Change | Also touched by |
|---|---|---|
| `backend/scripts/ai_worker.py` | deadline scheduling, timeout, honest payload, revoked-key exit | **B2** |
| `backend/app/ai/service.py` | `heartbeat()` stores presence + transitions; reaper loop | **#71**, **B1**, **B2** |
| `backend/app/ai/store.py` | `presence`, `retired_at` on node rows; memory + Postgres impls; transition write | **#71**, **B2** |
| `backend/app/ai/models.py` | `HeartbeatPayload` fields (`transport`, `parked`, work counter); node `presence`/`retired_at` | **B2** |
| `backend/app/ai/routes.py` | `/status` fields, admin retire route | **B1**, **B2** |
| `backend/app/ai/migrations*` / DDL block | `presence`, `retired_at` columns | **#71** (touches migrations) |
| `backend/app/ai/config.py` | `NODE_EVICTION_SECONDS`, `HEARTBEAT_LAG_SECONDS` | — |
| `backend/tests/test_ai_status.py`, `test_ai_service.py`, `test_ai_worker_launcher.py`, new `test_ai_presence_eviction.py` | updated/new | **#71** touches `tests/` |
| `docs/tcdn-ai/RUNBOOK.md` | what to do with a `suspect` / retired node | **#71**, **B1** |
| `docs/security/ASSESSMENT.md` | none expected — no security finding rides on this | **#72** |

Ordering: B3 depends on B2's `transport`/`parked` payload fields, so it lands
after it; both queue behind B1 because `service.py` is the shared hot file.

## 7. Tests this must ship with

Each one exists because the corresponding bug is in the tree today:

1. **The false-healthy regression:** a beat with `relay_reachable: false` (the
   worker used to be unable to say this) must remove the node from placement, and
   a beat that omits the field must not be read as healthy. Fails today.
2. **Drift:** with a mocked clock and a request that takes 20 s, the next beat
   fires at +30 s from the last *deadline*, not +50 s from completion.
3. **Revoked key:** a 401 from the coordinator stops the loop and exits non-zero;
   no restart storm (assert the supervisor was not re-entered).
4. **Transitions:** present → absent writes exactly one `node.offline` row across
   two sweep ticks and two instances (the Redis debounce is what this pins).
5. **Eviction boundaries:** 6d23h absent → not retired; 7d+ absent with an
   unsettled job → not retired and logged; 7d+ with nothing outstanding → retired
   once, `retired_at` set, still in the table; a later heartbeat revives it with
   `node.revived`.
6. **No money regression:** the reaper's selection query is asserted to exclude
   nodes with unsettled jobs — the test seeds a node with a hold and runs the
   reaper, because "we forgot to exclude the one case that matters" is the failure
   mode that costs money.

## 8. Decisions (settled 2026-11-15)

1. **Eviction after 7 days of silence** — confirmed, one constant
   (`TCDN_AI_NODE_EVICTION_SECONDS`, default 604 800).
2. **`suspect` is out of placement** — not the tentative "surfaced but still
   selectable" in §5. A node that is beating but not progressing gets no jobs,
   and the transition is logged once. This makes the work counter in §5 part of
   the release, not a follow-up.
3. **Retirement is admin-triggered with an audit row** (`node.retired`), not a
   silent sweep action, and it **never touches holds or earnings**: a node with an
   unsettled job, a pending payout or a non-zero balance is skipped by both the
   sweep and the admin action, with the reason logged. The admin route needs a
   negative authz test (non-admin, another owner's node), like every other admin
   action.

## 9. Not verifiable from the repo

- Whether any real worker currently relies on `relay_reachable` being true — the
  only sender I can see is `scripts/ai_worker.py`, but a third-party worker built
  from `tcdn_ai_sdk` would not be visible here.
- The production node table's actual shape (whether `ai_nodes` already has a
  `presence`-like column added outside the DDL block) — the migrations test proves
  the DDL is idempotent, not what the deployed database contains.
