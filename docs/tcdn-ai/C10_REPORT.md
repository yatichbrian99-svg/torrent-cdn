# C10 report — money-path integrity and adversarial work

Spec: [C10_SPEC.md](C10_SPEC.md). Status table: [C10_PROGRESS.md](C10_PROGRESS.md).
Lane setup (isolated containers, ports, required env) is in the progress file;
every number below comes from a run with that configuration.

## 1. Part 0 — every item by original label

| Item | Status | Evidence |
|------|--------|----------|
| Z1 duplicate-execution counter | DONE | §2.1 |
| Z2 receipt-route review and attacks | DONE | §2.2 |
| Z3 ZAP + CI table | DONE | §3, §8 |
| X1 header/body injection, double-settle replay | DONE | §3c |
| X2 money races, two uvicorn processes | NOT DONE | — |
| X3 hostile coordinator vs pull loop | NOT DONE | — |
| X4 verification-path attacks | NOT DONE | — |
| X5 fuzz report | NOT DONE | — |
| D1 deterministic canary schedule | DONE | §4 |
| D2 reserved verification capacity | PARTIAL — code+tests DONE, 50-client coverage number missing | §4 |
| F1 soak S-a / S-b | NOT DONE | — |
| F2 slice standalone proof | NOT DONE | — |
| F3 ci_local.sh | NOT DONE | — |
| F4 all gates | NOT DONE | — |

## 2. Z — stop-the-line

### 2.1 Z1 — the "duplicate executions: 20" counter

The soak's database report counts duplicated ledger rows. The original query
grouped `ai_ledger_entries` by `(job_id, kind)` and reported any group with more
than one row. A verification sample is *re-executed on purpose* and each extra
verifier is paid `verification_compute` under the customer's job id with its own
`verification:{run}:compute` idempotency key, so every redundant run looked like
a duplicate execution. C9's 20 were verification re-executions, not customer
double-pays.

The counter now separates the two (`backend/scripts/pull_soak.py`,
`duplicate_counts`): `customer_duplicate_executions` counts a customer
settlement kind appearing twice for one job, `customer_split_paid_jobs` counts a
`job_compute` paid to two different accounts, `duplicate_receipts` counts a
receipt stored twice for one `(job, kind)`, and `verification_reexecutions`
counts the expected re-runs. `duplicate_gate` fails the run unless the three
customer numbers are all zero.

Pinned by `tests/test_ai_soak_duplicate_counter.py` (4 tests, commit d86f452).

### 2.2 Z2 — the receipt route now accepts verification and canary receipts

Diff of the route (commit 6188e71):

```
-@router.post("/jobs/{job_id}/receipt", response_model=SettlementResponse)
+@router.post("/jobs/{job_id}/receipt", response_model=None)
 async def submit_receipt(...) -> Any:
     if envelope.payload.get("job_id") != job_id:
         raise ValidationError(...)
     return await coordinator.submit_receipt(envelope)
```

What a worker can now do that it could not before: post a receipt whose
`job_id` has no `ai_jobs` row and have it accepted, if that id belongs to a
verification shadow run (`store.get_verification_by_shadow`) or a canary run
(`store.get_canary_run`). Everything else — unknown id — is still a 404.

Attacks and results (`tests/test_ai_verification_receipt_route.py`, 13 tests):

| Attack | Result | Severity | Fix |
|--------|--------|----------|-----|
| verification receipt for a customer job id | refused, `receipt_node_mismatch`, job stays `dispatched`, no ledger row, balance unchanged | — | pinned |
| customer receipt signed by a node that was not assigned | refused, `receipt_node_mismatch` | — | pinned |
| receipt that reaches another account's job | refused, that account's balance unchanged | — | pinned |
| shadow run reported by a node that is not the record's verifier | refused (key id does not match the node key), hash unset, no payout | — | pinned |
| canary receipt replayed | reported `status=replay`, no second run scheduled, no second probe | — | pinned |
| **any registered node acknowledging another node's canary run** | **accepted before the fix** — the run was marked `http_acknowledged` by a foreign node, so the real node's delivery became a "replay" and its answer never reached the frame path | **medium (griefing / detection evasion)** | this commit: `canary_run.node_id` must equal the submitting node, else `receipt_node_mismatch` |

The last one is the only defect the route merge itself introduced: the canary
branch runs before any job lookup, and the signature check only proves that
*some* registered node sent the document. The test was written first and failed
(`DID NOT RAISE ReceiptError`), then the node check was added.

