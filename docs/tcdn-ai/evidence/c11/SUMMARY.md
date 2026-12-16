# C11 evidence summary (branch `fix/tcdn-ai-phase-a`, tip `77caf03`)

Full logs and JSON stay outside the repository (`/home/yatich/c11-evidence/`);
this file carries the numbers only. No secrets or credentials are included.

## Gates at `fa6c81b` (last code commit of C11)

* Full AI lane: **1151 passed, 13 skipped, 0 failed** (958.30 s).
* `break_tests.py`: 37/39 in the full run; the two re-paired controls proven
  with `--only` -> **39/39**.
* ruff check: pass; ruff format (app/ai + sdk): 52 files formatted; mypy-ai.ini:
  Success, no issues in 52 source files; dead_code_audit: OK; check_lockfile: OK.
* gitleaks 8.28.0 at `~/.local/bin/gitleaks`; all-refs scan: 4 findings.
* CI on `77caf03`: all checks pass including ZAP.

## S-b (600 s, 50 clients, 20 workers, verification 8 %, temperature 0, full chaos)

Source: `/home/yatich/c11-evidence/c11-s-b.json`, DB `soak_1797287051_d99187`.

| metric | value |
| --- | --- |
| attempts | 12,514 |
| ok | 1,178 |
| failed (final) | 3,618 |
| retried | 7,718 |
| settled (DB) | 1,143 |
| failed (DB) | 338 |
| expired (DB) | 22 |
| open holds | 0 |
| ledger invariants | PASS (3,431 postings; 1,143 jobs match; 0 orphan holds) |
| first-token p50 / p95 / p99 | 3.118 / 5.263 / 6.648 s |
| total p50 / p95 / p99 | 4.563 / 6.006 / 7.616 s |
| Redis clients max | 86 |
| coordinator RSS first -> last (kB) | 117,504 / 117,008 -> 172,992 / 140,352 |
| worker jobs | 1,191 |
| heartbeat failures | 30 (ConnectError) |
| canary runs | 10, all passed (no failed canary) |
| verification coverage | sampled 115, completed 0, lost 115 (`no_distinct_owner`) |
| park recovery | coordinator_restart 15.3 s placeable / 25.3 s parked; worker_kill 15.3 / 25.3 |
| deferrals | deferred 1,181, measured 1,175, closed without measurement 6, zero-output closures 3, late flags 0 |
| R9 capped below receipt | 3 jobs, honest 3 (see C12/Z1 and Z2) |
| `pull.start_timeout_strike` | 38; `pull.backoff` 31; `pull.node_suspended` 7 (3 nodes) |

Errors by code: `no_eligible_worker` 10,791; `pull_handoff_failed` 291;
`Service is busy — please retry in a moment.` 102; `APIConnectionError:
Connection error.` 152. Total failed attempts 11,336 = 3,618 + 7,718.

This S-b collapsed after ~4.5 minutes (see `evidence/c12/Z1-sb-anomaly.md`).

## S-a (1,800 s, 15 clients, 20 workers, verification 8 %, temperature 0, full chaos, 6 owners, 3 cheaters, 1 colluding pair)

Source: `/home/yatich/c11-evidence/c11-s-a.json`, DB `soak_1797287673_3e255a`.

| metric | value |
| --- | --- |
| attempts | 26,393 |
| ok | 26,173 |
| failed (final) | 67 |
| retried | 153 |
| settled (DB) | 26,177 |
| failed (DB) | 120 |
| open holds | 0 |
| ledger invariants | PASS (78,817 postings; 26,177 jobs match; 0 orphan holds) |
| first-token p50 / p95 / p99 | 0.409 / 0.694 / 0.886 s |
| total p50 / p95 / p99 | 0.561 / 0.936 / 1.167 s |
| Redis clients max | 80 |
| coordinator RSS first -> last (kB) | 115,324 / 115,392 -> 170,332 / 156,344 |
| worker jobs | 26,525 |
| heartbeat failures | 30 (ConnectError) |
| verification coverage | sampled 2,087, completed 84, lost 60 (`verification_no_park` 18, `verification_slot_busy` 42) |
| park recovery (event: placeable / parked s) | worker_kill 3.6 / 3.6; worker_kill 6.3 / 6.3; coordinator_restart 15.3 / 25.3; worker_kill 7.3 / 7.3 |
| deferrals | deferred 26,177, measured 26,175, closed without measurement 2, zero-output closures 3, late flags 1 |
| R9 capped below receipt | 3 jobs, honest 3 (2 no measurement, 1 late measurement) |

Errors by code: `pull_handoff_failed` 101; `no_eligible_worker` 52;
`APIConnectionError: Connection error.` 36; `rate_limit_unavailable` 12;
`Service is busy — please retry in a moment.` 11; `pull_frame_store_unavailable`
5; `pull_store_unavailable` 1; `APIError: the pull frame store is unavailable`
1; `APIError: worker frame stream went idle` 1.

## C11 changes in the tree (one commit each)

`af49424` B1 background pool deadline; `fc94e2f` B2 loss reason
`no_distinct_owner`; `e76d826` B3 recovery definitions; B4 ci_local
`TCDN_TEST_REDIS_CONTAINER` + compose/port overrides; B5 seven new break-test
controls; B6 gitleaks classification; B7 review guide.
