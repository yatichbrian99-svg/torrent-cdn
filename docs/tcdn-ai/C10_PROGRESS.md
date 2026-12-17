# C10 progress

Spec: [C10_SPEC.md](C10_SPEC.md). Evidence for every row is pasted in
[C10_REPORT.md](C10_REPORT.md) unless the row says otherwise.

| Item | Status | Commit | Evidence |
|------|--------|--------|----------|
| STEP 0 — spec persisted | DONE | 5251d2e | this file + C10_SPEC.md |
| ws HIGH advisory (GHSA-37g9-w4hg-h9qr) | DONE | f950413 | report §3b; CI dependency-audit green on f950413 |
| Z1 — duplicate-execution counter | DONE | d86f452 | report §2.1; `tests/test_ai_soak_duplicate_counter.py` (4 tests) |
| Z2 — receipt route review + attacks | DONE | 6188e71, 03a8e63, 98c233f | report §2.2; `tests/test_ai_verification_receipt_route.py` (13 tests) |
| Z3 — ZAP + CI table | DONE | 5251d2e / 98c233f | report §3, §8 |
| X1 — header/body injection, double-settle replay | DONE | e74d78b | report §3c; `tests/test_ai_injection_boundary.py` (13 tests) |
| X2 — money races, two uvicorn processes | DONE | 0c57a33 | report §3e; `tests/test_ai_money_races.py` (12 tests, 50 runs per race); 2 defects fixed (refund 2**63 → 500; string token coercion) |
| X3 — hostile coordinator vs pull loop | DONE | fa61454 | report §3f; `tests/test_ai_hostile_coordinator.py` (11 tests); 2 availability defects fixed (instant-204 hot loop; refused pull-start killed the loop); policy-lane readiness flake fixed |
| X4 — verification-path attacks | DONE | a0fdbc3 | report §3g; `tests/test_ai_verification_paths.py` (6 tests, 50 runs per attack); 2 fixes (verification ticket TTL tell; canary bank fingerprint) + 1 lane flake root-caused (canary no-frame idle) |
| STEP 0 (Addendum 1) — rulings persisted | DONE | 3302f27 | C10_SPEC.md "Addendum 1" |
| R9 (Addendum 1, item 1) — gateway-measurement authority | DONE | 919d13a | report §3h; `tests/test_ai_gateway_measurement_authority.py` (6 tests, 50 runs per case across two replicas); zero-frame claim billed 8 → 0 output; strict output ceiling; deferred settlement + bounded window knob |
| C-PRIV (Addendum 1, item 2) — canary bank privacy | DONE | 50efd9c | report §3i; `tests/test_ai_canary_bank_privacy.py` (16 tests); bank removed from tree, private loader + admin route, rotation/cooldown, parametric generator, history scan (45 commits / 823, old bank burned), scanner block proof, re-measured shape; CI 19 pass + ZAP pass |
| X4 — dispatch-delay timing channel | DONE | d963b74 | report §3j; `tests/test_ai_dispatch_delay.py` (2 count invariants + 200-sample KS per class) |
| Lane finding — suspend threshold unreachable | DONE | d963b74 | report §4; `tests/test_ai_adversary_c8.py::TestTheSuspendThresholdIsReachable` (failed on 2.99998, passes after) |
| Lane finding — canary conviction was timing-lucky | DONE | 486fb75 | report §4a; `tests/test_ai_canary_confirmation.py` (5 tests), `tests/test_ai_postgres.py::test_only_one_dispatcher_takes_a_scheduled_canary`; burst 18/20 → **20/20** |
| Lane finding — delivered pull handoff failed after a store restart | DONE | eede4a5 | report §4a; `tests/test_ai_pull.py` (2 new tests); restart test 19/20 → **40/40** |
| X5 — HTTP fuzz of every route | DONE | d689198, 20aed3a | report §3d; `scripts/http_fuzz.py`, `tests/test_ai_http_fuzz.py`; 142 routes, 1,562 cases/seed, 3 seeds, 0 5xx/0 hangs; 1 finding (NUL path 500) fixed |
| Lane finding — claim-theft early-fail window (test artefact) | DONE | e96cc3b | report §3d; idle window 0.2 s → 2 s; before 18/20, after **20/20** |
| Lane finding — real-Ollama cold-load timeout (test artefact) | DONE | e96cc3b | report §3d; engine warmed, client timeout 120 s; 1 passed in 9.53 s |
| D1 — deterministic canary schedule | DONE | 222a5cc | report §4; `tests/test_ai_canary_schedule.py` (5 tests) |
| D2 — reserved verification capacity | DONE | c56af6e, 01ff2a4 | report §4, §5i; 12 tests; floor ON 0.1 vs OFF 0.0 at 50 clients: **0.0 % both**, all `verification_slot_busy` — the floor governs free parks and 50/20 leaves none (measured limit, §5i) |
| F1 prep — soak aggregates R9 deferrals, D2 coverage, per-event parks recovery | DONE | 9e3486e | `tests/test_ai_soak_report.py` (8 tests), `tests/test_ai_gateway_measurement_authority.py::test_a_deferred_receipt_is_audited_with_its_window`; lane 1123 passed |
| F1-a finding — an aborted handoff bills zero output for an honest worker | DONE | e2cf522 | report §5a; 3 exit paths × 50 runs on two replicas, all green, ledgers PASS; lane 1126 passed; CI 19 pass + ZAP 18m48s |
| F1-f — a worker's unauthentic frame was a 400, so SDKs never retried | DONE | 4a6d8ac | report §5d; `tests/test_ai_pull_gateway.py` (6 passed), `tests/test_sdk_store_outage_retry.py` (9, 2 new); lane 1134 passed; API.md retry table |
| F1-e typing repair (mypy on the streaming wrapper) | DONE | f524af9 | CI ruff-format+mypy job was red on 7a53e64; `mypy --config-file mypy-ai.ini` clean (52 files) |
| F1-e — a stalled reader pinned a request, a worker stream and a hold | DONE | 7a53e64 | report §5c; `tests/test_ai_gateway_stalled_reader.py` (2 tests, 50 runs across two replicas: 50/50 measurement + EOF + settled + no open hold; fairness 429/200); lane 1131 passed |
| F1-b — D2 coverage unreadable at temperature 1.0 (`skipped_nondeterministic` 1312/1312) | DONE | cd889e4 | report §5e; `tests/test_ai_soak_report.py` (14 passed, 3 new; fail-first 3 failed/11 passed on the parent); `--temperature` default 0.0, eligible/skipped split, loud failure |
| F1-b lane finding — fuzz counted an over-limit header's closure as a lost connection | DONE | 1350bfe | report §5e addendum; 20 isolated seeds: 19 clean, 1 run with a 20 s timeout on one health route (harness capacity, 0 5xx) |
| P0 — a saturated DB pool stalled one request for TWO pool waits (20 s, no 5xx) | DONE | 03862c8 | report §5f; `tests/test_db_pool_budget.py` (7 tests) + `TestPoolSaturation` code assertion; fail-first 6 failed/2 passed; fuzz 3 seeds @ concurrency 24: 0 5xx, 0 hangs, `db_pool_exhausted` 0; lane 1164 passed |
| F1-c blocker — the ledger invariant check could not finish at soak scale | DONE | fbe5f72 | report §5g; `ai_ledger_entries(job_id, kind)` was unindexed, so the check did 3 seq scans per settled job (35+ min at 41k jobs); `tests/test_ai_ledger_index.py` fail-first 3 failed (71.3 s) → 3 passed (9.09 s); lane 1140 passed |
| F1-c — canary detection run (20 workers, cheater mix, owner gate on) | DONE | ab3f175 | report §5h; 6600 s = 3.05 × the 2160 s conviction bound; 3/3 solo cheaters + both pair nodes convicted by confirmation at 1341-1400 s; intermittent 20 % = 1 confirmed/12 probes; honest penalties 0, honest suspensions 0; tallies issued 182 / passed 149 / failed 17 / confirmed 16 / transport 0 / unverifiable 0; ledger PASS, duplicates 0, holds 0 |
| F1-d — 3 `APIError` failures classified `unknown` | DONE | 5738ecc | report §5b; `tests/test_ai_soak_report.py` (3 new, 11 total), lane 1129 passed; CI 19 pass + ZAP 18m47s |
| F1 — soak S-a / S-b at final commit | DONE | 01ff2a4 | report §5i; S-a 1800 s: 26 046 settled, 0 5xx, holds 0, duplicates 0/0/0, ledger PASS, capped 0, parks 14.3/6.5/25.2/7.9 s (90 %-of-alive, recomputed in REC; the old definition printed 4.2/137.5/25.2/7.9); S-b 600 s @50 clients: 7 525 settled, 0 5xx, holds 0, ledger PASS; 30/195 transport aborts, all in chaos windows |
| S-a finding — every verification receipt answered 500 (strict model vs `executions`/`detail`) | DONE | ed5df24 | report §5j; 52/52 receipts, `pydantic ValidationError` at `service.py:3873`; fail-first 2 failed → 200 + `reason`; lane 1143 |
| S-a finding — R9 counted failed early pulls as honest caps | DONE | ed5df24 | report §5j; 5 jobs, worker killed, 0 frames, 0 billed; cap now requires `job_status=settled`; fail-first; lane 1143 |
| F1-d follow-on — chaos transport aborts classified `fault` | DONE | 4fc47e8 | report §5j; `APIConnectionError: Connection error.` 35×; name matched before the colon; fail-first `'fault' == 'chaos'`; lane 1144 |
| S-b finding — shed codes `too_many_concurrent_jobs` / `db_pool_exhausted` classified `fault` | DONE | 068cec4 | report §5j; 1855 in S-b; capacity class + detail string; fail-first; lane 1145 |
| Fuzz flake — admin dashboard inherited boto3's 60 s timeout | DONE | 01ff2a4 | report §5j; 20 isolated fuzz runs: 19 clean, 1 with 4 hangs on authenticated `/admin/health[/status]` only, 0 5xx; probe bounded to 5 s; fail-first; lane 1145; CI 15 pass / 4 skipping / ZAP pass |
| D2b — floor where the parks are scarce, and the 4 leftover placements | DONE (docs) | d6e9bed | report §5i D2b–D2e, §5k; 25 clients/11 owners: coverage **53.0 % ON vs 48.3 % OFF** (sampled 253/232), 0 5xx, holds 0/1 (312 micro, the §5k tail); 50/25/15 single-owner runs 0 % on both sides because the pool has one owner (owner exclusion, mislabelled `verification_slot_busy`); the 4 holds released by the real sweep on a DB copy |
| REC — park recovery over the live fleet (90 % of alive) | DONE (code) | d6e9bed | report §5i; `tests/test_ai_soak_report.py` 19 passed (2 new: low pre-event, target follows kills); S-a recomputed 14.3 / 6.5 / 25.2 / 7.9 s; S-b not recovered within 600 s (old definition said 45.5 s) |
| F2 — slice standalone proof | DONE | — | `MERGE_SLICES.md` regenerated: 204 commits, S5 now 121; S1 applies to `origin/main` — AI suite **753 passed, 5 skipped, 0 failed** flag on, 9 failed flag off (named tests, skip guards arrive later); S2–S5 do not apply (missing `mount.py`, `pull.py`, `pull_frames.py`, `chat_templates.py`; same-line conflicts in `config.py`/`gateway.py`/`routes.py`); cumulative diffs apply → one PR with cumulative review guides |
| F3 — ci_local.sh full run | DONE | — | report §5m; isolated `c10-ci-pg:5432`/`c10-ci-redis:6379`; **27 passed, 2 failed, 3 skipped**; skips name gitleaks/semgrep/trivy; `tests` job 6 failed/2210 passed (4 = Redis container name, 1 gateway-cancel env, 1 dispatch-delay `unknown job`, not root-caused); `fullstack-audit` blocked by port 9000 already allocated |

