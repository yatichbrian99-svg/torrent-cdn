RESUME: Phase C10, from a clean slate. You lost the spec; this message is the full spec. Do not ask which item to do next and do not stop to ask. Work in the order below until done or until you run low on context.

STEP 0 (before any other work): write this entire message verbatim into docs/tcdn-ai/C10_SPEC.md and commit it ("Persist the C10 spec"). Maintain docs/tcdn-ai/C10_PROGRESS.md, a table of every item (Z1, Z2, Z3, X1-X5, D1, D2, F1-F4) with DONE / PARTIAL / NOT DONE, the commit hash, and where the pasted evidence is; commit it after every item. If you ever run low on context, update C10_PROGRESS.md, push, and end your turn by saying exactly which item is next. Read both files first in any new session.

GROUND RULES: branch fix/tcdn-ai-phase-a, PR #89 stays DRAFT. No merge, no render.yaml/flag/deploy-config changes. NEVER print credential/.env/key content. Do NOT touch local stashes, deploy/mailflare/*, or the uncommitted docker-compose.yml edit. Soaks and long tests run from a separate worktree of a fixed commit on isolated Postgres/Redis containers and ports. Every number must be pasted tool output, else "not measured". One commit per item, failing test first, per-commit worktree verification, pre-push secret scan on, watch CI after each push. Payments, multi-model work, new features: out of scope.

"FULL AI LANE" means: all tests/test_ai_*.py plus tests/test_sdk_store_outage_retry.py with TEST_POSTGRES_URL and TEST_REDIS_URL set to real isolated containers and the AI flag on, expected roughly 990 passed and about 12 skipped. A run showing hundreds of skips means the lanes were not attached: it does not count. Run the full lane after EVERY code change. A flaky test is a finding: run it 20 times and root-cause it, do not rerun-until-green.

DEFINITION OF DONE: an item is DONE only if the test or attack for exactly that item exists in the repo and its pasted output is in the report. Other tests passing do not count. No relabelling. If blocked, say why and what is needed.

## Z: stop-the-line, first
Z1. The soaks reported "duplicate executions: 20" (earlier soaks showed []). Paste how pull_soak.py computes it. From the retained soak database (or a short reproduction soak) determine whether any CUSTOMER job was executed more than once: per job_id, the count of distinct pull claims, claim_ids, start-acks, frame uploads by distinct nodes, worker-signed receipts and settlement postings; and whether the 20 are verification/canary runs counted as duplicates through shared ids. Report job ids, nodes, timeline, root cause. If any customer job executed twice or paid two workers: critical, failing test first, fix, prove with a soak. If it is a counter bug: fix the counter so it separates customer duplicates (must be 0) from verification re-executions (expected) and assert both in the soak report.
Z2. You committed 6188e71 (customer receipt route now accepts verification and canary receipts) and 03a8e63. Review your own change adversarially: paste the diff of the route, state exactly what a worker can now do that it could not before, and attack it (verification receipt for a customer job id, customer receipt submitted as verification, canary receipt replay, receipt from a node not assigned, cross-account job ids). If the route-merge creates any confusion path, revert to separate routes. Also root-cause every remaining distinct "receipt submission failed" cause from a soak, by status code and body, with failing tests for real defects.
Z3. ZAP result and the CI table for the last pushed commit.

## X: hostile-input and money-path work (original labels)
X1. Header/body injection at below-capacity load with a free worker: CRLF/NUL/bidi in prompt, model and user fields; assert response headers, logs and Redis keys contain no injected content. Double-settle replay (receipt, settle, pull-fail) on a really completed job: balances and ledger unchanged.
X2. Money races with real concurrency across TWO uvicorn processes on real PG+Redis: double-settle race, refund vs settlement, pull job presented as push, receipt for an expired job, receipt for another node's job, negative/zero/overflow token and amount fields, overclaim receipts, concurrent receipts from two replicas, verification receipt to the customer route and the reverse. After each batch run scripts/ledger_invariants.py and paste it.
X3. Hostile coordinator vs the worker pull loop: huge payloads, bad tickets/signatures, expired tickets, endless 204/503, redirects to loopback/metadata addresses, slow bodies, invalid frame framing, the same job sent twice. Assert caps, timeouts, SSRF rules, no execution of unsigned/expired/duplicate tickets, bounded backoff.
X4. Verification-path attacks: a worker learning a job is verification (envelope, timing, id shape, the 300 s verification ticket TTL as a tell), receipts for unassigned verification jobs, replay, forging another verifier, stealing another node's claim or reservation, griefing by holding reservations.
X5. Fuzz every string/number the gateway, pull, canary, verification and admin routes accept (model, ids, headers, unicode, huge ints, nested JSON, duplicate keys, truncated bodies). Report case count per route and every distinct failure; any 500 is a finding; failing test first for each fix; severity per finding.

## D: detection that does not depend on luck
D1. Deterministic canary schedule: every node probed at least once per interval with jitter by schedule, persisted next_due per node, missed probes retried at the next park. Report the default interval and the derived worst-case detection latency bound. Tests: every node probed within the bound under no load; a cheater always probed.
D2. Reserved verification capacity: configurable floor (default 10% of parked slots, minimum 1) that customer placement cannot take and only verification/canary can use, and the reverse so verification cannot starve customers. Tests, plus the coverage metric (completed/sampled with loss reasons) before and after under saturation at 50 clients.

