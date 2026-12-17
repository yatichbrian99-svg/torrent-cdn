# C13/Y2: adversarial review of the orphan-hold sweep (`bdb259b`)

## How orphans arise

`Coordinator._place` (`app/ai/service.py:873-897`) calls `store.place_hold`
(separate transaction) and then `store.create_job` (second transaction).
A crash or DB pool timeout between the two commits leaves an open `ai_holds`
row with no `ai_jobs` row. The exception cleanup calls `release_hold`, but
that call can lose the same pool (2 such holds in C12 S-b: `80644538...`
294 micro, `bc371797...` 303 micro).

## What the sweep does and when

`PostgresStore.expire_stale_jobs` (`app/ai/store.py:3081`)
updates `ai_holds` to `released` where `status='open'`, `created_at` older
than 60 s, and no `ai_jobs` row exists. MemoryStore does the same with its
clock (`store.py:1482-1490`). It returns only expired job ids, not orphan ids.

## Attacks and defects

1. **Mid-placement hold older than 60 s.** A placement paused >60 s between
   `place_hold` and `create_job` has no job row yet; the sweep releases its
   hold. `create_job` then commits the job. The job now exists with a released
   hold. Postgres `settle_job` updates `ai_holds SET status='settled' WHERE
   job_id=$1` without checking the hold was open, so it can post a charge
   whose reservation was already freed; another request can spend that
   money, risking `no_negative_available`. MemoryStore `ledger.settle` raises
   `hold is no longer open`, so the two stores disagree.
   Required failing test: set hold `created_at` 120 s old, no job row, run
   sweep, then `create_job`, then settle; assert hold stays open or placement
   cannot complete, and no charge without an open hold.
2. **Settled job's hold released twice.** The sweep uses
   `WHERE status='open'`, so a `settled` or `released` hold is never changed;
   safe. Test still needed: `settled` hold + old job + no job row condition
   does not change status.
3. **Race with settlement.** Sweep expires a `placed` job and releases its
   open hold in one transaction; `settle_job` locks the job row with
   `FOR UPDATE` (C13/Y1) and sees `expired`, posting nothing. If settlement
   wins the row lock first, sweep's `FOR UPDATE SKIP LOCKED` skips the job.
   Covered by `test_sweep_racing_deferred_close_posts_once`; add direct
   settle-vs-orphan-sweep test.
4. **No status guard in Postgres settlement on holds.** Even after a hold is
   released or settled, settlement does not verify it was open; fix should
   reject or record no-charge when no open hold exists.
5. **Sweep returns no orphan hold ids** and has no audit row, so operators
   cannot see how many orphan holds were freed. Observation gap, not a money
   defect.

## Status

No code change made yet (pending failing tests). Proposed fix: make
place_hold + create_job atomic or make create_job verify its hold is open,
and make Postgres settle_job require an open hold before posting.
