# Enabling `ENABLE_TCDN_AI` — one ordered gate list (C7/M3)

**Status: nothing here is applied.** `render.yaml` is unchanged, staging runs the
AI surface with pull off, and this branch is a draft. Every gate below is either
*past evidence on this branch* (with the file that records it) or an **owner
action** that cannot be done from this machine.

The order matters: a later gate assumes the earlier one passed in the same
environment. Gates marked **staging** must pass first; **production** gates
repeat the same check against production resources.

## G0 — Code and CI (both environments)

1. PR #89's required checks are green on the final commit: AI lane (flag on,
   real Postgres + Redis), flag-off dark-boot lane, `ci_local.sh`, ruff, mypy,
   dead-code audit, lockfile, Docker build + import, canary, break-tests,
   secret scan `--all-refs`, `dark_boot_proof.sh`. Evidence:
   `docs/tcdn-ai/VERIFICATION_REPORT.md` (C7 section).
2. Pre-push secret scan passes on the branch as pushed (`git log` must show the
   scan gate ran; the hook is `scripts/prepush_secret_scan.sh`).
3. No open security finding from the C7 adversarial pass rated high or critical
   (Part 3 table; mediums either fixed or explicitly accepted with a reason).

## G1 — Staging resources (staging only)

4. A second Key Value instance `torrentcdn-staging-pull-redis` exists with
   `maxmemoryPolicy: noeviction` (**owner**; `render.staging.yaml` is not changed
   by this branch).
5. `TCDN_AI_REDIS_URL` points at it; `REDIS_URL` still points at
   `torrentcdn-staging-redis`. **Owner.**
6. `TCDN_AI_PULL_TRANSPORT=true`, `TCDN_AI_REDIS_MAX_CONNECTIONS=50`, and
   `TCDN_AI_PULL_PARK_POOL_SIZE` chosen so `2*pool*WEB_CONCURRENCY + 10 <= 50`
   per instance **and** the sum over instances fits the plan's allowance (free
   plan: 7 per instance across two instances = 48). **Owner.**
7. Boot log contains no refusal naming `TCDN_AI_REDIS_URL`,
   `TCDN_AI_REDIS_MAX_CONNECTIONS`, `TCDN_AI_PULL_PARK_POOL_SIZE` or
   `TCDN_AI_REDIS_NOEVICTION_ACK`. **Owner** (paste the log line).
8. `TCDN_AI_REDIS_NOEVICTION_ACK` is **unset** unless `CONFIG GET
   maxmemory-policy` was refused by the provider; if set, the boot log records it
   as an operator assertion. **Owner.**

## G2 — Staging behaviour

9. One pull worker parked against staging
   (`scripts/ai_worker.py --transport pull`), then the web service scaled to two
   instances. **Owner.**
10. `backend/scripts/staging_smoke.py` ends `RESULT: PASS — 9/9 steps passed`,
    including the `pull job` step which requires `pull_runtime`, a parked pull
    worker and **no healthy push worker**; `ai_jobs.transport` for that job is
    `'pull'`. **Owner** (paste the summary line).
11. Park/kill drill: killing a worker mid-park produces `pull_capacity` only
    when the instance's park budget is held, and the killed worker's replacement
    parks again (no job is re-offered to the same claim). **Owner.**
12. `ledger_invariants.py` against staging passes (`RESULT: PASS`). **Owner.**
13. A 10-minute soak with the staging shape (two processes, the chosen pool,
    20 workers, chaos on) shows no `pull_handoff_failed` other than worker kills,
    and **no strike or suspension on a node that was not killed** (C7/B3
    classification; `docs/tcdn-ai/VERIFICATION_REPORT.md` §1).

## G3 — Verification and billing truth (both environments, staging first)

14. `/api/ai/v1/status` shows the verification sampler on with a non-zero
    eligible fraction, and `ai_verifications` rows are being written in staging.
    Evidence of the measured fraction: `docs/tcdn-ai/LIMITATIONS.md` (C7/C2).
15. Seeded requests remain **ineligible** for sampling until the honest-mismatch
    measurement has been made on two real Ollama instances; if the measured
    mismatch is zero, enabling sampling for seeded requests is a separate,
    reviewed change (**not in this branch**).
16. No `overclaim` or `mismatch` event on an honest node in the staging soak
    (`ai_nodes.overclaim_events = mismatch_events = 0` for every non-cheater).

## G4 — Production

17. `render.yaml` change reviewed and approved by the owner: production gains
    `ENABLE_TCDN_AI`, **its own** pull Key Value instance with `noeviction`, and
    its own pool arithmetic (`2*pool*WEB_CONCURRENCY + 10 <= 50`). **Not in this
    branch.**
18. Production boot log passes the same G1.7 check, with production keys from the
    platform secret store (`scripts/secret_scan.sh --all-refs` clean).
19. Production `staging_smoke.py --base-url <prod>` equivalent run with a
    production-issued key, ending `RESULT: PASS` (the script is environment
    agnostic; the owner runs it once against production with a test account).
20. Rollback rehearsed in staging: `TCDN_AI_PULL_TRANSPORT=false` removes the
    pull routes and skips the probe, and `ENABLE_TCDN_AI=false` removes the AI
    surface without dropping tables. **Owner.**
21. A named on-call owner and the alert thresholds exist for
    `pull_handoff_failed`, `pull_capacity`, `pull_store_unavailable` and
    verification `inconclusive` rate. **Owner.**

## What remains PARTIAL after G4

* P1 6.1 verification: honest-mismatch across two Ollama instances is **not
  measured** on this branch, so seeded requests stay unsampled and the eligible
  fraction is whatever the C7 re-measurement recorded (LIMITATIONS.md).
* No lease/requeue protocol: a pull job is at-most-once after claim.
* No confidential tier on pull; gateway mode is standard tier only.
* Same-owner collusion is unverifiable by design; the C7 soak quantifies how much
  of a colluding pair's work escapes (VERIFICATION_REPORT.md §2).
