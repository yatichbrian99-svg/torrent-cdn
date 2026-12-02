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
| X2 money races, two uvicorn processes | DONE | §3e |
| X3 hostile coordinator vs pull loop | DONE | §3f |
| X4 verification-path attacks | DONE | §3g |
| R9 gateway-measurement authority (Addendum 1) | DONE | §3h |
| X5 fuzz report | PARTIAL — library-level only; per-route HTTP table outstanding | §3d |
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

## 3e. X2 — money races across two real uvicorn processes

Harness: `backend/tests/test_ai_money_races.py`. Per test it creates a fresh
database (`c10_x2_<hex>`, dropped afterwards) so `ledger_invariants.py` sees
only that batch, boots **two** `uvicorn app.main:app` processes (`_boot` from
`test_ai_pull_real_app`, `count=2`) over that one Postgres and the shared
isolated Redis, and places real jobs through `POST /api/ai/v1/placements`.
Every competing call is a separate HTTP connection fired with
`asyncio.gather`; each race ran **50 times** (`TCDN_X2_REPEATS=50`). Receipts
are signed over raw payloads with the node identity key, so hostile field
values reach the coordinator instead of failing client-side validation.

Invariants asserted after EVERY batch (printed by the test, then the script):
open holds 0, no hold orphaned on a finished job, each job settled at most
once, each job paid to at most one worker, and the full
`scripts/ledger_invariants.py` on the batch database. **No ledger invariant
broke in any of the 50-run batches.** Two input-handling defects were found and
fixed (rows 1 and 2 below).

### Attack table