Lane result for D2b/REC: **1147 passed, 13 skipped, 0 failed (1330.15 s)**. A
first attempt is void: `c10-pg` and `c10-redis` had exited (255) about two hours
after the soak runs, so 24 tests failed and 107 errored with connection-refused
on 55432/56379, not code failures. Containers restarted, lane rerun clean.
| F4 — all gates | DONE (with two named gaps) | 08eed12 | full AI lane 1147/13/0 (1339.30 s); dark boot PASS (80 routes identical, AI 404, 0 `ai_*` tables); ruff + format + mypy-ai + dead_code_audit + check_lockfile PASS (ci_local); Docker build PASS, `import app.main` ok; 142 routes / 121 OpenAPI, 13 admin routes; canary tests 32 passed 1 skipped; break_tests **32/32**; secret scan `--all-refs` clean (3,659 blobs), gitleaks 5 pre-existing (none changed); fuzz seeds 20261206/20261207: 0 5xx, 0 hangs, no findings. **Gaps:** the 7 new break-test controls were not added; `ci_local` fullstack curl audit blocked by port 9000 |

## Lane configuration (needed to reproduce any number here)

Isolated containers, not the dev stack:

```
docker run -d --name c10-pg    -e POSTGRES_USER=c10 -e POSTGRES_PASSWORD=c10pw \
       -e POSTGRES_DB=c10 -p 55432:5432 postgres:16-alpine
docker run -d --name c10-redis -p 56379:6379 redis:7-alpine
```

