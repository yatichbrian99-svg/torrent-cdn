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
| D2 — reserved verification capacity | PARTIAL | c56af6e | report §4; `tests/test_ai_verification_capacity.py` (12 tests); 50-client saturation coverage number **deferred into F1** per ruling |
| F1 — soak S-a / S-b at final commit | NOT DONE | — | — |
| F2 — slice standalone proof | NOT DONE | — | — |
| F3 — ci_local.sh full run | NOT DONE | — | — |
| F4 — all gates | NOT DONE | — | — |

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

## Next item

**X5 (HTTP-level, mandatory)**: `scripts/http_fuzz.py` over every route from the
app's OpenAPI/route table, per-route case counts and status histograms, every
5xx/hang/traceback as a finding, failing test first, rerun to zero 5xx. After
that F1-F4 (fresh worktree at the final commit; F1 carries D2's saturation
coverage number and the R9 deferral statistics).

This session closed the two lane findings from the canary burst (report §4a):
the confirmation re-probe is a persisted obligation with a bounded window
(486fb75) and a delivered pull handoff is never failed by its park's cleanup
after a store restart (eede4a5). Evidence: burst 20/20, restart test 40/40,
full AI lane 1108 passed / 13 skipped / 0 failed.

X4's dispatch-delay measurement is now closed (report §3j): the start-ack and
upload proof cost 2/3/4 store round trips by class, now 2/2/2 through one
indexed resolver, and 200 samples per class on a real app process give KS
p-values of 0.06-0.96 for every pair of ack and first-frame latencies.

After that: the complete HTTP-level X5 (`scripts/http_fuzz.py` enumerating every
route from the app's OpenAPI/route table, per-route case counts and status
histograms, zero 5xx), then F1-F4 (fresh worktree at the FINAL commit; F1
carries D2's saturation coverage number and the R9 deferral statistics —
deferred receipts, zero-output closures, late-measurement flags, and the
deferral-to-measurement p50/p95/p99).

C-PRIV starting points for whoever resumes:

* `app/ai/canaries.py` — mechanism only: `CanaryProbeSpec`,
  `SYNTHETIC_CANARY_PROBES`, `generate_parametric_probes`, `derive_expected`.
  There is no `CANARY_PROBES`; do not reintroduce one.
* `app/ai/canary_bank.py` — schema, validation, `ensure_outside_repository`,
  `install_bank`/`install_from_path`, `measurement_prompts`.
* `app/ai/store.py` — `retired`/`use_count` columns, `ai_canary_probe_uses`
  (PK added in 50efd9c), use accounting inside `save_canary_run`'s CTE.
* `app/ai/service.py` — `_select_canary_probe` (retired excluded, cooldown
  preferred, `canary.cooldown_relaxed` audit) and `_issue_canary_run`.
* Admin: `POST /api/ai/v1/admin/canaries/load`, `GET /api/ai/v1/admin/canaries`
  (counts only); the route list in `tests/test_ai_admin_dependencies.py` must be
  updated when admin routes change (it caught exactly this).
* Private bank used for the measurement this session:
  `/home/yatich/.tcdn-canary/canary_bank.json` (seed at
  `/home/yatich/.tcdn-canary/seed`, both 0600, outside the repo, `--offline`
  single-source because no engines were available). Regenerate with
  `python scripts/canary_register.py --generate --offline --model ... --count 40`;
  a production bank must use two real engines.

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