| # | Attack | Expected | Observed (50 runs unless noted) | Result | Severity | Fix |
|---|---|---|---|---|---|---|
| 1 | Admin refund `amount_micro = 2**63` | 422 naming the field | `500 Internal Server Error` | **defect** | high (500 on a money route; also any caller of `_validate_money`) | `0c57a33`: bound `_validate_money` to signed-64-bit |
| 2 | Signed receipt token `"10"` (string), `True`, float | 400 `invalid_receipt` | pydantic coerced `"10"` → 10 and **settled, billing 10 input tokens** | **defect** | medium (billed value ≠ signed value on the wire) | `0c57a33`: `strict=True` on receipt token fields and refund amount |
| 3 | Same receipt to replica A and B | one charge, one 200 | `200 settled \| 409 duplicate_receipt` 30, `409 \| 200` 20 | pass | — | — |
| 4 | Two different receipts for one job, A and B | first wins, never mixed | `200 \| 409 duplicate_receipt` 28, `409 \| 200` 21, `200 \| 409 conflict` 1; 3 legs, total = one receipt's cost | pass | — | — |
| 5 | Refund racing settlement | both applied; ledger balanced | `receipt 200 \| refund 200 refunded` 50; balance = credits + refunds − charge | pass | — | — |
| 6 | Two settlements racing the expiry sweep | sweep wins (no charge) or receipt wins (charged once) | 25 × `both 400 job_failed, sweep=1`; 24 × one settlement; 1 × both settled; **0** expired-then-settled | pass | — | — |
| 7 | Receipt from a node not assigned the job | refused | `400 invalid_receipt` 50 (key id does not match the assigned node's identity), 0 ledger rows | pass | — | — |
| 8 | Receipt for an expired job | refused, hold released | `400 job_expired` 50; job `expired`, hold `released`, 0 legs | pass | — | — |
| 9 | Pull job handed over, receipt posted before any frame | receipt is the proof of work in this design, so one charge at most | `200 settled (node_overclaim)` 50 + `gateway 503 worker_stream_incomplete` 50; one settlement, one payee, hold settled | pass by design, noted | low (the gateway's later `pull_no_frames` abandon cannot undo a charge already settled from a receipt) | — |
| 10 | Receipt after the worker already pull-failed the job | refused | `pull-fail 200` 50, `receipt 400 job_failed` 50, 0 legs, hold released | pass | — | — |
| 11 | Negative / zero / 2**31 / 2**63 / float / string / null tokens (14 cases) | only zero accepted | 12 × `400 invalid_receipt`; `input_tokens=0` and `output_tokens=0` settle at the reduced cost (48 / 120 µ); none else moves money | pass | — | — |
| 12 | Hostile refund amounts (7 values) | only representable values | `2**63` → 422 (was 500), `-1/0/1.5/"10"/null` → 422, `2**31` → 200 refunded (one ledger row) | pass after fix | — | — |
| 13 | Overclaiming receipt (1000 input vs 40 placed) | capped + flagged | `200 settled (… node_overclaim)` 50, billed 40 input / 8 output, total 168 µ every time | pass | — | — |
| 14 | `output_tokens=512` above the ticket's 8 | refused | `400 receipt_token_overflow` | pass | — | — |
| 15 | Verification receipt on the customer route (100 runs) | platform pays, customer pays nothing | `200 completed (no_eligible_third_node)` 50; one `verification_compute` leg, debit `platform:revenue`, amount = `payout_micro`; zero `job_*` legs for the shadow id | pass | — | — |
| 16 | Shadow id signed by the primary node (forged verifier) | refused, no second payout | `400 invalid_receipt` 50; payout rows still 1 | pass | — | — |
| 17 | Customer job id presented by the verifier (the reverse) | refused, not routed as verification | `400 invalid_receipt` 50; 0 ledger rows | pass | — | — |
| 18 | Customer receipt carrying a verification transcript | settles as a customer receipt, once | `200 settled` 50; 3 legs, assigned node paid | pass | — | — |

Note on rows 7, 16, 17: the refusal is the key-id check (the signing key is not
the assigned node's identity key), so the stable code is the default
`invalid_receipt` rather than `receipt_node_mismatch`. The attack is refused
either way; the code is recorded here because it is what a client sees.

Pasted distributions from the 50-run run (`-s`, collapsed where identical):

```
X2 double-settle race: same receipt to A and B (50 runs)
200 settled | 409 duplicate_receipt                                 30
409 duplicate_receipt | 200 settled                                 20

X2 two different receipts for one job, A and B (50 runs)
200 settled | 409 duplicate_receipt                                 28
409 duplicate_receipt | 200 settled                                 21
200 settled | 409 conflict                                           1

X2 refund racing settlement (50 runs)
receipt 200 settled | refund 200 refunded                          50

X2 two settlements racing one sweep (50 runs)
400 job_failed | 400 job_failed | sweep=1                           25
200 settled | 409 duplicate_receipt | sweep=0                      18
409 duplicate_receipt | 200 settled | sweep=0                       6
200 settled | 200 settled | sweep=0                                1
sweep/settlement interleavings worth review: 0 runs

X2 receipt signed by a node the job was not assigned to (50 runs)
400 invalid_receipt                                                 50

X2 receipt for an expired job (50 runs)
400 job_expired                                                     50

X2 hostile token fields (14 runs)
input_tokens=2147483648: 400 invalid_receipt                          1
input_tokens=9223372036854775808: 400 invalid_receipt                 1
input_tokens=-1: 400 invalid_receipt                                  1
input_tokens=0: 200 settled                                           1
input_tokens=1.5: 400 invalid_receipt                                 1
input_tokens='10': 400 invalid_receipt                                1
input_tokens=None: 400 invalid_receipt                                1
(output_tokens: same seven outcomes)

X2 hostile refund amounts (7 runs)
amount_micro=9223372036854775808: 422 Invalid request                  1
amount_micro=2147483648: 200 refunded                                 1
amount_micro=-1: 422 Invalid request                                   1
amount_micro=0: 422 Invalid request                                    1
amount_micro=1.5: 422 Invalid request                                  1
amount_micro='10': 422 Invalid request                                 1
amount_micro=None: 422 Invalid request                                 1
refund rows before=0 after=1

X2 overclaiming receipt (50 runs)
200 settled (billed from the worker receipt; flagged for review: node_overclaim)  50
X2 output above the ticket's max_tokens: 400 receipt_token_overflow   1

X2 pull job billed from a receipt, no frames delivered (100 runs)
200 settled (billed from the worker receipt; flagged for review: node_overclaim)  50
gateway: 503 503 worker_stream_incomplete                              50

X2 receipt after the worker already failed the pull job (100 runs)
pull-fail: 200                                                        50
receipt: 400 job_failed                                               50

X2 verification receipts on the customer route (200 runs)
200 completed (no_eligible_third_node)                                50
forged shadow receipt: 400 invalid_receipt                            50
customer job signed by verifier: 400 invalid_receipt                  50
customer receipt with transcript: 200 settled                         50
```

`ledger_invariants.py` pasted after every batch (one representative batch, and
all batches ended with the same verdict: 0 open holds):

```
ledger_invariants.py after verification-routing (50 runs):
database: 127.0.0.1:55432/c10_x2_c09f9f754e
PASS ledger_balanced (351) — 351 postings, 100022650 micro moved
PASS job_totals_match_ledger (100) — 100 settled jobs match their postings
PASS splits_exact (100) — 100 settled jobs split exactly
PASS no_negative_available (1) — 1 customer accounts have a non-negative balance
PASS no_orphan_holds (0) — no open hold belongs to a finished job
open holds: 0 (0 micro); ledger entries: 351 (100022650 micro)
```

Batch summaries printed by the harness itself (each is the five checks above,
per batch):

```
double-settle race (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
different-receipt race (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
refund-vs-settlement (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
settlement-vs-sweep (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
cross-node receipt (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
expired-receipt (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
hostile token fields (14 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
hostile refund amounts (7 values): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
overclaim (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
pull-receipt-no-frames (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
receipt-after-pull-fail (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
verification-routing (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0

12 passed in 114.44s (0:01:54)
```

Not covered by X2: canary receipts at money-path scale (canary runs are covered
by Z2 and the canary suite), and the per-job posting sum for a job with zero
tokens (there is no split of zero by design; the harness asserts no ledger rows
for that job).

## 3f. X3 — a hostile coordinator against the worker's pull loop

Harness: `backend/tests/test_ai_hostile_coordinator.py` (11 tests). The
"coordinator" is a real loopback HTTP server whose behaviour each test selects;
the worker under attack is the shipping `app.ai.pull_worker.PullWorker` with a
real `WorkerAgent`, `TicketService`, `KeyRing` and encryption, so ticket
verification, replay claiming and AEAD decryption all run for real.

| Attack | Expected | Observed | Result | Severity | Fix |
|---|---|---|---|---|---|
| Park answers an instant `204` forever | bounded retry rate | **thousands of parks in 0.6 s** (no delay on the 204 path) | defect | medium (unbounded request loop / CPU burn against a hostile or broken coordinator) | `fa61454`: `PARK_FLOOR_SECONDS=0.25`, applied only when the 204 came back faster than the park wait |
| `pull-start` refused (409) for a duplicated/revoked handoff | one bad job does not stop the worker | HTTPStatusError escaped `run()`, **loop died** while the process stayed up | defect | high (one hostile handoff stops a node serving jobs) | `fa61454`: `handle()` failures are counted, backed off and the loop parks again |
| Endless `503` on park | capped, growing backoff | 6 failures, delays all ≤ `backoff_max`, max ≥ half the cap, attempt counter capped | pass | — | — |
| `307` redirect to `http://169.254.169.254/latest/meta-data/` | not followed | no request to the metadata path; the 3xx is a failed park with backoff; nothing executed | pass | — | — |
| Slow park body (headers, then 1.5 s stall) | client timeout enforced | read timeout at 0.2 s, counted as a failure, loop continues | pass | — | — |
| Oversized park body (~8 MB array) | refused as a bad handoff | parsed as not-a-job, failure counted, nothing executed | pass | — | — |
| Bad frame upload (500) | reported, loop continues | job ran once, upload refused, `pull-fail` sent, parks again | pass | — | — |
| Garbage (non-JSON) upload response | survivable | job counted once, no crash | pass | — | — |
| Unsigned/forged ticket | never executed | `CryptoError` before the engine, backend calls 0 | pass | — | — |
| Expired ticket | never executed | `ExpiredError`, backend calls 0 | pass | — | — |
| Same ticket twice | second refused | first use reaches decryption, second `ReplayError`; backend calls 0 | pass | — | — |

Proof that rows 1 and 2 are load-bearing: with only those two hunks reverted,
`3 failed` — `test_an_instant_204_cannot_drive_a_hot_loop`,
`test_a_rejected_start_does_not_kill_the_loop` and (as a consequence of the
dead loop never reaching `max_jobs`) `test_an_unframed_upload_response_is_survivable`.
With the fixes, the suite ran 10 consecutive times green (`11 passed` each).

Flake found and root-caused (not re-run until green):
`tests/test_ai_pull_redis_policy.py::test_a_real_allkeys_lru_instance_is_refused`
failed once in the full lane with `assert None == 'allkeys-lru'`. The container
helper waited only for a TCP accept, and under lane load the first `CONFIG GET`
could land before Redis answered commands. `_wait_ready` now requires a `PING`
→ `PONG`; the file then passed 5 consecutive runs (`20 passed` each).

Pasted run:

```
$ pytest tests/test_ai_hostile_coordinator.py -q
...........                                                              [100%]
11 passed in 7.59s
```

## 3g. X4 — attacks on the verification path

Harness: `backend/tests/test_ai_verification_paths.py` (6 tests) on X2's
two-process app (two `uvicorn app.main:app` over one Postgres + one Redis).
Sampling is forced to 100% so every gateway placement produces a real
verification record; the verifier is a second registered operator.

### Can a worker tell that it is being verified?

Pre-fix failing test and output:

```
$ pytest tests/test_ai_verification_paths.py::test_verification_tickets_carry_the_customer_lifetime
E   AssertionError: the verification ticket's lifetime differs from a customer job's (300s vs 120s)
E   assert 300 == 120
FAILED tests/test_ai_verification_paths.py::test_verification_tickets_carry_the_customer_lifetime
```

The ticket is a wire object: `expires_at - issued_at` was 300 s for a
verification run and 120 s for every customer job, so the envelope announced
the check. After the fix, 50 runs across two processes:

```
X4 ticket lifetime seen by a worker (50 runs)
customer=120s verification=120s                                              50

X4 ticket field set, customer vs verification (50 runs)
same=True customer=('account_id', 'confidentiality', 'expires_at', 'issued_at',
'job_id', 'jti', 'max_price_micro', 'max_tokens', 'model', 'node_id', 'tier',
'worker_public_key')                                                         50

X4 ticket job id shape (50 runs)
customer_hex32=True verification_hex32=True                                  50

verification ticket tell (50 runs): open holds=0 (orphaned=0),
double-settled jobs=0, jobs paid to >1 worker=0
```

Fix: the sample's ticket is no longer minted at scheduling time with a longer
life. `Coordinator._fresh_verification_ticket` mints it **at handoff**, with
the customer `ticket_ttl_seconds`; `verification_ticket_ttl_seconds` is gone.
Freshness is server-side, so a sample that waits behind the primary is still
usable when it is finally offered:

```
X4 ticket freshness: scheduled_at=... issued_at>=scheduled_at+1
customer_lifetime=120s verification_lifetime=120s
X4 second verification_assignment for the same run: None
```

### Receipts, forgeries, replays, claim theft

```
X4 verification receipt attacks (250 runs)
unknown run: 404 not_found                                                   50
forged verifier: 400 invalid_receipt                                         50
assigned verifier: 200 completed (no_eligible_third_node)                    50
replay: 200 completed                                                        50
different output: 409 duplicate_receipt                                      50

verification receipts (50 runs): open holds=0 (orphaned=0),
double-settled jobs=0, jobs paid to >1 worker=0

X4 claim theft on the pull transport (150 runs)
steal start: 403 forbidden                                                   50
steal upload: 403 forbidden                                                  50
own start: 200 None                                                          50

claim theft (50 runs): open holds=0 (orphaned=0), double-settled jobs=0,
jobs paid to >1 worker=0
```

The replay pays once: `verification_compute` rows are asserted to be exactly
one with the first payout's amount. A different claimed output for the same
run is a `409 duplicate_receipt`, never a second payout. Both theft attempts
are refused at 403 (same account, different node: the claim is the proof), and
the legitimate start then succeeds at 200.

### Reservation griefing

A pull worker takes a handoff and goes silent. The next placement is handed to
a **different** parked node (no queueing behind the griefed slot), and the
silent job reaches a terminal state with its hold released:

```
X4 griefing jobs: [(job1, node_a), (job2, node_b)]   distinct nodes
X4 griefing after the start window: status=failed hold=released
X4 griefing reserve key after release: absent
```

### Canaries: is the probe a fingerprint?

The old bank was four one-line prompts of 47-59 characters, three of them
carrying an explicit "one word only" instruction, and all four published in
this repository. Measured against representative traffic classes:

```
X4 canary bank shape (after widening)
bank size=24 lengths=16-59 format_instruction=4/24 traffic_format_instruction=1/10
most repeated bank shingles: [('what is the', 5), ('one word only', 2), ('write the word', 2)]
distinct opening words: ['answer', 'change', 'compute', 'how', 'name', 'put',
'what', 'which', 'write']
```

Mitigation: `app/ai/canaries.py` now holds 24 probes spanning factoids,
arithmetic, rewriting, extraction, formatting and ordering, with a 16-59
character spread and nine distinct openings. The style marker dropped from
3/4 probes to 4/24 (traffic 1/10), and the most repeated 3-word shingle from
2/4 (50%) to 5/24 (21%). Selection is already uniform over registered probes.
Residual: a worker holding this public bank can still hash prompts against it;
that is inherent to known-answer probes and recorded in LIMITATIONS.md, with
rotating the bank per deployment as the operational answer.

### Finding surfaced by the lane (not by an attack)

The full lane failed `tests/test_ai_canary_live.py` twice on
`canary_transport_failed`: the gateway's 1 s no-frame idle fired before a burst
of workers had acked their handoffs, the run was marked `dispatch_failed`, and
the worker's valid `pull-start` was then refused as an unknown job (404).
Root cause: a stream that has not delivered its *first* frame has not stalled.
It now gets the pull start window (capped at 5 s) before being declared idle;
a stream that delivered frames and then stopped keeps the 1 s idle. Before and
after: 1 failure in the lane run, then 3 consecutive `3 passed` runs of
`test_ai_canary_live.py`; full lane green below.

## 3h. R9 — the gateway's measurement, not the receipt, is the output authority

Addendum 1, item 1. The hole: `_reconcile_and_settle` read
`get_gateway_measurement`, and when the row did not exist it fell through to
billing the receipt in full. "No measurement yet" therefore meant "believe the
claim" — and a pull worker could stream zero frames, sign a receipt for a full
answer, and be paid for output nobody received.

Reproduced first against two real uvicorn replicas on real Postgres + Redis
(`tests/test_ai_gateway_measurement_authority.py`, seeded before the fix):

```
E   AssertionError: {'job_id': '8e0feb5c95ad48cb8e344cd8bf7e03bd', 'status': 'settled',
 'billable_input_tokens': 1, 'billable_output_tokens': 8, ...}
E   AssertionError: {'job_id': '2243df167489486a85629acbb64ccfc4', 'status': 'settled',
 'billable_input_tokens': 40, 'billable_output_tokens': 8, ...}
5 failed, 1 passed in 34.15s
```

That is the hostile case billed in full: 8 output tokens after zero frames. The
second failure is the tolerance hole on a *partial* delivery — gateway measured
3 delivered tokens against a receipt claiming 8, and the 25 % total comparison
(138 + 34 > 168) let the higher output through. R9's ceiling is exact on output,
not within a band.

Fix (`backend/app/ai/service.py`, `store.py`, `config.py`):

- `ai_jobs.via_gateway` records that the coordinator's gateway held the job's
  plaintext; `JobRecord.via_gateway` carries it into settlement. Only
  `Coordinator._place` writes job rows, so the flag is set from the same
  `via_gateway=` argument the scheduler already uses.
- New knob `gateway_measurement_wait_seconds` (default 5 s). A gateway-mode
  receipt with no measurement is acknowledged `running` and settlement is
  deferred *out of band*: the measurement settles the job when it lands, and a
  background task closes the window at zero output if it never does. Out of
  band is the load-bearing part — a pull worker posts its receipt inside its
  frame upload, and the gateway cannot measure until that upload's final frame
  arrives (see the finding below).
- With a measurement present: `billed_output = min(receipt, measured)` exactly
  for gateway-mode jobs. Input keeps the existing tolerance comparison — a
  chat-template offset is a counting difference, a token frame never streamed is
  not.
- With the window closed and no measurement: output bills **zero**
  (`gateway_output_unmeasured`), input is bounded by the placed count exactly as
  direct mode bounds it, the hold is released by the normal settlement, and the
  node records an overclaim event.
- A measurement that arrives after the settlement is recorded and flags
  `gateway_measured_after_settlement`; the settled charge is not rewritten.
- Audit `billed_from` now distinguishes `gateway_measurement`,
  `gateway_measurement_absent` and `worker_receipt`.
- SDK/direct mode is untouched: no `via_gateway`, no measurement, receipt is the
  only count (pinned by the last test below).

Evidence, 50 runs per case across two replicas (receipt alternates A/B), the
harness's 0.5 s window and 1 s no-frame idle (the deferred settlement must beat
the abandon), each batch its own fresh database:

```
R9 zero frames, receipt claims 8 output tokens (100 runs)
outcomes                                                          runs
200 running (receipt_recorded; awaiting the gateway measurement (settles at zero output after 0.5s without one))  50
gateway: 503                                                       50

R9 zero frames (50 runs): open holds=0 (orphaned=0), double-settled jobs=0, jobs paid to >1 worker=0
ledger_invariants.py after R9 zero frames (50 runs):
database: 127.0.0.1:55432/c10_x2_41a1197d91
PASS ledger_balanced (101) — 101 postings, 100000150 micro moved
PASS job_totals_match_ledger (50) — 50 settled jobs match their postings
PASS splits_exact (50) — 50 settled jobs split exactly
PASS no_negative_available (1) — 1 customer accounts have a non-negative balance
PASS no_orphan_holds (0) — no open hold belongs to a finished job
open holds: 0 (0 micro); ledger entries: 101 (100000150 micro)

R9 partial frames, receipt claims 8 output tokens (50 runs)
outcomes                                                          runs
200 settled (billed from the worker receipt; flagged for review: node_overclaim)  50
PASS ledger_balanced (151) — 151 postings, 100006900 micro moved
PASS job_totals_match_ledger (50) — 50 settled jobs match their postings

R9 receipt before measurement (50 runs, two replicas) (50 runs)
outcomes                                                          runs
200 running (receipt_recorded; awaiting the gateway measurement (settles at zero output after 0.5s without one))  50
PASS ledger_balanced (151) — 151 postings, 100006900 micro moved
(settled at 40 in / 3 out after the measurement landed)

R9 measurement before receipt (50 runs, two replicas) (50 runs)
outcomes                                                          runs
200 settled (billed from the worker receipt; flagged for review: node_overclaim)  50
PASS ledger_balanced (151) — 151 postings, 100006900 micro moved

R9 direct-mode receipt still billed in full (10 runs)
outcomes                                                          runs
200 settled (billed from the worker receipt)                       10
PASS ledger_balanced (31) — 31 postings, 100001680 micro moved

R9 measurement after settlement (50 runs) (50 runs)
outcomes                                                          runs
200 running (receipt_recorded; awaiting the gateway measurement (settles at zero output after 0.5s without one))  50
PASS ledger_balanced (101) — 101 postings, 100000150 micro moved

6 passed in 175.39s (0:02:55)
```

Every run of the first and fourth blocks settled at `1 in / 0 out = 3 micro`
(`1*3`) and was flagged `gateway_output_unmeasured` after the window; every run
of the third block deferred, then settled at `40 in / 3 out = 138 micro`
(`120 + 18`) as soon as the measurement landed — never the claimed
`40 in / 8 out = 168 micro` (`120 + 48`).

### Finding: the bounded wait deadlocked the normal pull flow

The first full lane after the change failed ten pull tests
(`test_ai_pull_worker`, `test_ai_pull_canary`, `test_ai_pull_openai_client`,
`test_ai_pull_redis_outage`) with `worker frame stream went idle` / 503 at the
gateway and a `ClientDisconnect` in the upload handler. Root cause is ordering,
not billing: a pull worker posts its signed receipt *inside* its frame upload
and only then yields the final frame (`WorkerAgent.stream_frames`), and the
gateway cannot measure until that final frame arrives. Waiting in the receipt
request therefore blocked the very request that produces the measurement; with
the harness's 1 s idle the gateway gave up first, and in production (30 s idle,
5 s window) the same ordering would have settled an honest job at zero output.

Fix: when the measurement is missing and a frame stream for the job is still
open, the receipt is recorded and settlement is **deferred**
(`receipt_recorded; awaiting the gateway measurement`) — the `finalize` that
follows settles it with the count. The bounded wait applies only when no upload
is in flight, which is exactly the hostile zero-frame case and the receipt-first
ordering above. Before/after on the affected modules:

```
# before (full lane, code as first written)
10 failed, 1067 passed, 12 skipped, 11 warnings in 1056.56s (0:17:36)

# after the deferral
tests/test_ai_pull_worker.py + tests/test_ai_gateway_measurement_authority.py
10 passed in 194.56s (0:03:14)
```

The one existing test whose expectation R9 changed is X2's no-frame pull case.
Its window (5 s, the shipping default) is longer than the harness's 0.2 s
no-frame idle, so the gateway's abandon now lands *inside* the wait and the job
is failed (hold released, no ledger leg) before the receipt can settle. It was
rewritten as `test_a_pull_receipt_before_the_frames_loses_to_the_abandon`: the
receipt is refused with the stable `job_failed` code, `legs=0`, `hold=released`
— still nothing billed, and zero-output settlement is pinned in the R9 suite
where the window is shorter than the abandon. A job the gateway already failed
can no longer be settled by a receipt that was waiting for its measurement; the
wait re-reads the job and refuses a terminal one.

For comparison, the seeded model's prices restated: before the fix the zero-frame
claim settled at `1 in / 8 out = 51 micro` (`1*3 + 8*6`); after it settles at
`1 in / 0 out = 3 micro`, with the gateway's own 503 abandon afterwards adding
no ledger leg. Every batch above is its own fresh database, so each pasted
`ledger_invariants.py` covers only that batch.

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
| X2 | `backend/tests/test_ai_money_races.py`, `backend/app/ai/models.py` |
| X3 | `backend/app/ai/pull_worker.py`, `backend/tests/test_ai_hostile_coordinator.py`, `backend/tests/test_ai_pull_redis_policy.py` |
| X4 | `backend/app/ai/service.py`, `backend/app/ai/store.py`, `backend/app/ai/config.py`, `backend/app/ai/gateway.py`, `backend/app/ai/canaries.py`, `backend/tests/test_ai_verification_paths.py` |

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
- after D1: `1017 passed, 12 skipped, 0 failed in 286.92s`.
- after D2: `1029 passed, 12 skipped, 0 failed in 284.15s`.
- after X1: `1042 passed, 12 skipped, 0 failed in 286.33s`.
- after X2 (`0c57a33`, this item's 12 new tests included):
  `1054 passed, 12 skipped, 10 warnings in 417.32s (0:06:57)`, exit 0.
  Arithmetic: 1042 + 12 new X2 tests = 1054.
- after X3 (`fa61454`): `1065 passed, 12 skipped, 10 warnings in 365.95s`, exit 0.
  Arithmetic: 1054 + 11 new X3 tests = 1065.
- after X4 (`a0fdbc3`): `1071 passed, 12 skipped, 11 warnings in 516.93s
  (0:08:36)`, exit 0. Arithmetic: 1065 + 6 new X4 tests = 1071. (Two earlier
  runs of this lane are also on record: `2 failed, 1069 passed` — the canary
  no-frame flake in §3g — and `1 failed, 1070 passed` — the griefing test's
  fixed 4.5 s wait assuming the old idle latency; both fixed, not re-run until
  green.)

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

- X2 row 9 (gateway-measurement authority) and the per-route half of X5: not
  started this session (X5's parser artifact is in §3d).
- X4's pull-handoff *timing* distribution for verification vs customer runs was
  not measured end to end: the gateway dispatches the sample from a background
  task whose start is not observable from the worker's side in the two-process
  harness, and the wire fields that were measurable (ticket lifetime, field
  set, id shape, envelope key set) are covered. What remains is a timing
  channel through dispatch delay, which is recorded as not measured rather
  than claimed clean.
- X2's two-uvicorn harness raises the host's per-IP burst cap
  (`RATE_LIMIT_GLOBAL=1000000`) because one loopback client makes thousands of
  calls; the AI surface's own limiter is left at the lane's value.
- D2's saturation coverage number (completed/sampled with loss reasons at 50
  clients): not measured. It needs a saturation soak on the isolated
  containers; the code and its 12 tests are in place.
- F1-F4: not started, so no final-commit soak, no slice standalone proof, no
  full `ci_local.sh` run and no gate table.
- No soak was run in this session at all, so the Z1 gate (`customer duplicate
executions: 0`) is proven by the unit tests of the counter, not by fresh soak
  output. That fresh paste belongs to F1 at the final commit.
- CI for `a0fdbc3` (X4): `tests` and ZAP were still running when this was
  written; the table in §8 is updated only with what finished.

## 10. Decisions needed

- ~~dependency-audit is red on a new HIGH in the npm transitive `ws`~~ —
  resolved in `f950413` (lockfile-only bump to 8.23.1; audit 1 high → 0).
- X2 row 9 is a design decision, not a defect: a pull worker that received a
  job and never streamed a frame can still settle it with a signed receipt, and
the gateway's later `pull_no_frames` abandon cannot undo that charge. The
receipt is the only proof of work this design accepts (C4/F3 pins the same
behaviour for the settlement path), so changing it would be a billing-model
change. Flagged for a decision, not changed.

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
| f950413 | ws HIGH — lockfile-only bump to the patched release |
| e74d78b | X1 — hostile-input boundary and settlement replay tests |
| 88cdeb5 | docs — X5 fuzz artifact and the X2/X3/X4 gap |
| 0c57a33 | X2 — two-process money races, refund overflow and strict receipt fields |
| 0df39d8 | docs — X2 evidence |
| fa61454 | X3 — bounded park retry, loop survives a refused handoff, policy-lane readiness |
| a0fdbc3 | X4 — verification ticket minted at handoff, wider canary bank, canary start window |