The route merge is kept: reverting to separate routes would put the document
shape on the wire, which C9/X4 forbids (a worker must not learn that its job is
a verification run).

Also fixed here, found by watching CI on 5251d2e: `VerificationReceiptResponse`
was imported but unused in `routes.py` (ruff F401) and `service.py` needed
reformatting. Both were introduced by 6188e71 and are the reason that run was
red.

## 3. Z3 — ZAP and the CI table

ZAP (`DAST: ZAP scan`, run 46842292480 on 5251d2e, job 143325678431) passed
with: HIGH 0, MEDIUM 0, LOW 3, INFO 8, and
`HIGH accepted (40018, conditions met) 2 instance(s)` — alert 40018 is
accepted only on the four paths reviewed in `docs/tcdn-ai/SQLI_40018.md`, and the
workflow's rules file silences nothing else. The gate fails on HIGH, so 0 means
pass.

The CI table for 98c233f (this item's commit) has ruff check and ruff
format+mypy green; dependency-audit is red on the new `ws` advisory, which is
not caused by this item (see §10), and ZAP for that commit was still running
when this was written.

## 3b. dependency-audit: the npm `ws` HIGH (fixed)

Ruling: fix in its own commit by moving to the patched version in the
lockfile; do not regenerate the baseline or accept a HIGH.

- Advisory: **GHSA-37g9-w4hg-h9qr**, "ws: Memory exhaustion DoS via unbounded
automatic pong responses", affected range `>=8.0.0 <8.23.0`, patched
**8.23.0**.
- Who pulls it in: `webtorrent@2.8.5` (a **production** dependency)
  → `torrent-discovery@11.0.21` → `bittorrent-tracker@11.2.3` → `ws`, and
  `bittorrent-tracker@11.2.3` → `@thaunknown/simple-websocket@9.1.5` → `ws`.
  Both dependents declare a caret range (`^8.17.0`, `^8.21.1`), so no direct
  dependency had to change.
- Reachability: the tracker's `browser` field maps its Node-only modules to
  `false` (`./server.js`, `./lib/client/http-tracker.js`, `./lib/client/udp-tracker.js`),
  and `ws` internals (`perMessageDeflate`) appear only in the **server** bundle
  (`.next/server/chunks/4943.js`), never in `.next/static`. So it is a
  production-runtime dependency of the Node/SSR side and is not shipped to the
  browser — still fixed, because the SSR path opens tracker sockets.
- Change: `frontend/package-lock.json` only, 3 lines, `ws 8.22.2 → 8.23.1`
  (`package.json` byte-identical).
- Before: `npm audit --json` → `{"high": 1, "total": 1}`. After: `{"high": 0, "total": 0}`.
- Frontend gates after the bump: `npx tsc --noEmit` clean; `npm run test:coverage`
  → **211 passed (211)**; `npm run build` succeeds and the webtorrent patch
  guard reports OK.

## 3c. X1 — hostile input at the boundary, and settlement replays

Attack table (`tests/test_ai_injection_boundary.py`, 13 tests):

| Attack | Result | Severity if it had worked | Fix |
|---|---|---|---|
| CRLF + header-shaped `model` (`\r\nX-Injected: 1`) | 4xx, stable validation code, no injected header, no echo, no job | high (response splitting / Redis key injection) | none needed — pinned (model pattern) |
| NUL in `model` | refused the same way; no log line truncated | medium | pinned |
| bidi RLO (U+202E), ANSI escape, spaces, `../../etc/passwd`, 4096-char `model` | all refused; every log line stayed one line | medium (log spoofing) | pinned |
| hostile `X-Forwarded-For` (`1.1.1.1\r\nX-Injected: 1, …`) with `TRUSTED_PROXY_HOPS=2`, free worker, below capacity | placement succeeded (200), the IP limiter key was the socket peer — never the header text | high (Redis key injection / rate-limit evasion) | none needed — pinned (`get_client_ip` normalises with `ip_address`, falls back to the peer) |
| Redis limiter keys on the real store (`ip:…`, `key:…`) | 2 keys written, both byte-clean, printable, marker-free | — | pinned |
| double settle: receipt replayed on a settled job | `settled` response, no second posting | critical | pinned |
| ack twice after settlement + `fail_pull_job` on the settled job | returns `False`, balances, hold and ledger rows identical, `invariant_ok()` | critical | pinned |
| receipt for a job already marked `failed` | refused, balance unchanged, zero ledger rows for the job | critical | pinned |

No defect was found in X1: the model pattern (`^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$`),
`get_client_ip`'s normalisation and the settlement idempotency already held. The
tests exist so they cannot regress; that is the whole of this item's evidence.

## 3d. X5 — fuzz (PARTIAL: parser targets run, per-route table not produced)

`backend/scripts/fuzz_ai.py --seconds-per-target 20 --seed 20261202` on the
isolated lane, pasted:

```
ticket.verify                     566922 cases  0 findings
receipt.verify                    213973 cases  0 findings
shards.verify_merkle_proof        978458 cases  0 findings
crypto.aead_decrypt              1695903 cases  0 findings
models.PlacementRequest          1248490 cases  0 findings
payments.verify_webhook          1444444 cases  0 findings
models.parse_signed_payload       751397 cases  0 findings

0 finding(s) in 140.0s
```

7 targets, 6,899,587 cases, 0 findings, exit 0. The fuzzer's contract is that a
typed `AIError`/`ValidationError` is a pass and any other exception (e.g.
`IndexError`, `OverflowError`, a hang) is a finding; there were none.

Not covered: a per-route HTTP fuzz of the gateway, pull, canary, verification
and admin routes against a live app, with case counts per route.
`tests/test_ai_sqli_routes.py` and the ZAP pass cover part of that surface, but
X5's per-route table is not produced, so X5 stays PARTIAL. This run was
collected out of order (before X2) because the remaining session budget could
not build X2's two-process harness; X2 is still the next item.

## 4. D — detection

### D1 — deterministic canary schedule

Before: `dispatch_canaries` shuffled the eligible nodes and scheduled a run for
the first one that accepted it, once per interval. A cheater was probed with
probability roughly `1 / nodes` per interval.

After: each node has a persisted `canary_next_due` (`ai_nodes.canary_next_due`,
`NULL` = never probed, so it goes first). The sweep sorts the due nodes by
`(canary_next_due, node_id)` — deterministic, no randomness — and starts a
probe for as many as `canary_dispatch_batch` allows. A started probe sets
`next_due = now + interval * (1 + jitter * fraction)` where `fraction` is the
first 8 bytes of `sha256(f"{node_id}:{cycle}")` over 2^64, so the jitter is
deterministic per node and cycle.

Defaults and bound:

| Setting | Default |
|---|---|
| `canary_interval_seconds` | 600 s |
| `canary_jitter_fraction` (new) | 0.1 |
| sweep tick (`max(5, min(60, interval // 6))`) | 60 s |

Worst-case detection latency = `interval * (1 + jitter) + tick`
= `600 * 1.1 + 60` = **720 s (12 min)**, from the moment a node becomes
cheatable to the probe being dispatched. A node that cannot be asked now (a
pull node between parks, or no confirmed probe) keeps its past due time, so it
is retried on the next tick rather than skipped for an interval; a node with no
probe for any of its models is pushed back by one interval so it cannot block
the queue.

Tests (`tests/test_ai_canary_schedule.py`, 5 tests): every node probed within
the bound under no load; the sweep order is deterministic and most-overdue
first; the period is deterministic and bounded; a probe that cannot be handed
off is retried next tick with its due time unchanged; a finished probe leaves a
persisted `next_due` that a restart keeps.

### D2 — reserved verification capacity (PARTIAL)

Customer placement could take every parked slot, so samples were lost as
`lost_sample` exactly when the fleet was busiest. New setting
`verification_reserved_slots_fraction` (default 0.1): customer placement may not
select the last `reserve` free parked pull nodes,
`reserve = min(free - 1, max(1, ceil(free * fraction)))`, held deterministically
as the last `reserve` node ids. Push workers are never held back (they consume
no park). The cap at `free - 1` is the other half of the requirement: the floor
can never leave a customer with nothing, and at one free slot `reserve = 0` so
neither direction can deadlock. When a customer placement is shed while the
floor was held, the overload path audits `pull.verification_floor_held` with the
slot count, so the reason is named rather than inferred.

Tests (`tests/test_ai_verification_capacity.py`, 12 tests): the floor's share,
minimum and cap across 7 parametrised sizes; reserved nodes are not selectable
by customers; a busy park is not counted and a push worker is never held; the
floor never consumes all parking; no pull store means nothing is reserved; a
reserved node is still selectable by the verification path.

**Not done for D2:** the before/after coverage number under saturation at 50
clients. That needs a saturation soak on the isolated containers; the code and
tests above are DONE, the measurement is not, so the item is PARTIAL.

A defect this work exposed and fixed: the first version capped the scan at
`batch * 4` nodes, which let a block of 65 never-probed stale nodes in the
shared test database starve a freshly registered node — the canary-live tests
failed with `canary for node_… never reached {'passed'}: []`. The cap now
applies to probes *started*, not nodes examined (`batch` successes per tick),
so a between-parks worker cannot hide the nodes behind it. Both canary suites
pass together (`8 passed in 71.90s`).

## 5. F — proofs at the final commit

Not started.

## 6. Files changed per item

| Item | Files |
|------|-------|
| STEP 0 | `docs/tcdn-ai/C10_SPEC.md`, `docs/tcdn-ai/C10_PROGRESS.md` |
| Z1 | `backend/scripts/pull_soak.py`, `backend/tests/test_ai_soak_duplicate_counter.py` |
| D1 | `backend/app/ai/config.py`, `backend/app/ai/store.py`, `backend/app/ai/routes.py`, `backend/tests/test_ai_canary_schedule.py` |
| D2 | `backend/app/ai/config.py`, `backend/app/ai/service.py`, `backend/tests/test_ai_verification_capacity.py` |
| Z2 | `backend/app/ai/models.py`, `backend/app/ai/routes.py`, `backend/app/ai/service.py`, `backend/app/ai/worker.py`, `backend/tests/test_ai_verification_receipt_route.py`, `backend/scripts/pull_soak.py` |

## 7. Tests

Full AI lane (all `tests/test_ai_*.py` plus `tests/test_sdk_store_outage_retry.py`,
isolated Postgres 55432 / Redis 56379, flag on):

- at 5251d2e before this item's fix: `4 failed, 1003 passed, 12 skipped`
  — the four failures are `tests/test_ai_pull_redis_outage.py`, which stops the
  container named by `TCDN_TEST_REDIS_CONTAINER` (default `tcdn-ai-dev-redis-1`).
  Without that variable it stopped nothing and failed with
  `AssertionError: Redis is still answering after docker stop`. That is a lane
  configuration error, not a product defect; with `TCDN_TEST_REDIS_CONTAINER=c10-redis`
  the same four tests pass (`4 passed in 38.86s`).
- after the Z2 fix: `1012 passed, 12 skipped, 0 failed in 272.90s`.

## 8. CI table

`gh pr checks 89`, run on 5251d2e (the commit before the Z2 follow-up):

| Check | Result |
|-------|--------|
| ruff check (backend) | fail — F401 unused `VerificationReceiptResponse` (fixed in the Z2 follow-up commit) |
| ruff format + mypy (TCDN-AI only) | fail — one file would be reformatted (fixed) |
| dependency-audit | fail — 1 NEW advisory vs baseline: npm transitive `ws`, HIGH, "memory exhaustion DoS via unbounded automatic pong responses" (not caused by C10; needs a decision, see §10) |
| ZAP (unauthenticated + JWT + AI key, flag on) | pending at the time of reading |
| gitleaks | pass |
| fuzz | pass |
| container-scan | pass |
| frontend-checks | pass |
| fullstack-audit | pass |
| ai-store | pass |
| secret-scan | pass |
| sast / Semgrep OSS | pass |

## 9. Not verified, and why

- X1-X5: not started.
- D2's saturation coverage number (completed/sampled with loss reasons at 50
  clients): not measured. It needs a saturation soak on the isolated
  containers; the code and its 12 tests are in place.
- F1-F4: not started, so no final-commit soak, no slice standalone proof, no
  full `ci_local.sh` run and no gate table.
- No soak was run in this session at all, so the Z1 gate (`customer duplicate
executions: 0`) is proven by the unit tests of the counter, not by fresh soak
  output. That fresh paste belongs to F1 at the final commit.
- CI `tests` and ZAP for c56af6e were still running when this was written.

## 10. Decisions needed

- dependency-audit is red on a new HIGH in the npm transitive `ws`. The two
  options are pinning/updating it (a dependency change, outside C10's scope) or
  regenerating the baseline (accepting a HIGH). Neither was done silently.

## 11. Commit list

| Commit | Item |
|--------|------|
| 5251d2e | STEP 0 — persist the C10 spec |
| d86f452 | Z1 — count customer duplicates separately |
| 6188e71 | Z2 — accept verification and canary receipts on the receipt route |
| 03a8e63 | Z2 — receipt-failure diagnostics in the soak report |
| 98c233f | Z2 — only the assigned node can acknowledge a canary run; lint |
| 39416ac | Z3 — ZAP result and CI table |
| 222a5cc | D1 — deterministic, persisted canary schedule |
| c56af6e | D2 — reserved verification capacity (partial: code + tests) |
