# C12/Z2b — late abort-path measurement (`capped_by_missing_measurement`)

Job: `d130834db6174b8485d0f9f24d92c8be` (S-a `soak_1797287673_3e255a`, load start 1797287675.34).

## Trace (from the S-a database + gateway logs)

* Job placed t=1142.9 s; worker receipt row written t=1143.1 s (7 frames / 14 tokens).
* Receipt request deferred settlement at t=1143.2 s: `job.settlement_deferred` with
  `window_seconds=5.0`, `via_gateway=true`, receipt 7 tokens; `gateway_measurement_wait_seconds=5.0`.
* Deferred close `_settle_unmeasured_later` woke at t=1148.2 s, found no gateway
  measurement and settled at zero output (`gateway_output_unmeasured`, charged output 0).
* The pull gateway `_pull_events` had received the 7 frames at t=1143.2 s, then waited
  its idle timeout (`TCDN_AI_PULL_GATEWAY_IDLE_TIMEOUT_SECONDS` = soak `idle_seconds=60`)
  and raised `worker_stream_incomplete` at t=1203.2 s. Its `_measured_on_every_exit`
  finally called `gateway.abandon(stream, text)` -> `_write_abandoned` ->
  `submit_gateway_measurement` at t=1203.3 s.
* The measurement therefore landed **60.1 s** after the last frame and **55.1 s** after
  settlement (`job.gateway_measured` t=1203.3, `job.billing_review`
  `gateway_measured_after_settlement` t=1203.3; completion_tokens=14, token_frames=7).
* Exit path: pull gateway abort F1-a (`_measured_on_every_exit` finally ->
  `Gateway.settle_abandoned`/`abandon` background task); task: shielded background
  `_write_abandoned`; budget/lock: no lock, the 5 s deferred close took no account of
  the still-active pull-frame consumer.

## Fix

`Coordinator._settle_unmeasured_later` now calls `_wait_for_late_gateway_measurement`
after the deferral window. If `pull_frames.consumer_age(job_id)` is fresh (<
`pull_gateway_idle_timeout_seconds`), it polls the measurement/job status until that
consumer's idle deadline + 1 s margin, then closes at zero only if no measurement
arrived. With no consumer (or a stale marker), behaviour is unchanged (close at the
window).

## Tests and runs

* New failing-first test `test_a_late_abort_measurement_is_not_capped_by_missing_measurement`
  in `tests/test_ai_deferred_close_deadline.py`: failed before the fix with
  `assert 0 == 14` and `dispute_reason='gateway_measured_after_settlement'`; passes after.
* `test_fifty_late_measurements_per_exit_path_across_two_replicas`: 50 runs for the abort
  exit path + 50 for the final exit path, alternating two coordinator replicas over one
  pool-bound store; all 100 settle with `output_tokens=14` (`capped_by_missing_measurement=0`),
  holds 0.
* Fresh S-a-shaped soak: see `C12` final tables (pending).