```
TEST_POSTGRES_URL=postgresql://c10:c10pw@127.0.0.1:55432/c10
TEST_REDIS_URL=redis://127.0.0.1:56379/0
TCDN_TEST_REDIS_CONTAINER=c10-redis   # tests/test_ai_pull_redis_outage.py stops/restarts this container
TCDN_AI_ENVIRONMENT=development TCDN_AI_API_KEY_PEPPER=... JWT_SECRET=... ENABLE_TCDN_AI=true
```

`TCDN_TEST_REDIS_CONTAINER` is required: without it those four outage tests
stop a container that is not serving the lane's Redis and fail with
"Redis is still answering after docker stop". That failure is a lane-setup
error, not a product defect (pasted in report §7).

## CI on 9b2fbf5 (watched to completion, this session)

`gh pr checks 89` on the tip `9b2fbf5`: **19 pass, 0 fail, 0 pending,
4 skipping** (api-key-live, dedup-live, import-live, upload-live — the lanes
that need deployed hosts). `tests` pass (2m46s), **ZAP pass (19m28s)**. No check
is still running. This closes the run that was pushed but not watched at the
end of the X5 session.

## BLOCKER: Docker daemon was down (9b2fbf5 / df6d80a session)

`docker info` → `Cannot connect to the Docker daemon at
unix:///var/run/docker.sock`. `systemctl is-active docker` → `inactive`;
`/var/run/docker.sock` does not exist. The isolated lane containers (`c10-pg`
on 55432, `c10-redis` on 56379) are containers, so they are gone with the
daemon.

F1, F2, F3 and F4 all require real Postgres and Redis on isolated ports, and
the standing rule is to run the full AI lane after every code change — none of
that can run. Per the owner's host rule ("if Docker is down, STOP and say so;
do not use sudo"), no F-item was started and nothing was changed in the tree.
**Needed to unblock:** the owner restarts the Docker daemon and brings up
`c10-pg` / `c10-redis`. Nothing else is required.

## BLOCKER again: Docker daemon is down at tip 72f0af4

After the S-a run and the docs commit the daemon went away a second time. The
same STEP 0 check, re-run, with every non-sudo escape route tried:

- `docker info` → `Cannot connect to the Docker daemon at
  unix:///var/run/docker.sock. Is the docker daemon running?`
- `systemctl is-active docker` → `inactive`; `systemctl is-enabled docker` →
  `disabled`; `/var/run/docker.sock` → `No such file or directory`, so
  `c10-pg` (55432) and `c10-redis` (56379) no longer exist.
- `systemctl --user is-active docker` → `inactive`; no rootless socket at
  `/run/user/1000/docker.sock`; `podman` is not installed; `docker context ls`
  shows only the default socket; the account is in the `docker` group, which
  does not help when the socket is absent.
- `systemctl start docker --no-ask-password` → `Failed to start docker.service:
  Access denied as the requested operation requires interactive
  authentication.` Exit 1. Per the host rule (`never use sudo`) this was not
  escalated, so nothing in F1 could run: the lane needs the isolated Postgres
  and Redis, and every F1 item's first step is a failing test on that lane.

