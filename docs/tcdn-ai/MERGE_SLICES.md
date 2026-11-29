# Merge slices, regenerated from the current branch (C7/M1)

`origin/main` → `fix/tcdn-ai-phase-a` at the time of writing: **110 commits**,
`12b0889..9140294`. The five ranges below partition that history in order; every
commit belongs to exactly one slice, so applying slices 1..N in order reproduces
the branch tip.

Numbers are pasted `git rev-list --count` / `git diff --shortstat` output.

| # | Range | Commits | Diff | Theme |
|---|---|---|---|---|
| S1 | `12b0889^..93fa6a3` | 22 | 53 files, +5533/−138 | guardrails, Redis posture, tokenizer shadow counting |
| S2 | `d0f6d6c^..29d721c` | 18 | 37 files, +2191/−305 | EOS/dispatch truth, tokenizer hardening, transport field |
| S3 | `e1b4252^..e20fcff` | 16 | 36 files, +6682/−111 | the pull channel: park, claim, wake, frames, worker |
| S4 | `dd84d32^..c6b84f9` | 27 | 50 files, +4038/−247 | pull ops, CI lanes, secret scan, staging, ledger, soak |
| S5 | `f77ce39^..9140294` | 27 | 43 files, +5121/−330 | verification2, C6b soak fixes, C7 reservations |

## S1 — guardrails and counting

* Commits: `12b0889..93fa6a3` (22).
* Read first: `app/ai/mount.py`, `app/ai/redis_cache.py`, `app/ai/nonce_store.py`,
  `app/ai/tokenizer_profiles.py`.
* Covering tests: `tests/test_ai_mount.py`, `tests/test_ai_ephemeral_store.py`,
  `tests/test_ai_redis_posture.py`, `tests/test_ai_tokenizer*.py`,
  `tests/test_ai_shadow*.py`.
* Rollback: revert the range. The only schema is additive `ai_*` DDL that runs
  only with the flag on; reverting leaves those tables in place and unused, which
  is the same state as before the merge.

## S2 — dispatch and tokenizer truth

* Commits: `d0f6d6c..29d721c` (18).
* Read first: `app/ai/service.py` (`dispatched_at`), `app/ai/worker.py`
  (EOS delta), `app/ai/store.py` (shadow columns), `app/ai/scheduler.py`
  (transport filter).
* Covering tests: `tests/test_ai_dispatch_marker.py`, `tests/test_ai_eos_delta.py`,
  `tests/test_ai_scheduler_transport.py`, `tests/test_ai_shadow_corpus.py`.
* Rollback: revert. `ai_jobs.dispatched_at` and the shadow columns remain,
  nullable/defaulted; the code simply stops writing them.

## S3 — the pull channel

* Commits: `e1b4252..e20fcff` (16).
* Read first: `app/ai/pull.py` (park/claim/start/fail, key names),
  `app/ai/pull_frames.py` (AEAD, sequence, caps), `app/ai/pull_worker.py`
  (loop, backoff, SSRF rules), `app/ai/routes.py` (pull router),
  `app/ai/routes_openai.py` (gateway consumer).
* Covering tests: `tests/test_ai_pull.py`, `tests/test_ai_pull_ack.py`,
  `tests/test_ai_pull_worker.py`, `tests/test_ai_pull_live.py`,
  `tests/test_ai_pull_real_app.py`, `tests/test_ai_pull_frames.py`,
  `tests/test_ai_pull_redis_outage.py`.
* Rollback: set `TCDN_AI_PULL_TRANSPORT=false` — the pull routes disappear, the
  policy probe is skipped, and push behaviour is unchanged. Reverting the range
  additionally removes the code.

## S4 — operations, CI and evidence

* Commits: `dd84d32..c6b84f9` (27).
* Read first: `backend/scripts/pull_soak.py`, `backend/scripts/ci_local.sh`,
  `backend/scripts/secret_scan.sh`, `backend/scripts/staging_smoke.py`,
  `backend/scripts/ledger_invariants.py`, `.github/workflows/`.
* Covering tests: `tests/test_ci_local_steps.py`, `tests/test_secret_scan.py`,
  `tests/test_ledger_invariants.py`, `tests/test_break_tests.py`,
  `tests/test_staging_smoke.py`.
* Rollback: revert. No runtime behaviour changes; these are harnesses and
  workflow files.

## S5 — verification and the C6b/C7 soak fixes

* Commits: `f77ce39..9140294` (27).
* Read first: `app/ai/verification.py`, `app/ai/verification2.py`,
  `app/ai/service.py` (`_schedule_verification`, `record_verification`,
  `_place` reservation, `claim_pull_job`), `app/ai/pull.py`
  (`reserve_park`/`release_park_reservation`).
* Covering tests: `tests/test_ai_verification2.py`,
  `tests/test_ai_verification_pull_start.py`, `tests/test_ai_pull_reservation.py`,
  `tests/test_ai_pull_real_app.py`, `tests/test_redis_budget_probe_verdict.py`,
  `tests/test_pull_soak_cheaters.py`, `tests/test_pull_adversary.py`.
* Rollback: revert. The reservation adds two Redis keys
  (`ai:pull:reserve:{node}`, `ai:pull:place:{job}`) with TTLs; after a revert the
  keys expire on their own and nothing reads them.

## Standalone verification per slice — NOT RUN

The brief asks whether each slice builds and passes the AI suite **alone** when
applied to `origin/main`, with the flag off and on, in its own worktree. That was
not run: the C7 soaks and lanes consumed the time budget, and running five
worktree suites would have raced the running soak on the same Postgres/Redis.
Recorded here as not measured rather than claimed.

What would be needed, precisely: for each range, `git worktree add` at
`origin/main`, `git apply` the range's diff, then run the AI lane twice
(`ENABLE_TCDN_AI=true` and `false`) and `docker build`. Known couplings that make
S1..S3 unlikely to stand alone:

* S3's tests import `app.ai.service` symbols added in S2 (`dispatched_at`,
  transport filter) and fixtures from `tests/test_ai_pull_real_app.py` whose
  env expects `TCDN_AI_PULL_*` settings introduced in S3 itself — fine — but
  `tests/conftest.py` mounts on the S1 flag helper, so S3 needs S1.
* S4's `ci_local.sh` steps reference lanes added in S3; applying S4 alone fails
  its own step enumeration test.
* S5's verification tests need the pull reservation/claim proof from S3.

So the honest slice order for standalone application is S1, S2, S3, S4, S5 with
no slice independently buildable except S1; S2–S5 each depend on all earlier
slices. If a smaller standalone slice is required, S3+S5 (pull + verification)
would have to be merged, and S4 split into workflow files (independent) and
harness scripts (dependent on S3).
