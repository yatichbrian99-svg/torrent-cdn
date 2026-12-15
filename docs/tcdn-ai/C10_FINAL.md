# C10 — final, one page

Branch `fix/tcdn-ai-phase-a`, tip `08eed12`, PR #89 still **DRAFT**. Every number
below is pasted from a run; the section in brackets is where the raw output is
recorded in [C10_REPORT.md](C10_REPORT.md).

## Proven by measurement

| claim | measured |
|---|---|
| 30 min, 15 clients, chaos, cheaters | 26,046 settled, 0 5xx, 0 open holds, duplicates 0/0/0, ledger PASS, R9 capped 0; 3 solo cheaters convicted at 124.7/187.6/307.2 s, colluding pair agreed 0/8; canaries 44 passed / 15 confirmed / 15 failed [§5i S-a] |
| 10 min, 50 clients | 7,525 settled, 0 5xx, 0 holds, ledger PASS; 195 transport aborts all inside the chaos windows [§5i S-b] |
| park recovery, 90 % of the live fleet | S-a 14.3 / 6.5 / 25.2 / 7.9 s; S-b **not recovered inside 600 s** (the old definition said 45.5 s) [§5i REC] |
| reserved verification floor | 25 clients, 11 owners: coverage **53.0 % ON vs 48.3 % OFF**; 15 clients: 97.0 % vs 99.7 %; 0 5xx, holds 0/1 [§5i D2d/D2e] |
| the 4 leftover `placed` jobs | not a leak: the real sweep on a DB copy expired all four and released all 4 holds (1,215 micro → 0) [§5k] |
| canary detection over 6,600 s | 3/3 solo cheaters + both pair nodes convicted by confirmation at 1341–1400 s; honest penalties 0 [§5h] |
| full AI lane | **1147 passed, 13 skipped, 0 failed** (1339.30 s) [§5i] |
| CI on `d6e9bed` | 5 workflows success, including ZAP [§5j] |
| `ci_local.sh --infra`, every step | **27 passed, 2 failed, 3 skipped**; skips name gitleaks/semgrep/trivy [§5m] |
| break_tests | **32/32 controls proven, 0 unproven** |
| http_fuzz, 2 seeds | 142 routes, 1,562 cases / 3,124 requests per seed, **0 5xx, 0 hangs, no findings** |
| dark boot | PASS: 80 routes identical to `origin/main`, AI paths 404, 0 `ai_*` tables, no AI DDL |
| secret scan | `--all-refs` clean (3,659 blobs); gitleaks 5 pre-existing findings, none in changed files |

## Unit-proven only (no end-to-end run)

* The reservation arithmetic itself (`_reserved_pull_slots`, floor held/not held)
  — the *effect* is measured at two loads, the arithmetic is unit-tested.
* R9 cap, receipt-response shape, classifier prefixes, DB-pool fail-fast: each
  has a failing-first test and a soak observation, but no isolated load test.
* Canary schedule/confirmation rules and the duplicate-execution guard: unit
  tests plus the soak counters, not a dedicated adversarial run.
* The seven new break-test controls (conviction rule, canary jitter, lane
  reservation, duplicate-execution guard, abort-path measurement, DB pool
  fail-fast, receipt response) are added in C11 and each is proven by reverting
  its hunk; see the C11 section below.

## Not measured

* F2 lanes for S2–S5: their patches do not apply to `origin/main` (missing
  `mount.py`, `pull.py`, `pull_frames.py`, `chat_templates.py`; same-line
  conflicts in `config.py`/`gateway.py`/`routes.py`). Only S1 was run.
* The full AI suite with the flag off at the tip: only the nine-test selection
  was run (3 passed, 8 skipped).
* `ci_local` `fullstack-audit`: blocked by `127.0.0.1:9000` already allocated;
  the curl audit never ran.
* `test_dispatch_delays_are_indistinguishable` under the `ci_local` env: fails
  with `NotFoundError: unknown job`; passes in the AI lane. Cause not found.
* 4.4 live Paystack, 6.1 post-commitment verification, 5.5 ZAP against a live
  stack, 7.1 a real peer-to-peer swarm.

## Open P1 rows and qualifiers (unchanged)

* **4.4 — PARTIAL**: live Paystack not exercised.
* **6.1 — PARTIAL**: no decision after a commitment, no SDK-mode path, no real
  tolerance profiles.