Nothing was changed in the tree beyond this note. **Needed to unblock:** the
owner starts the daemon (and ideally `systemctl enable docker`, since it is
`disabled` — that is why it does not come back after a reboot), then
`c10-pg` / `c10-redis` are recreated with the two commands in "Lane
configuration".

## Next item

**C10 is complete.** All ordered items (D2b, REC, F2, F3, F4) are DONE, and
`docs/tcdn-ai/C10_FINAL.md` is written; STATE.md §11 points at it. PR #89 stays
DRAFT and is not merged. The next action is a human review of C10_FINAL.md,
then the merge decision for the branch (F2 recommends one PR with the five
cumulative slices as review guides).

Backlog recorded while proving F1 (not started; one line each):

* `_error_code` should prefer a top-level `{"code": …}` before `detail`, so a P0
  `db_pool_exhausted` 503 is keyed by its code instead of its message.
* Run the D2 floor comparison at a client count that leaves idle parks (e.g. 15)
  to observe the reservation's effect; at 50 clients/20 workers it is 0.0 % on
  both sides (§5i).
* The soak's `_worker_plan` parks every honest worker under one account, and
  verification excludes the primary's owner, so every sample is lost (and
  mislabelled `verification_slot_busy`) unless cheater/pair accounts add
  owners. Add an honest-owner spread to the harness so coverage can measure
  dispatch at all (§5i D2c).
* `_schedule_verification` labels an owner-exclusion loss
  `verification_slot_busy`: `busy_slots` counts any reserved slot, including
  the primary's own, so "no candidate of another owner" is reported as "no
  free slot". Needs its own reason before the coverage number is quotable.
* The `verification_daily_cap` is per process when AI Redis is absent, so a
  30-min run with cheaters spends it on escalations and reports
  `daily_cap_reached` as the dominant loss reason (§5i S-a, 1898 of 2115).
* A deferred settlement cannot outlive its request's pool budget: its 5 s
  window task inherits the request's absolute deadline, so after the sleep
  every acquire fails and the job waits for the TTL sweep (measured in the
  D2b floor-OFF run: 27 deferred jobs expired with no measurement, 4 still
  `placed` at the end; sweep on a DB copy released all 4 holds). Not a money
  leak, but the R9 zero-output close never runs on that path (§5k).

## Lane results so far

| After | Full AI lane |
|---|---|
| Z2 fix (98c233f) | 1012 passed, 12 skipped, 0 failed (272.90 s) |
| D1 (222a5cc) | 1017 passed, 12 skipped, 0 failed (286.92 s) |
| D2 (c56af6e) | 1029 passed, 12 skipped, 0 failed (284.15 s) |
| X1 (e74d78b) | 1042 passed, 12 skipped, 0 failed (286.33 s) |
| X2 (0c57a33) | 1054 passed, 12 skipped, 0 failed (417.32 s) |
| X3 (fa61454) | 1065 passed, 12 skipped, 0 failed (365.95 s) |
| X4 (a0fdbc3) | 1071 passed, 12 skipped, 0 failed (516.93 s) |
| R9 (919d13a) | 1077 passed, 12 skipped, 0 failed (656.48 s) |
| STEP 0 Addendum 1 (3302f27) | docs only |
| C-PRIV first run (50efd9c tree) | 1093 passed, **3 failed**, 13 skipped (708.67 s) — see below |
| C-PRIV rerun (879b74b tree) | 1095 passed, **1 failed**, 13 skipped (766.78 s) — the X4 claim-theft test, see below |
| X4 first attempt (gather) | 1097 passed, **2 failed**, 13 skipped (912.68 s) — claim-theft 5/20 flake + dispatch-delay |
| X4 final (d963b74) | 1099 passed, **1 failed**, 13 skipped (921.56 s) — `test_a_canary_convicts_a_worker_whose_output_changed` (deferred re-probe, see below) |
| Canary obligations + pull restart fixes (eede4a5) | **1108 passed, 13 skipped, 0 failed** (976.82 s) |
| X5 HTTP fuzz + NUL fix (20aed3a) | first run: 1112 passed, **2 failed**, 13 skipped (1261.72 s) — both timing, root-caused (below) |
| X5 final (e96cc3b) | **1114 passed, 13 skipped, 0 failed** (1258.07 s) |
| F1-d (5738ecc) | **1129 passed, 13 skipped, 0 failed** (998.63 s) |
| F1-e (7a53e64) | **1131 passed, 13 skipped, 0 failed** (1105.40 s) |
| F1-f (4a6d8ac) | **1134 passed, 13 skipped, 0 failed** (1168.88 s) |
| F1-b + fuzz classification (1350bfe) | **1137 passed, 13 skipped, 0 failed** (1263.14 s) |
| P0 pool-wait budget | **1164 passed, 13 skipped, 0 failed** (1136.55 s); CI 19 pass / 4 skipping / ZAP pass (20m41s) |
| F1-c ledger index | **1140 passed, 13 skipped, 0 failed** (1198.89 s); CI 19 pass / 4 skipping / ZAP pass (18m43s) |
| Verification-receipt 500 + R9 cap (ed5df24) | **1143 passed, 13 skipped, 0 failed** (1328.42 s); CI 15 pass / 4 skipping / ZAP pass |
| Chaos classifier (4fc47e8) | **1144 passed, 13 skipped, 0 failed** (1098.15 s); CI 15 pass / 4 skipping / ZAP pass |
| Capacity codes + bounded storage probe (068cec4, 01ff2a4) | **1145 passed, 13 skipped, 0 failed** (1200.95 s); CI 15 pass / 4 skipping / 0 fail / ZAP pass |

