# C12/Z1 — the C11 S-b anomaly (attempts 12,514 / ok 1,178 / failed 3,618)

All numbers below are from tool output on the C11 S-b run
(`/home/yatich/c11-evidence/c11-s-b.json`, soak DB `soak_1797287051_d99187`,
started 2026-12-15 01:16 UTC, 600 s load, 50 clients, 20 workers, 25-ms
verification sample 8 %, temperature 0, chaos at 240 s / every 300 s).

## 1. What attempts / ok / failed / retried mean in the harness

`backend/scripts/pull_soak.py`, `_one_completion`:

* `attempts += 1` — once per HTTP attempt inside `for attempt in range(retry_transient + 1)` (`retry_transient = 2` by default for S-b).
* `ok += 1` — the streamed completion ended without an exception.
* `retried += 1` — an attempt failed with a transient code and the loop continues.
* `failed += 1` — an attempt failed and is not retried again.

So `attempts = ok + failed + retried` exactly, and `ok + failed` is the number
of logical requests:

| quantity | value |
| --- | --- |
| attempts | 12,514 |
| ok | 1,178 |
| failed (final, not retried) | 3,618 |
| retried (retry attempts) | 7,718 |
| logical requests (`ok + failed`) | 4,796 |
| check `ok + failed + retried` | 1,178 + 3,618 + 7,718 = **12,514** |

The "~7,700 neither ok nor failed" are the **retry attempts**: `error_codes`
counts *every* failed attempt (11,336 = 3,618 final failures + 7,718 retried
attempts). Nothing was dropped by the harness.

## 2. Failures by code and named cause (C11 S-b, `clients.error_codes`)

| code | count | class | named cause |
| --- | --- | --- | --- |
| `no_eligible_worker` | 10,791 | capacity | no free parked worker: `TRANSIENT_CODES` includes it, so each client retried twice before failing |
| `pull_handoff_failed` | 291 | capacity | the parked handoff failed or the park ended before the envelope was claimed (`TRANSIENT_CODES`) |
| `Service is busy — please retry in a moment.` | 102 | capacity | HTTP 503 `db_pool_exhausted` (the SDK surfaces the detail text, not the code) |
| `APIConnectionError: Connection error.` | 152 | chaos | the client's connection died during coordinator restart / worker kill at 540 s |
| **total failed attempts** | **11,336** | | = 3,618 final + 7,718 retried |

Zero 5xx errors other than the pool-shed 503s above; no `unknown` class.

## 3. Database state of the C11 S-b run (`soak_1797287051_d99187`)

* `ai_jobs`: **settled 1,143**, failed 338, expired 22; none left `placed`.
* `ai_holds` held: **0** (open_holds 0).
* Ledger invariants: **PASS**. Duplicate gate: **PASS**.
* `job.settlement_deferred` 1,181; `job.gateway_measured` 1,175;
  `pull.start_timeout_strike` **38**; `pull.backoff` **31**;
  `pull.node_suspended` **7** (3 nodes suspended).

## 4. Throughput per minute over time (ok / failed attempts per 60 s bucket, `samples.series`)

| minute | ok | failed attempts | parks | inflight |
| --- | --- | --- | --- | --- |
| 0 | 192 | 158 | 9 | 46 |
| 1 | 242 | 198 | 14 | 43 |
| 2 | 251 | 204 | 12 | 45 |
| 3 | 239 | 195 | 15 | 46 |
| 4 | 137 | 204 | 17 | 47 |
| 5 | 44 | 307 | 19 | 44 |
| 6 | 40 | 357 | 19 | 48 |
| 7 | 28 | 395 | 18 | 45 |
| 8 | 5 | 766 | 19 | 48 |
| 9 | 0 | 730 | 20 | 47 |

Throughput collapses from minute 4–5 and reaches zero in minute 9. The fleet's
*parks* were still 20 at the end (the workers were parked; they were just
suspended / in backoff and not eligible), and clients were inflight the whole
time — the fleet was alive but struck out of service.

For comparison, C11 S-a (15 clients, 20 workers, 30 min): ok/min stayed
~750–1,000 for the full 30 min (minute 19: 349 ok / 36 failed right after the
540 s worker kill), no collapse. The difference is the client/worker ratio
(50:20 vs 15:20): S-b had three attempts per second against twenty workers, so
the 5-s pool-wait budgets were frequently spent.

## 5. Four-minute comparisons (240 s, 50 clients, 20 workers, verification 8 %, temperature 0, chaos off)

Commands/JSON: `/home/yatich/c12-evidence/z1-compare.sh`, `z1-<rev>.json`, DB
`soak_*` below. Each run booted two coordinators and 20 pull workers from the
`c12-<rev>` worktree on the same c10-pg/c10-redis containers.

