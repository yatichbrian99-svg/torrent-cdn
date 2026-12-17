# C12/Z3 — dispatch-delay `unknown job` (`service.py:3616`)

## Reproduction

* 55 sequential file-order loops of
  `tests/test_ai_dispatch_delay.py::test_the_frame_upload_proof_does_the_same_store_work_for_every_class`
  (pre-fix) all passed; 3-way concurrent loops hit a concurrent `AI_TABLES_DDL`
  setup race (not the target).
* With a real canary dispatcher sharing the lane DB
  (`/home/yatich/c12-evidence/canary_sweeper.py`, `take_canary_assignment` on
  scheduled canary runs), the failure fired on the **first run**:
  `tests/test_ai_dispatch_delay.py:432` -> `ack_pull_started` ->
  `_verified_pull_claim` -> `line 3534: NotFoundError("unknown job")`.
  Captured run: failing class **canary**, canary job id
  `2c2f86236d734a97b4d43af3fc024735`, node id
  `node_ed4ca098da724ce387a880fe` (log `/home/yatich/c12-evidence/z3-repro-node.log`,
  sweeper log `sweeper3.log`; earlier capture job
  `35ca7d7fcc1346a8b5d5be540a1de612` in `z3-repro-1.log`).

## Root cause (test-side)

`_prepare(env, "canary", job_id)` inserted `ai_canary_runs` with
`status="scheduled"` and a synthetic `probe_id="probe_x4_delay"` into the shared
lane DB (`TEST_POSTGRES_URL`). `claim_pull_job(verification=True)` accepts a
scheduled canary, and `_claim_is_live` accepts `scheduled` or `dispatched`, but
the row stays `scheduled` after the harness claim. Any canary sweeper sharing
the DB (the app process's `canary_loop` at startup, or another coordinator) can
`take_canary_assignment` it, find no real probe, set `dispatch_failed`, and
then the already-claimed job fails `_claim_is_live` with `unknown job`.
Production cannot hit this: a canary is only scheduled when its probe exists
and `take_canary_assignment` sets `dispatched` before handoff; no production
reader accepts a `dispatch_failed` canary.

## Fix (test-side)

* `_prepare` creates the canary row in status `dispatched` (the state after the
  dispatcher took it and the handoff succeeded).
* `delay_env` boots the app with `TCDN_AI_CANARY_DISPATCH_BATCH=0`, so its
  background canary sweep cannot take synthetic harness rows.
* Proof: with the same sweeper active, post-fix `take_canary_assignment` took
  0 rows and the proof test passed **3/3**; 55 pre-fix file-order loops plus
  the sweeper reproduction and the full AI lane at the fix commit are recorded.
