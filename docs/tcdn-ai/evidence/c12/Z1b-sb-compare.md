# C12/Z1b — S-b like-for-like comparison, strike audit, and the residual collapse

Date: 2026-12-17. Worktree `.worktrees/c12` (branch `fix/tcdn-ai-phase-a`).
Shape (both runs, identical): `{"clients":50,"workers":20,"duration_seconds":600,"park_pool_size":12,"idle_seconds":60.0,"verification_sample_pct":8,"temperature":0.0,"kill_interval":300.0,"redis_container":"c10-redis","coordinator_restart_at":0.5,"redis_restart_at":0.6}`, canary schedule default, reserved floor None, client RNG seeded (`random.Random(9100+index)` / `4242`), chaos on (coordinator restart at 540 s + worker 13 kill). Config diff: **none** (same dict). Code delta `ddce365..556cf21`: Z1 fix `15563b3`, Z2 report split `a3c5961`, docs/evidence commits.

Evidence files: `/home/yatich/c12-evidence/z1b-ddce365.json`, `z1b-tip.json`, `z1b-ddce365.log`, `z1b-tip.log`, `z1b-db-pool.csv`. Run databases: `soak_1797510825_0cac1d` (ddce365), `soak_1797511455_108b5a` (tip).

## Aggregate results

| metric | ddce365 (baseline) | tip 556cf21 (before Z1b fix) |
|---|---:|---:|
| client attempts | 22,762 | 8,107 |
| ok | 1,923 | 1,747 |
| failed | 16,265 | 1,853 |
| retried | 4,574 | 4,507 |
| settled jobs | 1,767 | 1,752 |
| failed jobs | 582 | 418 |
| expired jobs | 28 | 19 |
| open holds | 0 | **2** (294 + 303 micro, job row missing) |
| ledger invariants | PASS | **FAIL** `no_orphan_holds` |
| duplicate gate | PASS | PASS |
| drain | 3.7 s | 52.3 s |
| strikes / suspended nodes | 138 / 19 of 20 | 0 / 0 |

Failure codes (client-side):

| code | ddce365 | cause | tip | cause |
|---|---:|---|---:|---|
| `too_many_concurrent_jobs` | 14,750 | Z1 budget-starved settlement left jobs `placed`, active-job cap held | 0 | fixed in `15563b3` |
| `no_eligible_worker` | 5,381 | 19/20 nodes suspended by false strikes (Z1 collapse) | 5,664 | park reservations leaked by pool-shed placement failures (Z1b, below) |
| `pull_handoff_failed` | 443 | worker killed / park vanished mid-handoff (chaos + re-park) | 403 | same (chaos / re-park) |
| `APIConnectionError` | 259 | coordinator restart at 540.1 s | 208 | coordinator restart at 540.1 s |
| `Service is busy` (pool-shed 503) | 6 | db pool wait budget spent in request | 85 | db pool wait budget spent in request |

Pool sheds (`Service is busy`) in the earlier e9add61 S-b rerun: 20. C10 S-b baseline: 7,525 settled. e9add61 S-b: 5,235 settled. The tip run's lower 1,752 is not explained by the earlier 5,235→7,525 gap alone; the measurement below identifies the Z1b defect.

## Rate over time (settled/min and placed/min from `ai_jobs` / `ai_audit_log`)

| minute | ddce365 placed | ddce365 settled | tip placed | tip settled |
|---:|---:|---:|---:|---:|
| 0 | 693 | 590 | 295 | 230 |
| 1 | 628 | 544 | 342 | 274 |
| 2 | 349 | 243 | 294 | 245 |
| 3 | 0 | 0 | 286 | 234 |
| 4 | 46 | 16 | 275 | 224 |
| 5 | 276 | 165 | 278 | 228 |
| 6 | 103 | 66 | 253 | 192 |
| 7 | 127 | 61 | 77 | 60 |
| 8 | 143 | 76 | 61 | 43 |
| 9 | 12 | 6 | 23 | 17 |
| 10 | 0 | 0 | 4 | 5 |

ddce365 collapses by Z1 (`too_many_concurrent_jobs` 14,750, 138 strikes, 19/20 nodes suspended, first strike ~t=259 s). Tip runs healthy for ~6.5 min then rate collapses with **zero strikes**: `no_eligible_worker` 5,664 and only 85 pool-shed 503s.

## Pool / Redis / RSS utilisation

DB pool (`z1b-db-pool.csv`, `docker exec c10-pg psql` every ~10 s; 2 coordinator processes × max 10 connections):

| run | DB samples | active min/max/avg | idle min/max/avg |
|---|---:|---|---|
| ddce365 | 58 | 0 / 14 / 5.9 | 7 / 21 / 14.2 |
| tip | 64 | 0 / 18 / 6.2 | 3 / 21 / 13.7 |

Sampled active never stayed at 10 per process; the pool sheds are short waits inside bursts (5 s per-request pool budget), not a permanently exhausted pool.

Redis clients/roles (soak sampler; 59 samples each):

| Role | ddce365 start/max/end | tip start/max/end |
|---|---|---|
| total clients | 64 / 83 / 76 | 65 / 83 / 78 |
| `pull-park` | 20 / 20 / 20 | 20 / 20 / 20 |
| `pull-shared` | 21 / 28 / 27 | 22 / 28 / 27 |
| `pull-frames` | 0 / 12 / 6 | 0 / 12 / 8 |
| `app-cdn` | 20 / 20 / 20 | 20 / 20 / 20 |
| parks (live park keys) | min 1 / max 20 | min 4 / max 20 |

