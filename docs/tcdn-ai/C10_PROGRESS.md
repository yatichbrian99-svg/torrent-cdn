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

**C-PRIV — canary bank privacy** (Addendum 1, item 2). The committed canary
bank is public: the repo keeps only the mechanism plus synthetic fixtures, the
real bank lives in the DB registry loaded from a gitignored file by an
admin-only route/script, with rotation (retire/add, per-probe use count and
cooldown), parametric probes whose expected output is derived deterministically,
history scan for the old bank (treat it as burned), tests moved to synthetic
fixtures, soak seeding from the private file, re-measured indistinguishability,
a test that fails if a production canary prompt appears under `backend/` or
`docs/`, and a commit block on the private canary path.

Starting points measured this session, so the next one does not re-derive them:
`app/ai/canaries.py` holds 24 `CanaryProbeSpec` entries (48 lines each, all
plaintext prompts) as `CANARY_PROBES`; the only consumers are
`scripts/canary_register.py` (imports `CANARY_PROBES` and registers every probe
for a model) and the canary scheduling path, which selects uniformly from the
registry (`ai_canary_*` tables, `store.py` around the C8/V2b schema comment).
`tests/test_ai_canary_live.py` and `tests/test_ai_canary_schedule.py` exercise
the registry and the schedule; `tests/test_ai_verification_paths.py` §"canaries:
is the probe a fingerprint?" measures indistinguishability against
`TRAFFIC_CLASSES` and must be re-run against the new bank. The soak seeds
canaries through the same script, so the private-file loader is the single
change point.
Then the complete HTTP-level X5 (per-route fuzz table with per-route case counts
and every distinct non-4xx result), then F1-F4 (F1 carries D2's saturation
coverage number), then the X4 dispatch-delay distribution measurement (200
samples per run class) still listed as "not measured".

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

## CI on f9bfab0 (X4 pushed)

`gh pr checks 89`: 18 pass, 0 fail, 4 skipping (the live-only lanes),
`tests` pass (2m52s), ZAP pass (19m29s) — no pending checks left.
