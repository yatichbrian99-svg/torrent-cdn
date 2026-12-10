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
| F1 prep — soak aggregates R9 deferrals, D2 coverage, per-event parks recovery | DONE | 9e3486e | `tests/test_ai_soak_report.py` (8 tests), `tests/test_ai_gateway_measurement_authority.py::test_a_deferred_receipt_is_audited_with_its_window`; lane 1123 passed |
| F1-a finding — an aborted handoff bills zero output for an honest worker | DONE | e2cf522 | report §5a; 3 exit paths × 50 runs on two replicas, all green, ledgers PASS; lane 1126 passed; CI 19 pass + ZAP 18m48s |
| F1-f — a worker's unauthentic frame was a 400, so SDKs never retried | DONE | 4a6d8ac | report §5d; `tests/test_ai_pull_gateway.py` (6 passed), `tests/test_sdk_store_outage_retry.py` (9, 2 new); lane 1134 passed; API.md retry table |
| F1-e typing repair (mypy on the streaming wrapper) | DONE | f524af9 | CI ruff-format+mypy job was red on 7a53e64; `mypy --config-file mypy-ai.ini` clean (52 files) |
| F1-e — a stalled reader pinned a request, a worker stream and a hold | DONE | 7a53e64 | report §5c; `tests/test_ai_gateway_stalled_reader.py` (2 tests, 50 runs across two replicas: 50/50 measurement + EOF + settled + no open hold; fairness 429/200); lane 1131 passed |
| F1-b — D2 coverage unreadable at temperature 1.0 (`skipped_nondeterministic` 1312/1312) | DONE | cd889e4 | report §5e; `tests/test_ai_soak_report.py` (14 passed, 3 new; fail-first 3 failed/11 passed on the parent); `--temperature` default 0.0, eligible/skipped split, loud failure |
| F1-b lane finding — fuzz counted an over-limit header's closure as a lost connection | DONE | 1350bfe | report §5e addendum; 20 isolated seeds: 19 clean, 1 run with a 20 s timeout on one health route (harness capacity, 0 5xx) |
| F1-c — canary stats absent without `--canaries`; detection run still owed | OPEN | — | report §5 |
| F1-d — 3 `APIError` failures classified `unknown` | DONE | 5738ecc | report §5b; `tests/test_ai_soak_report.py` (3 new, 11 total), lane 1129 passed; CI 19 pass + ZAP 18m47s |
| F1 — soak S-a / S-b at final commit | PARTIAL | — | report §5 (S-a attempt 1 pasted: 0 5xx, holds 0, duplicates 0/0/0, ledger PASS, parks recovery 16.3/29.6/25.5/6.4 s; not a pass: F1-a) |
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

**F1-c** — the detection run. Load the private canary bank from its path outside
the repo (generate a fresh one into that path if missing; the path goes in the
report, the content never does), run the canary schedule on its DEFAULT setting
with 20 workers: 3 solo cheaters on separate owners forging identical text, 1
intermittent 20 % cheater, 1 colluding same-owner pair, aged eligible owners, and
the owner gate ENABLED. Paste the canary tallies (issued / passed / failed /
transport-failed / unverifiable_for_confirmation) and the detection table in
report §5. Pass: every solo cheater convicted by canary confirmation within the
derived bound, honest penalties 0, suspended honest nodes 0.

After F1-c: the full-duration proof runs from a fresh worktree at the FINAL
commit (S-a 30 min / 15 clients / full chaos, S-b 10 min / 50 clients, and the
two D2 50-client runs with the reserved floor on and off), then F2 (five slices
standalone on origin/main), F3 (`scripts/ci_local.sh`), F4 (all gates), and
`docs/tcdn-ai/C10_FINAL.md` + STATE.md.

F1-a (§5a), F1-d (§5b), F1-e (§5c), F1-f (§5d) and F1-b (§5e) are done, each
with a full-lane run of zero failures, a secret scan and a watched CI (19 pass,
4 skipping, ZAP pass).