### C-PRIV lane detail

The three failures in that run were not all product defects:

1. `test_ai_schema_contract.py::test_every_table_has_a_primary_key` — real:
   `ai_canary_probe_uses` had no primary key. Fixed in 50efd9c
   (`id BIGSERIAL PRIMARY KEY` plus an idempotent ALTER/DO block for databases
   that already have the table).
2. `test_ai_canary_live.py::test_fifty_canaries_over_pull_with_zero_transport_failures`
   — suspended=False after the 50-probe burst. The suspicion is the extra
   synchronous store round trip added to `_issue_canary_run` (use counting),
   which delays the re-probe that turns a first mismatch into a strike. Fix in
   50efd9c: the use row and counter now ride in `save_canary_run`'s single
   statement (a data-modifying CTE), so the dispatch path has the same round
   trips as before. **Not re-run locally** (see 3).
3. `test_ai_pull_redis_outage.py::test_redis_restart_past_park_ttl_recovers_every_phase`
   — `worker frame stream went idle` 503 after the container restart. This test
   stops and restarts `c10-redis`; the run was already under unusual load.
   **Not re-run locally** (see below).

The rerun of 1-3 was blocked: the Docker daemon on this host stopped
(`Cannot connect to the Docker daemon`; `systemctl is-active docker` →
`inactive`, no sudo, user-level `dockerd` refuses without root), so the
isolated PG/Redis containers could not be started. CI on 50efd9c — which runs
with real services — is **19 pass, 0 fail, 4 skipping, `tests` pass (2m48s),
ZAP pass (19m27s)**. The two live tests above therefore have no local green
run on this tree; that is recorded in the report as a limitation, not a pass.

### C-PRIV leftovers (this session, containers restored)

Docker was restarted (`systemctl unmask docker.socket docker.service` then
`systemctl start docker`), `c10-pg`/`c10-redis` brought up (`accepting
connections`, `PONG`).

* Full AI lane on the C-PRIV tree: **1095 passed, 1 failed, 13 skipped
  (766.78 s)**. Both previously-unverified live tests **passed** in that run:
  `test_fifty_canaries_over_pull_with_zero_transport_failures` and
  `test_redis_restart_past_park_ttl_recovers_every_phase`.
* Privacy suite with the private bank configured
  (`TCDN_AI_CANARY_BANK_FILE=/home/yatich/.tcdn-canary/canary_bank.json`):
  **16 passed in 8.15s**. Bank path is outside the repo (`readlink -f` says
  `OUTSIDE`), mode `0600`, owner `yatich`; contents never read or printed.