* **5.5 — `VERIFIED (one HIGH accepted on evidence)`**: the accepted HIGH stands;
  ZAP ran against the staging-shaped stack, not a live one.
* **7.1 — `VERIFIED (real swarm still absent)`**: origin fallback shipped and
  tested; no real swarm.

## Backlog (recorded, not started)

1. Intermittent cheater detection: 20 % cheating = **1 confirmed / 12 probes**;
   a slower or rarer cheater is not convicted inside a 30 min run.
2. `_error_code` should prefer a top-level `{"code": …}` so a P0
   `db_pool_exhausted` 503 is keyed by its code, not its message.
3. A deferred settlement cannot outlive its request's pool budget: the 5 s
   window task inherits the request deadline, so 27 deferred jobs expired with
   no measurement and 3 were still `placed`; the sweep releases the holds, the
   zero-output close never runs (§5k).
4. `_schedule_verification` labels an owner-exclusion loss
   `verification_slot_busy`; the soak's honest workers all share one owner, so
   coverage reads 0 % by construction unless cheater/pair accounts add owners.
5. `ci_local`'s `tests` step needs `TCDN_TEST_REDIS_CONTAINER` and a
   `fullstack-audit` port that is free; both are transcription gaps, not code.
6. `test_dispatch_delays_are_indistinguishable` fails only in the `ci_local`
   environment (`unknown job`); root cause not found.

## Proposed P1 status changes (not applied)

None. C10 fixed defects and measured limits; it did not close 4.4 or 6.1, and
the two qualifiers (5.5, 7.1) still describe the tree. A launch review should
read 5.5 and 7.1 before deciding, and should treat backlog items 1 and 3 as the
two that can move money or trust.

## C11 — closure

Tip `3d03097` (plus the C11 evidence commit). PR #89 stays **DRAFT**.

### Proven by measurement

| claim | measured |
| --- | --- |
| background tasks get a fresh pool budget | 50 deferred closes across two coordinators on one pool-bound store, request budget spent, no sweep: **1 passed (3.13 s)**; negative control shows a plain `create_task` still fails with `db pool wait budget exhausted` |
| lost samples are labelled by cause | S-b: `sampled=115 eligible=115 completed=0 lost=115 by_reason={'no_distinct_owner': 115}` — the single-owner fleet, named |
| recovery, new definition | S-b, both events at 540.0 s: liveness **15.3 s** (target 18 of 19 alive), idle capacity **25.3 s**; `parked_recovered=True` |
| S-b, 10 min, 50 clients | attempts 12,514, ok 1,178, failed 3,618, retried 7,718; failures all `capacity`/`chaos`; settled 1,143; **open holds 0**, duplicate gate PASS, ledger PASS; R9 deferrals 1,181, closed without measurement 6, zero-output 3 |
| break tests | **39/39 controls proven, 0 unproven** (37 in the full run; the two re-paired controls proven in isolation, `--only`) |
| gitleaks, all refs | 4 findings on reachable refs + 1 in a dangling commit; 3 test fixtures, 1 duplicate, 1 **unknown** (`deploy/mailflare/.credentials`, stash-only + untracked) for owner rotation |
| ci_local Redis container | `TCDN_TEST_REDIS_CONTAINER` now set inside the script; the cancel test passed **20/20 isolated and 20/20 in file order** once the container name matched |
| dispatch-delay test | **20/20 isolated, 20/20 in file order** (see the C11 report for the root cause) |

### Unit-proven only

* The seven new controls are proven by mutation, not by a load run.
* `no_distinct_owner` on a multi-owner fleet: the label is unit-tested; the soak
  that produced 115 of them is a single-owner fleet.

### Not measured

* S-a under the new recovery definition: see the C11 report section for the run
  and its numbers.
* `ci_local.sh --infra` end to end after the port change: the fullstack audit
  needs the dev stack's ports free, which this machine does not have.

### Backlog (unchanged)

* Intermittent-cheater detection stays at 1/12.
* Top-level-code 503 classifier note stays as recorded.
* Single-owner fleets stay unverifiable by design (`no_distinct_owner`).

### Lane and gates at `fa6c81b`

* full AI lane: **1151 passed, 13 skipped, 0 failed** (958.30 s)
* ruff check: All checks passed! · `ruff format --check app/ai tcdn_ai_sdk`: 52 files already formatted
* mypy-ai.ini: Success: no issues found in 52 source files
* dead_code_audit: OK · check_lockfile: OK
* secret scan (`origin/main`): clean, 661 blobs