| rev | ok | failed logical | attempts | settled | placed at end | expired | `too_many_concurrent_jobs` | strikes | backoff | suspended |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ddce365` (C10 base) | 2,098 | 642 | 5,394 | 2,073 | 2 | 5 | 0 | 18 | 18 | 0 |
| `af49424` (B1) | 2,246 | 648 | 5,701 | 2,233 | 0 | 7 | 0 | 6 | 6 | 0 |
| `fc94e2f` (B2) | 1,175 | 4,550 | 7,430 | 1,106 | 13 | 40 | 4,168 | 21 | 21 | 0 |
| `77caf03` (B3, C11 tip) | 1,832 | 1,177 | 5,265 | 1,783 | 2 | 27 | 797 | 20 | 20 | 0 |

The four runs differ in settled throughput, but **not because of a commit**:
the same defect is present at the **C10 base `ddce365`** (18 strikes, 2 jobs
left `placed`). The 4-minute runs never suspend a node (5 strikes needed per
node) — S-b's 10 minutes do. The spread comes from how many jobs get stuck
`placed` when the run stops: at `fc94e2f` 13 jobs were stuck `placed`, which
consumed the per-account concurrency cap and produced the 4,168
`too_many_concurrent_jobs` sheds and fewer settled jobs. No bisect is needed:
the root cause is the same at the base commit.

Each run's deferrals vs measurements (DB):

| rev | `job.settlement_deferred` | `job.gateway_measured` | difference |
| --- | --- | --- | --- |
| ddce365 | 2,098 | 2,087 | 11 |
| af49424 | 2,246 | 2,244 | 2 |
| fc94e2f | 1,177 | 1,160 | 17 |
| 77caf03 | 1,832 | 1,825 | 7 |

The difference is exactly the jobs whose receipt was deferred, whose
measurement was saved, and which then never settled; they stay `placed` until
the 30-s start watchdog fails them (`pull_start_timeout_strike`) and strikes
the worker node (`pull.backoff` 5/10/20 s, then `pull.node_suspended` at 5
strikes).

## 6. Root cause (measured, not inferred)

In all 38 struck jobs of C11 S-b, `job.settlement_deferred` came first; 35 had
`job.gateway_measured` **before** the strike (3 measured later or never); the
DB shows 35 struck jobs `failed` with a saved measurement; `job.gateway_measured
- job.placed` was 2–4 s. Example stuck job
`db0782de3cce49c5bce069d931ab6ae2` (`soak_1797448204_2c079f`): placed 19:13:18.78,
deferred +2.47 s, measured +3.0 s, never settled.

Mechanism (`backend/app/ai/service.py`):

1. `submit_gateway_measurement` runs in the customer's request, under the
   request's single 5-s `pool_wait_budget` (`app/database.py`). It saves the
   durable measurement, then calls `_reconcile_and_settle(job, receipt)`.
2. Under saturation that call raises `TimeoutError` (budget spent). The
   customer's stream aborts; the measurement is saved but the job is still
   `placed`.
3. `_settle_unmeasured_later` (the deferred close) returned early when
   `get_gateway_measurement(job_id) is not None` ("its own path settles") —
   and that path had already failed. `_write_abandoned` also returns early
   when a measurement exists.
4. So nothing settled the job. The 30-s start watchdog `_watch_pull_start`
   failed it `pull_start_timeout` and called `_strike_delivered_start_timeout`
   (delivery + claim proven): `pull.backoff` 5, 10, 20 s; at 5 strikes
   `pull.node_suspended`. Three nodes were suspended in S-b; with fewer
   eligible workers the latency grew, the pool budgets were spent more often,
   and throughput reached zero. `pull.reservation_miss` 170,091 vs 79,534 in
   C10.

C10 S-b at `ddce365` had 0 strikes and 0 suspensions; the C11 change that
made `_settle_unmeasured_later` skip measured jobs (R9 follow-up) turned the
rare settlement timeout into a strike loop. That part is a C11 regression in
consequence; the trigger (settlement sharing the request's budget) was
present at `ddce365`.

## 7. Fix (`15563b3`, `fix(ai): settle a measured job whose request spent its pool budget`)

* `submit_gateway_measurement`: catch `TimeoutError` from
  `_reconcile_and_settle` (the measurement is already saved), log it, schedule
  `_settle_unmeasured_after_window(job_id, 0.0)` (a task with its own pool
  budget via `spawn_background`), and return `_deferred_settlement(job,
  window)` so the customer gets a normal deferred response instead of a broken
  stream.
* `_settle_unmeasured_later`: no early return when a measurement exists; when
  the window closes it settles any still non-terminal job with a receipt,
  using the measurement if present and zero output otherwise.
  `settle_job` is money-idempotent (ledger `ON CONFLICT DO NOTHING`, hold
  update, job update).

Failing tests first (`backend/tests/test_ai_deferred_close_deadline.py`):
`test_a_measurement_whose_settlement_lost_the_budget_still_settles`,
`test_the_deferred_close_settles_a_measured_job_left_placed` — both failed
(`TimeoutError` out of `submit_gateway_measurement`; status `placed` !=
`settled`) before the fix and pass after it; 13 passed in the file with the 10
`test_ai_gateway_measurement_authority.py` tests.

## 8. Full S-b rerun after the fix

(to be filled after the 10-minute S-b rerun at the C12 commit; the command is
`/home/yatich/c12-evidence/c12-s-b.sh` and the comparison baseline is C10
S-b: 7,525 settled, 0 strikes, 0 suspended.)