* The one failure was `test_another_node_cannot_take_the_handoff`, caused by the
  first version of the X4 fix (three concurrent lookups per claim); root-caused
  from `ai_audit_log` (`pull.early_fail`, reason `pull_no_frames`, 0.29-0.89 s
  after handoff, against that test's 0.2 s gateway idle window), 5/20 isolated
  failures, 0/8 at `879b74b`, 20/20 after the single-query resolver.
* 20 isolated runs each, on the final code:
  `test_redis_restart_past_park_ttl_recovers_every_phase` **19 passed, 1 failed**
  (503 `worker_stream_incomplete` after the container restart);
  `test_fifty_canaries_over_pull_with_zero_transport_failures` **11 passed,
  9 failed**. The 9 are one finding, not nine: a canary is only *confirmed*
  after a re-probe with a different probe, and a re-probe is deferred to the
  periodic loop when the worker is between parks (`canary.deferred`,
  reason `not_parked` — 38 of them in one 50-canary burst), so the node reaches
  1-2 confirmed failures instead of the 3 the test asserts. Open work for F1:
  either the tests wait for the deferral (bounded) or the confirmation path
  re-probes on the next park rather than on the next interval.

## CI on c7bec2c (X3 pushed)

`gh pr checks 89`: ruff check, ruff format + mypy, dependency-audit (green since
`f950413`), ai-store, container-scan, frontend-checks, fullstack-audit, fuzz,
gitleaks, sast, secret-scan, static-audit, storage-publicity, Semgrep OSS and
`tests`: **pass**. ZAP: still running when this was written (~20 min job).

## CI on 1fe0189 and 55c32e9 (R9 pushed)

`gh pr checks 89` on 1fe0189: 18 pass, 0 fail, 4 skipping (the live-only lanes),
`tests` pass (2m55s), **ZAP pass (19m42s)** — no pending checks left. The docs
follow-up 55c32e9 re-ran the suite: 18 pass, 0 fail, 4 skipping, **ZAP pass
(18m42s)**.

## CI on 50efd9c (C-PRIV pushed)

`gh pr checks 89`: **19 pass, 0 fail, 4 skipping** (the live-only lanes),
`tests` pass (2m48s), **ZAP pass (19m27s)** — no pending checks left.

## CI on f9bfab0 (X4 pushed)

`gh pr checks 89`: 18 pass, 0 fail, 4 skipping (the live-only lanes),
`tests` pass (2m52s), ZAP pass (19m29s) — no pending checks left.

## C11 closure — progress

Worktree `.worktrees/c11`, detached from `10997b7` (PR #89 tip). The shared
tree keeps its five uncommitted files untouched; `git grep movie_preload HEAD`
is 0 and every changed hunk there is additive over literals absent from HEAD, so
none of it can appear in `origin/main...HEAD`.

| item | state | evidence |
| --- | --- | --- |
| B1 background pool deadline | fixed, tests pass | `af49424`, `tests/test_ai_background_budget.py` (3), `tests/test_ai_deferred_close_deadline.py` (50 deferred closes) |
| B2 loss reason `no_distinct_owner` | fixed, test updated | `fc94e2f`, `tests/test_ai_redundant_execution.py` |
| B3 recovery = placeable-or-busy, parked separate | fixed, tests pass | `e76d826`, `tests/test_ai_soak_report.py` (19 passed) |
| B4 ci_local `TCDN_TEST_REDIS_CONTAINER` + compose/port overrides | in tree | `scripts/ci_local.sh` |
| B5 seven new break-test controls | in tree, run pending | `backend/scripts/break_tests.py` |
| B6 gitleaks classification | measured | 4 findings on all refs + 1 dangling commit; see C10_REPORT §B6 |
| B7 review guide | pending | |

### C11 final numbers

* Full AI lane at `fa6c81b`: **1151 passed, 13 skipped, 0 failed** (958.30 s).
* First lane run at `3d03097`: 1 failed — `test_a_verifier_owned_by_the_primary_operator_is_refused`
  expected `no_alternate_node`, the B2 label is `lost_sample` /
  `no_distinct_owner`; test updated, 20/20 isolated runs pass, full lane green.
* break_tests: 37/39 in the full run; the two re-paired controls proven with
  `--only` → **39/39**.
* S-b and S-a: both exit 0; numbers in `C10_REPORT.md` §C11.
* ci_local: `TCDN_TEST_REDIS_CONTAINER` added, `CI_LOCAL_COMPOSE_ARGS` /
  `CI_LOCAL_API_PORT` added. The cancel test: 20/20 isolated, 20/20 file order.
  Dispatch-delay test: 20/20 isolated, 19/20 file order before the fix (statistical
  failure, see report); fixed test passes the file 3/3 and in the lane.
* ruff check: All checks passed; ruff format app/ai + sdk: 52 already formatted;
  mypy-ai.ini: Success: no issues found in 52 source files;
  dead_code_audit: OK; check_lockfile: OK.
* gitleaks installed at `~/.local/bin/gitleaks` (8.28.0); all-refs scan: 4 findings.

### Open after C11

* Dispatch-delay `unknown job` at `service.py:3616`: 1 of 20 file-order runs
  after the fix (reproduced, class not captured). Not root-caused; isolation
  20/20 and the lane are green. Next item: capture the class in a failing run
  and fix the fixture or the claim-target path.

## C12 closure — progress

Worktree `.worktrees/c12` (detached from `77caf03`, PR #89 tip); the shared
tree keeps its uncommitted files untouched. Evidence summaries are now
committed under `docs/tcdn-ai/evidence/c11/SUMMARY.md` and
`docs/tcdn-ai/evidence/c12/`.

| item | state | evidence |
| --- | --- | --- |
| Z1b like-for-like + shedding fix | fixed `1e54544` + orphan sweep `bdb259b`; final S-b run in Z7 | `evidence/c12/Z1b-sb-compare.md` |
| Z2b late abort measurement | fixed `802515c`; 50×2 replica test passes; final S-a in Z7 | `evidence/c12/Z2b-late-measurement.md` |
| Z3 dispatch-delay `unknown job` | root cause test-side, fixed `3403ee6`; sweeper repro captured | `evidence/c12/Z3-dispatch-delay-unknown-job.md` |
| Z4 effect-size guard proof | done (5 ms FAIL, 2 ms PASS, clean PASS) | `evidence/c12/Z4-effect-size-guard.md` |
| Z5 fullstack-audit alternate ports + semgrep/trivy | done: fullstack 36 OK; semgrep 0; trivy 25 HIGH (base OS); Docker Hub blocked CI | `evidence/c12/Z5-audits.md` |
| Z6 STATE.md, C10_FINAL open notes, gitleaks owner list, npm | done (`d995958` lockfile; docs) | `evidence/c12/Z6-open-notes.md` |
| Z7 final gates + final S-a/S-b | in progress | lane at `d995958` running |
| A1-A4 `MULTI_MODEL_AUDIT.md` | done (report only, no build) | `MULTI_MODEL_AUDIT.md` |

### Z1 result

* C11 S-b anomaly explained: `attempts = ok + failed + retried`
  (1,178 + 3,618 + 7,718 = 12,514); the missing ~7,700 are retry attempts.
  Failures by code: `no_eligible_worker` 10,791, `pull_handoff_failed` 291,
  `Service is busy` 503 102, `APIConnectionError` 152.
* Root cause: `submit_gateway_measurement` settled inside the customer's
  request with its single 5-s pool budget; on a spent budget it raised
  `TimeoutError` after saving the measurement; `_settle_unmeasured_later`
  returned early when a measurement existed, so the job stayed `placed`, the
  30-s start watchdog failed it and struck the worker (`pull.backoff`,
  `pull.node_suspended` at 5 strikes). Same trigger present at the C10 base
  `ddce365` (4-min run: 18 strikes, 2 placed); a C11 follow-up made it a
  collapse. Fix: hand a budget-starved settlement to a task with its own
  budget and settle any still-`placed` measured job when the window closes.
* Tests: two new tests in `tests/test_ai_deferred_close_deadline.py` failed
  first (`TimeoutError`; `placed != settled`), pass after; 13 passed in the
  file with the gateway-authority suite.
* Lane at `15563b3`: first run 1152 passed / 1 failed /
  `test_a_receipt_after_a_pull_fail_is_refused` (test-side timing race: the
  gateway's 30-s idle timer can fail the job before `/pull-fail` arrives);
  **20/20 isolated runs pass**; rerun at `e9add61`: **1153 passed, 13 skipped,
  0 failed** (1125 s).
* S-b rerun at `e9add61` (`soak_1797452507_881311`): settled **5,235**
  (1,143 pre-fix; C10 baseline 7,525), failed 722, expired 1, open holds 0,
  ledger PASS, strikes 7 (was 38), suspended 0 (was 3), ok/min 412-581 for
  all 10 min, p50 first-token 1.933 s / total 2.966 s, Redis 87 max,
  0 `unknown` classes. Still open: 20 pool-shed 503s, 7 start-timeout strikes
  (none deferred/measured; 5 in a burst at load s 38), settled 30 % below
  C10 (the 4-min run at the base `ddce365` shows the same ~520/min rate).
* CI on `e9add61`: **external failures only** — GitHub runners could not pull
  Docker Hub images (`redis:7.4.2-alpine`, `python:3.11.9-slim`: "failed to
  fetch oauth token"), failing `tests` (3 redis-policy tests), `ai-store`,
  `container-scan`, `fullstack-audit`, ZAP; `dependency-audit` found 1 new
  npm moderate advisory beyond the baseline (frontend lockfile unchanged).
  Every non-Docker check passes (ruff check, ruff format + mypy, Semgrep,
  sast, secret-scan, static checks, storage-publicity, gitleaks pass,
  changes, Vercel Preview Comments).

### Z2 result

* The six capped jobs (3 S-b, 3 S-a): 5 settled at 0 output with no gateway
  measurement ever (gateway delivered nothing -> customer shortfall, the
  rule working); 1 (S-a `d130834db6174b8485d0f9f24d92c8be`) delivered 7
  frames/14 tokens measured 55 s after settlement (late measurement while the
  R9 5-s window closed) -> `capped_by_missing_measurement` defect class,
  flagged `gateway_measured_after_settlement`, open.
* Split added: `capped_by_customer_shortfall` (expected) and
  `capped_by_missing_measurement` (must be 0); test written first (failed
  with `KeyError`, 20 passed after); soak client now reads
  `chatcmpl-{job_id}` and content per chunk.
* Lane at `a3c5961`: **1154 passed, 13 skipped, 0 failed** (1032.57 s).
* `MULTI_MODEL_AUDIT.md` (A1-A4, report only) written; next item is **Z3**
  (reproduce the dispatch-delay `unknown job`, capture the class and ids,
  root-cause and fix), then Z4 effect-size proof, Z5 audits, Z6 docs, Z7
  gates + final S-a.


### Z1b/Z2b/Z3/Z4/Z5/Z6 results (2026-12-17)

* Z1b comparison (same shape/config, code diff `ddce365..556cf21`): ddce365
  settled 1,767 (Z1 `too_many_concurrent_jobs` 14,750, 138 strikes, 19/20
  suspended); tip settled 1,752, 0 strikes, 85 pool-shed 503s, **2 orphan
  holds** (ledger FAIL), drain 52.3 s. Collapse at minute 7: leaked park
  reservations after pool-shed failures (`pull.reservation_miss` 12.6k/14.8k/
  10.1k per minute 7-9 vs ~5k). Fix `1e54544` + orphan sweep `bdb259b`.
  5-strike burst audit: 5 jobs placed t=540.91-541.70 s, struck t=571.58-571.79 s
  (`_watch_pull_start` -> fail `pull_start_timeout` -> `_strike_delivered_start_timeout`,
  delivered=true claim_known=true), worker dropped handoff when pull-start ack
  failed during 540.1 s restart; 2 more at 620.32/620.81 via stale-unstarted
  sweep; 14 no-strike (delivered=false). Fix: pull-start retries transient
  errors inside 20 s; tests failed first.
* Z2b: job `d130834db6174b8485d0f9f24d92c8be` deferral close settled at 5 s;
  abort measurement landed at 60.1 s (gateway idle 60 s) -> flagged review.
  Fix `802515c`: wait for fresh consumer progress until idle deadline + 1 s.
  Tests failed first (`assert 0 == 14`), pass; 50+50 replica runs pass.
* Z3: 55 pre-fix file-order loops passed; a real canary sweeper sharing the
  lane DB reproduced `unknown job` on first run (class canary, job
  `2c2f86236d734a97b4d43af3fc024735`, node `node_ed4ca098da724ce387a880fe`);
  fix `3403ee6` (`_prepare` status `dispatched`, app override
  `TCDN_AI_CANARY_DISPATCH_BATCH=0`); 3/3 pass with sweeper active.
* Z4: guard `KS_ALPHA=0.01`, `KS_MIN_EFFECT_MS=5.0`; scratch 5 ms injection
  FAILS (shift 6.22/6.25 ms, p=0.0000); 2 ms injection PASSES (shift 3.26/2.63 ms,
  below 5 ms threshold, honest limit); clean PASS (shifts <=0.70 ms).
* Z5: fullstack-audit alternate ports PASS 36 OK / 0 FAIL (91 s; override
  outside repo); semgrep 1.182.1 exit 0, 0 findings; trivy 0.77.0 on
  `tcdn-backend:ci` exit 1, 25 HIGH / 0 CRITICAL in Debian 12 base packages,
  0 Python package vulns; ports 5432/6379 free, 9000 owned by `posta-posta-1`.
  CI not green: Docker Hub 429 remains; GHCR mirror + digest pin proposal in
  `evidence/c12/Z5-audits.md` (not applied). npm semver 7.8.5 -> 7.8.6
  lockfile-only (`GHSA-rfgr-cjwv-66j6`), `npm audit` 0.

### Z7 gates at `1e8b595` (2026-12-17, in progress)

* CI on `1e8b595`: all completed checks pass, including tests, ai-store,
  container-scan, dependency-audit, fullstack-audit, fuzz, static-audit,
  gitleaks, secret-scan, sast, and ZAP (19m55s). Docker Hub pulls worked in
  this run; earlier 429 failures did not recur.
* Local checks: full AI lane 1161 passed, 13 skipped, 0 failed (1408.54 s);
  ruff check/format clean; mypy-ai Success 52 files; dead_code_audit exit 0;
  check_lockfile OK; break_tests 41/41 controls proven (2 new C12 controls
  proven individually first via `--only`).
* Final S-b (600 s, 50 clients, 20 workers): 2,770 settled (e9 baseline 5,235;
  pre-fix 556cf21 1,752), 0 strikes/suspended, 0 open holds, duplicate
  counters 0, R9 `capped_by_missing_measurement=0`, deferred jobs 2,772 /
  measured 2,772 / closed without measurement 0. **Exit 1: ledger FAIL**
  (`job_totals_match_ledger`, `splits_exact`) on job
  `04c3cce959564d6e807b3176ebefc113`: deferred close settled at 14:35:57.798
  with `gateway_measurement_absent` (24 micro), then the late measurement
  settled it again at 14:35:58.164 (66 micro). `PostgresStore.settle_job`
  checks `job.status` only on the passed object and has no row lock/status
  guard, so two concurrent settles both post (second idempotency conflicts
  ignored) and overwrite job totals. Next item: fix concurrent settlement
  guard in `settle_job` (lock job row, skip if already settled) with failing
  test, then rerun S-b/S-a.
* Final S-a (1800 s, 15 clients, 20 workers): exit 0. attempts 11,819,
  ok 11,337 (11,343 settled jobs), failed 101, retried 381; 0 strikes;
  ledger PASS; open holds 0; duplicate customer exec/split/receipts 0;
  verification_reexecutions 109 (informational); R9 deferred 11,345 /
  measured 11,345 / closed without measurement 0 / capped_by_missing_measurement 0 /
  late flags 0 / zero-output closures 3; park recovery 7.2/0.8/15.7/4.3 s
  (all recovered); drain 2.2 s; coordinator RSS max 183 MB / 163 MB; Redis
  clients start 60, max 77, end 77. Error codes: APIConnectionError 75,
  worker frame stream idle 4, busy 4, no_eligible_worker 203,
  pull_handoff_failed 178, pull_store_unavailable 1, rate_limit_unavailable 17.
* Z7 not complete: S-b ledger race fix pending (see above); final S-b rerun
  needed after fix. CI on `0da86a9` (docs only) not yet watched.

### C13/Y1 double settlement (2026-12-17)

* Failing tests first (4/4 failed, `c13-y1-fail.log`): stale Memory/Postgres
  settle overwrote totals; concurrent store race left ledger 24 vs job 66;
  service deferred close vs late measurement overwrote totals.
* Fix in layers: `PostgresStore.settle_job` row lock + re-read status +
  existing-postings check; unique index
  `idx_ai_ledger_one_settlement_per_job_kind` on `(job_id, kind)` for
  settlement kinds; `MemoryStore.settle_job` stored-record authority.
* Two-process race harness: 200 runs per pair, 5 pairs, 0 double postings,
  0 totals mismatch, 0 jobs paid to >1 worker, ledger PASS all pairs
  (`c13-race-200.log`); one sweep-pair intermittent varchar(128) harness
  error, not traced yet.
* X2 suite gained 3 missing interleavings; C13 break control CAUGHT (1/1).
* Economic decision: keep `gateway_measured_after_settlement` flag with no
  second posting; correction (42 micro on job 04c3) is a billing-model
  decision, not implemented.
* Pending: scratch-worktree lock/constraint proofs, full lane on fix, push,
  CI, final soaks.
* Full AI lane after fix (test commit): 1168 passed, 13 skipped, 0 failed
  (1236.47 s). First lane failed 3 legacy detector tests that insert duplicate
  `job_compute` rows on purpose; adapted `test_ai_ledger_index.py` and
  `test_ai_soak_duplicate_counter.py` to simulate pre-index data, rerun green.
* Static gates: ruff check/format clean, mypy-ai Success, dead_code_audit
  exit 0, check_lockfile OK, secret scan --all-refs exit 0.
* Scratch proofs: constraint-only 4/4 pass (clean UniqueViolation catch), lock
  only 4/4 pass, neither (old ON CONFLICT DO NOTHING + guards disabled) 3
  failed.
* CI on code tip `1a4d753`: 19 pass, 4 skipping, 0 pending/fail (tests, ZAP
  included). First run failed SAST on new race script (`subprocess.run` with
  env DSN, false positive); fixed with inline `nosemgrep` on fixed argv, local
  semgrep exit 0, SAST passed on rerun. PR #89 remains DRAFT.
* C13 not finished. Next exact item: Y2 failing tests for orphan-hold sweep
  (mid-placement >60 s hold released; create_job after release; Postgres
  settle_job without open-hold guard), then fix both stores; then Y3 remaining
  gates (dark-boot lane, dark_boot_proof.sh, http_fuzz 2 seeds, route/admin
  counts, Docker import, break_tests 42+/42+, canary tests) and Y4 final soaks
  at final commit; Y5 trivy HIGH table + newer pinned base digest test; Y6
  STATE/C10_FINAL.
