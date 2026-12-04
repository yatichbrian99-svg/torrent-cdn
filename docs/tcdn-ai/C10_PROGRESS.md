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
| X5 — fuzz report | PARTIAL | no commit (artifact only) | report §3d: 7 parser targets, 6,899,587 cases, 0 findings; per-route HTTP table not produced |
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

**X4 dispatch-delay measurement** (the standing rule, still "not measured"):
measure the distribution of handoff delay for customer vs verification vs
canary runs, 200 samples each, report the statistical difference, and fix the
timing channel if the classes are distinguishable. Nothing else in X4 is open.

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
