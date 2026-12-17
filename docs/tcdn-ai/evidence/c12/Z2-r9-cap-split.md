# C12/Z2 — R9 "capped below receipt: 3 jobs, honest=3" in S-a and S-b

Source: C11 S-b (`soak_1797287051_d99187`) and C11 S-a
(`soak_1797287673_3e255a`), `ai_audit_log` per job and `ai_jobs`. Both runs
reported `jobs_with_output_capped_below_receipt = 3`,
`honest_jobs_with_output_capped_below_receipt = 3` (all nodes honest).

## The six jobs

| # | run | job id | placed (UTC) | node | receipt output tokens | gateway measured output tokens | how it ended | audit trail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | S-b | `3b19809a68be4eeb8581dc8225a7c556` | 22:29:09.871 | `node_19c45f6a83dc6280166204ea` | 6 | none (0 measured) | settled, charged output 0 | placed; `job.settlement_deferred` 22:29:12.847 (window 5 s, receipt 6); `job.billing_review` 22:29:18.8 `gateway_output_unmeasured` (`gateway_measured: false`); `job.settled` 22:29:18.849 `billed_from: gateway_measurement_absent` |
| 2 | S-b | `3e0bf9f288d347bfbf9df09a05d4e811` | 22:28:51.718 | `node_d93e1a553cb0fd552789dd30` | 5 | none | settled, charged 0 | deferred 22:28:54.735; review 22:29:00.633 (`gateway_output_unmeasured`); settled 22:29:00.674 |
| 3 | S-b | `75d36917810f4ddc9279e34eefcbda47` | 22:28:34.25 | `node_d93e1a553cb0fd552789dd30` | 5 | none | settled, charged 0 | deferred 22:28:37.502; review 22:28:43.178; settled 22:28:43.263 |
| 4 | S-a | `01c26a23cb654130a7e1b17f41ed58f2` | 22:43:35.917 | `node_6b4b3bb5f600a783e2652ffd` | 6 | none | settled, charged 0 | deferred 22:43:36.129; review 22:43:41.232; settled 22:43:41.239. Placed 2.8 s after the worker kill at 540.1 s (22:43:33.4) |
| 5 | S-a | `95f21f314d8e4590bfdf136c24a95c88` | 22:53:36.268 | `node_5af715c8b3bd7058bf9a7b1f` | 3 | none | settled, charged 0 | deferred 22:53:51.481; review 22:53:56.493; settled 22:53:56.495. After the coordinator restart at 22:53:33.3 and during the worker kill at 22:53:51.3 |
| 6 | S-a | `d130834db6174b8485d0f9f24d92c8be` | 22:53:35.923 | `node_1c5a61287f7866efea449c05` | 7 | **14 tokens, 7 frames, at 22:54:36.309** | settled at 0 output; measurement arrived 55 s later | deferred 22:53:36.156; review 22:53:41.176 (`gateway_output_unmeasured`); settled 22:53:41.181 `gateway_measurement_absent`; `job.gateway_measured` 22:54:36.309 (7 frames); `job.billing_review` 22:54:36.38 `gateway_measured_after_settlement` (charged 0, measured 14) |

Client outcome: the C11 soak did not record the outcome per job id, so what
the client saw is not measured per job. What the DB shows:

* Jobs 1-5: no gateway measurement was ever written for the job and no frame
  was consumed by the gateway. By the gateway's every-exit measurement
  contract, zero output reached the customer; the output billed at 0 is the
  lower-count-wins rule on a delivery of 0 tokens (the same shape as the 503
  `Service is busy` shed after a handoff, 102 in S-b / 11 in S-a, which
  happens between the handoff and the first frame).
* Job 6: the gateway read 7 token frames (the client received 7 content
  chunks), the worker's frame upload never completed the final frame, the
  frame stream was deleted, and the gateway's 60-s idle window expired with
  `worker frame stream went idle` (S-a has one such error code). The
  abandonment path (`settle_abandoned` -> `_write_abandoned`) then wrote the
  measurement at 22:54:36: 7 frames, `completion_tokens = max(7,
  estimate_tokens(text)) = 14`. The job had already been settled at zero
  output 55 s earlier by the R9 deferral window, so 7 frames of delivered
  output were billed at 0 and flagged for review instead of re-charged.

## Decision (with data)

* **5 of 6 are the intended lower-count-wins (customer shortfall).** The
  customer received no output; billing 0 output tokens for 0 delivered tokens
  is the rule working. They are not a billing loss to the customer.
* **1 of 6 is a defect class: a late measurement after a zero-output close.**
  The customer received 7 frames and was charged 0 output tokens because the
  job's 5-s R9 window closed while the gateway stream was still open. The
  ledger policy is deliberate (a settled charge is never rewritten; the job is
  flagged `gateway_measured_after_settlement` for an operator), but the cap
  was not justified by a measurement at settlement.
* Root of job 6's 55-s gap: the gateway stream was reading frames and waiting
  for the final frame while its job was closed at the 5-s R9 deadline. The
  frame upload lost its final frame (the route deletes the stream when the
  upload ends without it), so the client waited for the gateway idle timeout
  (60 s). Why the final frame never arrived is not root-caused; the feasible
  fix direction for the next item is a liveness signal for an open gateway
  stream (the coordinator can see the frame consumer's progress key
  `ai:pull:*:{job}:progress`) so the deferral close waits while frames are
  being consumed, bounded by the idle timeout.

## The split metric (test first)

Test: `backend/tests/test_ai_soak_report.py::test_the_r9_cap_split_names_a_real_shortfall_and_a_missing_measurement`
(added before the code: failed with `KeyError: 'capped_by_customer_shortfall'`;
after the change 20 passed in the file).

Rule for every honest settled job with `charged < receipt claim`:

* `capped_by_customer_shortfall`: a gateway measurement exists at or before
  `ai_jobs.settled_at` (the measured count is what the gateway delivered), or
  no measurement exists and the soak client received **0 content characters**
  for the job (`chatcmpl-{job_id}` seen with no content).
* `capped_by_missing_measurement`: no measurement at settlement with the
  client missing (conservative) or having received content, or a measurement
  that arrived after `settled_at` while the client received content. **Must be
  0.**

Implementation (`backend/scripts/pull_soak.py`, commit `a3c5961`):

* `ClientStats.delivered_output` + `note_delivery()`, filled in
  `_one_completion`: the chunk `id` is `chatcmpl-{job_id}` and content is
  counted from `choices[0].delta.content`; every attempt records the delivery
  in a `finally` block, so a failed stream still records what the client got.
* `deferral_stats()` SQL now also selects `ai_jobs.settled_at` and the
  measurement `completion_tokens` from the `job.gateway_measured` audit
  detail, and takes `delivered: dict[str, int] | None` (client map; a job the
  client never saw is 0).
* `deferral_summary()` returns `capped_by_customer_shortfall`,
  `capped_by_missing_measurement`, `missing_measurement_job_ids` in addition
  to the existing counters; the soak summary prints the split line.
* `_db_report()` / `_run()` pass `stats.delivered_output` through.

On the C12 S-b rerun at `e9add61` (old script, no split printed): 11 closed
without measurement, 9 zero-output closures, 9 capped below receipt, all 9
settled at 0 output with no measurement (shortfall by the rule above, pending
the split print).
