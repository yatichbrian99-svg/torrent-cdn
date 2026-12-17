# Merge slices, regenerated from the current branch (F2)

`origin/main` → `fix/tcdn-ai-phase-a` at `d6e9bed`: **204 commits**,
`cef4b43..d6e9bed`. The five ranges below partition that history in order; every
commit belongs to exactly one slice. `origin/main` is the merge base
(`cef4b43`), so `12b0889^` is `origin/main`.

Numbers are pasted `git rev-list --count` / `git diff --shortstat` output.

| # | Range | Commits | Diff | Theme |
|---|---|---|---|---|
| S1 | `12b0889^..93fa6a3` | 22 | 53 files, +5533/−138 | guardrails, Redis posture, tokenizer shadow counting |
| S2 | `d0f6d6c^..29d721c` | 18 | 37 files, +2191/−305 | EOS/dispatch truth, tokenizer hardening, transport field |
| S3 | `e1b4252^..e20fcff` | 16 | 36 files, +6682/−111 | the pull channel: park, claim, wake, frames, worker |
| S4 | `dd84d32^..c6b84f9` | 27 | 50 files, +4038/−247 | pull ops, CI lanes, secret scan, staging, ledger, soak |
| S5 | `f77ce39^..d6e9bed` | 121 | 105 files, +25819/−626 | verification, C6b/C7 soak fixes, C8/C9 adversarial and C10 proof work |

S5 is much larger than it was when this document was written: C8, C9 and C10
all extended the verification/soak theme, and their commits are contiguous with
it. Splitting S5 at C9 or C10 would give six or seven slices, not five.

## Standalone verification per slice — RUN, measured

Method: `git worktree add --detach .worktrees/f2-sN origin/main`, then
`git apply --check /tmp/c10-evidence/slices/SN.patch`, where `SN.patch` is
`git diff <range>` for that slice. The AI suite was run from
`<worktree>/backend` with the main worktree's venv, isolated PG 55432 / Redis
56379, `TCDN_AI_ENVIRONMENT=development`, and the flag on or off.

| Slice | Applies to `origin/main` | AI suite, flag on | AI suite, flag off |
|---|---|---|---|
| S1 | **yes** | **753 passed, 5 skipped, 0 failed** (75.88 s) | 9 failed, 627 passed, 119 skipped (49.41 s) |
| S2 | no | — (does not apply) | — |
| S3 | no | — | — |
| S4 | no | — | — |
| S5 | no | — | — |

### Why S2–S5 do not apply

Each slice's diff is computed against its own parent, which already contains
every earlier slice. `git apply` reports the missing pieces directly:

```
S2: app/ai/chat_templates.py: No such file or directory   (added by 95cb71e, S1)
    app/ai/mount.py: No such file or directory            (added by 8a1728b, S1)
    patch failed: app/ai/gateway.py:462, routes.py:50, service.py:319
S3: patch failed: app/ai/config.py:180, gateway.py:501, routes.py:554, scheduler.py:41
    app/ai/mount.py: No such file or directory
S4: patch failed: app/ai/config.py:200, gateway.py:511, routes.py:17
    app/ai/pull.py, app/ai/pull_frames.py: No such file or directory  (S3)
S5: patch failed: app/ai/config.py:171, gateway.py:408, routes.py:15
    app/ai/pull.py, app/ai/pull_frames.py, app/ai/pull_worker.py: No such file or directory
```

So the commits that must move with S2 are all of S1, with S3 all of S1–S2, with
S4 all of S1–S3, and with S5 all of S1–S4 — the slices share `config.py`,
`gateway.py`, `routes.py` and `service.py` line-for-line, and each later slice
imports files the earlier ones create.

### S1 flag-off: 9 named failures

`test_ai_ephemeral_state.py::TestProductionGate::test_boot_is_refused_without_redis_or_opt_in`,
`test_ai_status_surface.py::TestPublicStatus::test_the_public_payload_does_not_carry_the_store_posture`,
`TestAdminPosture::test_the_admin_route_returns_the_posture_and_counts`,
`TestAdminPosture::test_the_admin_route_refuses_without_an_admin_session`,
`test_ai_store_outage_surface.py::TestAdminSurvivesRedisOutage::test_a_real_admin_session_reaches_the_store_posture_with_redis_down`,
`TestWebhooksSurviveRedisOutage::test_the_ai_credit_webhook_is_not_503_with_redis_down`,
`test_ai_tokenizer_profiles.py::test_mount_refuses_with_an_error_when_the_wheel_is_missing`,
`test_ai_tokenizer_profiles.py::test_present_wheel_mounts_normally`,
`test_ai_tokenizer_shadow.py::TestAdminSurface::test_the_report_is_admin_only_and_carries_the_bar`.

These assert AI surfaces that only exist with the flag on (for example
`assert 404 in {401, 403}` at `tests/test_ai_tokenizer_shadow.py:320`), and in
S1 they are not skipped when the flag is off. The same nine are not failures at
the tip: run against `d6e9bed` with `ENABLE_TCDN_AI=false` the selection gives
**3 passed, 8 skipped**, so the skip guards for that surface arrive after S1.
Recorded as measured: S1 stand-alone is green with the flag on and red with the
flag off for that reason.

### Cumulative diffs (the alternative that does apply)

`git diff origin/main <slice tip>` applies to `origin/main` for every slice:

```
S2 cumulative (origin/main..29d721c) applies
S3 cumulative (origin/main..e20fcff) applies
S4 cumulative (origin/main..c6b84f9) applies
S5 cumulative (origin/main..d6e9bed) applies
```

## Recommendation

**One PR with the five slices as review guides**, using the cumulative diffs
(`origin/main..S1`, `origin/main..S2`, …). S1 can stand alone; S2–S5 cannot
without re-cutting them so that each is cumulative, which changes their diffs
and means the branch is merged once regardless. A re-cut into fewer, larger
slices (S1+S2, S3, S4, S5) would still leave S4 and S5 dependent on S1–S3, so
it buys nothing. Do not merge S1 alone and then the rest: S1 changes AI mount,
Redis and tokenizer behaviour that S2's tests assume, and the flag-off suite
would be red at that intermediate point.

Not measured: AI-suite lanes for S2–S5 (their patches do not apply), and the
full flag-off suite at the tip (only the nine-test selection was run against
it). Both are stated as not run rather than claimed.

## C11 — the recommendation stands, with the review guide

C11 accepted the recommendation above: **one PR, five cumulative review-guide
diffs**, no re-cut. `docs/tcdn-ai/REVIEW_GUIDE.md` is the reviewer's entry point
(order, security-critical functions, exact reproduction commands). The slice
ranges are unchanged; S5 now also contains the C11 commits (background pool
budget, `no_distinct_owner`, the recovery definition, seven break-test controls,
the ci_local container/port fixes).