Coordinator RSS (kB): ddce365 coord0 115,704 → max 170,600 → end 170,600; coord1 115,380 → max 165,916 → end 136,220. Tip coord0 117,280 → max 183,172 → end 183,172; coord1 116,632 → max 177,892 → end 138,344.

## The 5-strike burst (earlier e9add61 S-b rerun, `soak_1797452507_881311`)

All 5 fired within 0.21 s at load t=571.58–571.79 s (start 1797452511.556), 30 s after their jobs were placed at t=540.91–541.70 s, i.e. right after the coordinator restart at 540.1 s. Audit trail from `ai_audit_log`: each job's `pull.start_timeout_strike` has `detail = {"delivered": true, "claim_known": true}` and node id:

| job id | node id | placed t (s) | strike t (s) | path |
|---|---|---:|---:|---|
| `77526e6c71784dd5b31d281170a693e1` | `node_b29b864ed2e93847a74abd8e` | 540.91 | 571.58 | `_watch_pull_start` → `fail_pull_job("pull_start_timeout")` → `_strike_delivered_start_timeout` |
| `4c3bba1a1fdd4f3aadf93d6e27ef61ee` | `node_76ec248a9c5e87cd57f0139c` | 541.12 | 571.60 | same |
| `e46f42a176a74736b8fff499896bb285` | `node_44cea67a8ff701a8bae2871f` | 541.39 | 571.72 | same |
| `e89988f827c84461920299a9c0b0c3d5` | `node_958a4395faf5cefa1f108d7b` | 541.65 | 571.77 | same |
| `0b2e857ab1b84dd781043d665e5115c0` | `node_f9dc43959b4d203d2150e2ec` | 541.67 | 571.79 | same |

Two later strikes fired at 620.32 / 620.81 s (78.6 / 79.1 s after placement) for `86e092031ae94b25abba19e238d14692` (`node_76def1922d33535007a7ea74`, placed 541.60) and `9841714ba5894cf9bdfa822d805fb4f5` (`node_3a2a7334cf653a56cf835f18`, placed 541.70): their per-job watchdogs died with the restarted coordinator and the periodic `expire_stale_jobs` → `pull.stale_unstarted(30 s)` sweep failed them later, still with delivered+claim evidence. 14 `pull.start_timeout_no_strike` at 587.91–590.77 s had `delivered=false`, so no strike.

Mechanism (worker side, coordinator-shed-triggered): `claim_pull_job` delivers the handoff and sets the server delivery marker before the HTTP response (`mark_delivered` in `pull.py`), then arms `_watch_pull_start` for 30 s. The worker's `PullWorker.handle` posted `/pull-start`, which failed during the coordinator restart / pool shed; `acked.raise_for_status()` escaped to `PullWorker.run`, which logged a warning and parked again **without ever acking or failing the job**. The server's watchdog then saw a delivered, unstarted job after 30 s and struck the node. This is a coordinator-shedding consequence, not a worker fault: the worker had the job and was never told to give it up.

## Why the tip run collapsed with 0 strikes: leaked park reservations

`pull.reservation_miss` per minute (audit rows):

| minute | ddce365 | tip |
|---:|---:|---:|
| 0 | 7,203 | 4,447 |
| 1 | 9,633 | 5,192 |
| 2 | 4,034 | 5,593 |
| 3 | 0 | 5,041 |
| 4 | 859 | 4,881 |
| 5 | 4,392 | 5,767 |
| 6 | 1,559 | 5,528 |
| 7 | 3,039 | **12,605** |
| 8 | 3,530 | **14,762** |
| 9 | 265 | **10,117** |
| 10 | 0 | 2,083 |

At every placement `reserve_park` takes the worker's one slot (`ai:pull:reserve:{node_id}`, TTL 900 s) **before** `place_hold`, `create_job` and the placement audit. On the tip, the old cleanup only released the reservation if `create_job` raised. A DB pool timeout in `place_hold` (85 `Service is busy` 503s in the run), or after `create_job` in `audit("job.placed")` / `_schedule_verification`, left the reservation with no job that could claim or release it. Selection then counted one `reservation_miss` per already-leaked candidate; once all 20 nodes were leaked every placement ended in `no_eligible_worker` (5,664) with 0 strikes and 20 park keys still present. Proof of the same failure class: the two open holds in `soak_1797511455_108b5a` (`80644538dfbb47b08e06f7f1ec87f8b7` 294 micro, `bc37179774e34980b207faaef43b494c` 303 micro) have `ai_holds` rows and **no `ai_jobs` row**, created at 12:51:29.8 / 12:51:30.8 (start + ~415 / +416 s) — `place_hold` committed, then `create_job` failed and `release_hold` was not reached or failed, so the hold stayed open and that node's reservation stayed leaked. App logs contain 3,173 `TimeoutError: db pool wait budget exhausted for this request` tracebacks across the two coordinator processes (1,517 + 1,656) in the same window, all in post-placement paths (`finalize`→`submit_gateway_measurement`, `record_shadow_output`, streaming response already started).

### Fix (`1e54544`)

- `service.py::_place`: any failure from `ticket.issue` / `place_hold` / `create_job` releases the hold and the park reservation; failures after the job row exists (`audit("job.placed")`, `_schedule_verification`) are logged and do not fail/strand an already-placed job.
- `pull_worker.py`: `pull-start` ack retries transient transport errors and 408/429/5xx with bounded backoff inside `start_ack_timeout_seconds` (default 20 s, below the 30 s watchdog); 4xx refusals still fail immediately.
- (pending) sweep release of open holds with no job row.
Tests added in `tests/test_ai_pull.py` (failed before fix, pass after): failed placement releases park reservation; failed placement audit does not strand a placed job; transient pull-start failure retried; 4xx pull-start not retried.

## Rerun after fix

(pending)