## F: proof at the final commit (last)
F1. Fresh worktree at the FINAL commit, isolated containers: S-a (30 min, 15 clients, full chaos) and S-b (10 min, 50 clients), verification on at 8%, canaries on the default schedule. Pass: zero 500s, zero connection errors, parks recover after every chaos event with measured recovery time per event, open_holds 0, customer duplicate executions 0, ledger invariants ok, suspended honest nodes 0, honest penalties 0, failures only under stable codes with named causes. Explain the earlier 6386 no_eligible_worker and 693 handoff failures after the coordinator restart: how long until parks recovered?
F2. Slice standalone proof: apply each of the five slices to origin/main in its own worktree, run the AI suite flag-off and flag-on on isolated containers. If not standalone, name the commits that must move and recommend re-cutting or one PR with the slices as review guides.
F3. scripts/ci_local.sh runs every step locally on isolated containers/ports; paste the full result.
F4. All gates pasted: full AI lane as defined above (zero failures), flag-off dark-boot lane, ruff check/format, mypy-ai.ini, dead_code_audit, check_lockfile, Docker build+import, route-tree/admin enumeration, canary tests, break_tests (add controls for the conviction rule, canary schedule, lane reservation, duplicate-execution guard), secret scan --all-refs, dark_boot_proof.sh.

## Do NOT
No multi-model work, payments/payouts, P2P weights, confidential tier, billing math changes, lease/requeue, seed acceptance, per-model suspension scope.

## Report format
1. Part 0 table (every item by original label)
2. Z1-Z3 root causes with pasted evidence
3. X1-X5 attack table (attack, result, severity, fix commit) with counts
4. D1-D2 numbers
5. F1-F4 outputs
6. Files changed per item
7. Tests before/after, pasted lines, arithmetic shown
8. CI table
9. Not verified, and why
10. Decisions needed
11. Commit list (one per item)

## Addendum 1

R9 (X2 row 9): a receipt must never bill for output the gateway did not measure. For gateway-mode pull jobs, billable output = min(receipt, gateway-measured delivered tokens); a pull job with zero delivered frames bills zero output (input hold released per existing rules). This applies the existing lower-count-wins authority; it is not a new billing model. Failing test first: a hostile pull worker submits a valid signed receipt claiming N output tokens after streaming zero frames; paste current settled amount, then the fixed amount. Also cover: partial frames then a larger receipt claim; the legitimate race where the receipt arrives before the gateway has recorded its measurement (the receipt waits for or defers to the measurement within a bounded window, never settles above it; window = config knob; test both orderings, 50 runs each across two processes). SDK/direct mode unchanged. Update LIMITATIONS and API docs.
C-PRIV (canary bank privacy): the repository is public, so canary prompts and expected-output hashes committed to it are known to cheaters, who can answer probes correctly and cheat on customer traffic. Fix: the repo contains only the canary MECHANISM and tiny synthetic fixtures for tests. The real bank (prompts + accepted output hashes per model) lives only in the database registry, loaded by an admin-only route/script from a file outside the repo (gitignored path), never logged, never returned by any non-admin route, never included in docs/evidence/soak artifacts. Support rotation (retire probes, add probes, per-probe use count and cooldown so a probe is not reused on the same node within a window) and a generator for parametric probes where the expected output can be derived deterministically (document which kinds, e.g. exact-format transformations of random secret-seeded strings) so a leaked bank has limited value. Remove the committed bank from the tree, scan git history for it (report exposure: commits and refs where the old bank appeared; since the repo is public, treat the old bank as burned and say so), update tests to use synthetic fixtures, update the soak's seeding to load from a private file, and re-measure indistinguishability on the new bank (length, charset, structure vs representative traffic classes). Add a test that fails if any file under backend/ or docs/ contains a registered production canary prompt string. Also verify the secret scanner or a new check blocks committing files under the private canary path.

## Order

1. R9 (with tests, 50 runs x 2 orderings x 2 processes, ledger_invariants pasted).
2. C-PRIV.
3. X5 (HTTP-level, mandatory): scripts/http_fuzz.py enumerating EVERY route from the app's OpenAPI/route table (gateway /v1/*, /api/ai/v1/* including pull, canary, verification, admin, console). Per route: wrong method, missing/invalid/oversize body, duplicate JSON keys, nested-JSON depth bombs, huge ints/floats/NaN, unicode (NUL, bidi, surrogates, 4-byte), header fuzz (huge, duplicated, CRLF), path param fuzz, wrong content types, chunked and truncated bodies, unauthenticated and wrong-scope credentials. Seeded, reproducible, two-process real app. Output the per-route table (case counts, status histogram) and list every distinct 5xx / hang / traceback-in-body / unstable error code as a finding; failing test first for each; rerun until zero 5xx. Assert no response leaks a stack trace or internal path. The library-level fuzz does not count.
4. F1-F4 exactly as in C10_SPEC.md (fresh worktree at the FINAL commit, isolated containers; S-a 30 min/15 clients/full chaos and S-b 10 min/50 clients, verification 8%, canaries on the default schedule; paste the four duplicate counters, the D2 saturation coverage number, and parks recovery time per chaos event; slice standalone proof; ci_local on isolated containers; all gates).

## Standing rules (unchanged)

Branch fix/tcdn-ai-phase-a, PR #89 DRAFT, no merge, no render.yaml/flag/deploy-config changes, never print credential/.env/key content, do not touch stashes/deploy/mailflare/*/the docker-compose.yml edit. Every number pasted tool output or "not measured". One commit per finding, failing test first. After EVERY code change: full AI lane per spec (isolated PG+Redis, TCDN_TEST_REDIS_CONTAINER set, expect ~1071+ passed / 12 skipped), pre-push secret scan, push, watch CI including ZAP to completion. X4's dispatch-delay timing channel is still "not measured": measure it (distribution of handoff delay for customer vs verification vs canary runs, 200 samples each, report the statistical difference) and fix if distinguishable.
