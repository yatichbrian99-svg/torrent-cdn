# C13/Y1: double settlement fix

## Reproduction (failing tests first)

`backend/tests/test_ai_double_settlement.py` failed 4/4 before the fix
(`/home/yatich/c12-evidence/c13-y1-fail.log`):

- `test_memory_store_stale_second_settlement_posts_nothing_and_keeps_totals`
- `test_postgres_store_stale_second_settlement_posts_nothing_and_keeps_totals`
- `test_postgres_store_concurrent_two_settlements_post_once`:
  ledger 24 micro, job row 66 micro -> `_totals_match(...) == False`
- `test_service_deferred_close_then_late_measurement_posts_once`:
  deferred close 24 micro, late measurement overwrote totals to 66 micro

This is the C12 S-b job `04c3cce959564d6e807b3176ebefc113` outcome: two
postings attempted, first idempotency keys kept, job totals overwritten.

## Fix (layers)

1. `PostgresStore.settle_job` (`app/ai/store.py`): `SELECT ... FOR UPDATE` on
   the job row inside the transaction; re-reads status under the lock; returns
   the existing job when `settled`, `disputed`, `failed` or `expired`;
   checks existing settlement postings; never overwrites totals.
2. DDL unique index `idx_ai_ledger_one_settlement_per_job_kind` on
   `ai_ledger_entries(job_id, kind)` where kind is `job_compute`, `job_seeder`
   or `job_platform`: a second settlement posting is impossible regardless of
   code path or idempotency key. `UniqueViolationError` returns the existing
   outcome, with transaction rollback (no partial writes, no 500).
3. `MemoryStore.settle_job` uses the stored record as authority, refuses
   terminal statuses and returns the existing outcome.

## Callers and posting writers audit

| file:line | role | covered by |
|---|---|---|
| `app/ai/store.py:3162` | PostgresStore.settle_job definition | row lock + unique index + store tests |
| `app/ai/store.py:1514` | MemoryStore.settle_job definition | stored-status guard + memory test |
| `app/ai/service.py:4517` | only production caller of settle_job | service test, X2 races, 200-run harness |
| `backend/scripts/c13_double_settlement_race.py:229` | race harness caller | 200 runs per pair |
| `app/ai/store.py:3261` | settlement posting INSERT | unique index + row lock |
| `app/ai/ledger.py:323` | Memory ledger settle | MemoryStore guard |
| `app/ai/store.py:3541` | credit posting (purchase) | not a settlement posting |
| `app/ai/store.py:3570` | post_ledger (only caller service.py:1678, `verification_compute`) | not a settlement posting |

## Race proof: 200 runs per pair across two processes

Script `backend/scripts/c13_double_settlement_race.py` creates a fresh
temporary database per pair, runs two spawned processes with a shared
barrier, and pastes `ledger_invariants.py` per pair.
Result (`/home/yatich/c12-evidence/c13-race-200.log`):

| pair | runs | double postings | totals mismatch | >1 worker paid | ledger | worker errors |
|---|---:|---:|---:|---:|---|---:|
| store (`settle_job` stale race) | 200 | 0 | 0 | 0 | PASS | 0 |
| receipt vs deferred close | 200 | 0 | 0 | 0 | PASS | 0 |
| deferred close vs late measurement | 200 | 0 | 0 | 0 | PASS | 0 |
| abort-path measurement vs receipt | 200 | 0 | 0 | 0 | PASS | 0 |
| sweep vs deferred close | 200 | 0 | 0 | 0 | PASS | 1* |

*The one worker error was an intermittent `StringDataRightTruncationError`
(varchar 128) in the sweep harness, not a double posting; one 50-run rerun
did not reproduce it. Open item to trace before claiming zero harness errors.

## Economic decision

Existing rule stays: a late gateway measurement after a deferred close sets
`gateway_measured_after_settlement` review flag and makes **no second
posting**. In S-b data the affected job charged 24 micro (output 0) while the
late gateway measurement was 15 completion tokens (receipt total 66 micro);
the difference is 42 micro on one job. Any worker correction for this case is
a billing-model change: do **not** implement it here; list under decisions
needed with this amount.

## Permanent tests and break control

- `tests/test_ai_money_races.py` adds three interleavings: deferred close vs
  late measurement, abort-path measurement vs receipt, sweep vs deferred close.
- `scripts/break_tests.py`: C13 control removes the MemoryStore settled-status
  guard; `--only C13/` -> CAUGHT, 1/1 controls proven.
- Scratch-worktree constraint proofs pending.

## Scratch-worktree layer proofs (`/.worktrees/c13-scratch` at `75903af`)

| scratch variant | result | evidence |
|---|---|---|
| remove `FOR UPDATE` + disable status/existing guards, keep unique index (constraint only) | 4/4 pass; duplicate post rejected via `UniqueViolationError` caught, no 500, no partial writes | `c13-scratch-constraint-only.log` |
| remove unique index, keep row lock + guards (lock only) | 4/4 pass | `c13-scratch-no-constraint.log` |
| remove unique index + remove lock/guards + restore `ON CONFLICT (idempotency_key) DO NOTHING` | **3 failed, 1 passed** (stale PG, concurrent PG, service) | `c13-scratch-neither.log` |
