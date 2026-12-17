# C12/Z4 — dispatch-delay effect-size guard proof

Guard in `tests/test_ai_dispatch_delay.py`:

* `KS_ALPHA = 0.01`: two-sample KS p-value must be below 0.01.
* `KS_MIN_EFFECT_MS = 5.0`: and the absolute **median** shift on `ack_ms` or
  `first_frame_ms` must be at least 5.0 ms. Reason: significance alone is not a
  leak — a loaded host shifted the ack median by **1.05 ms** and p fell to
  **0.0002**; a real class-dependent channel shifts the median by far more.

Scratch worktree `.worktrees/c12-z4` at `1e54544`; injection in
`ack_pull_started` when `target.kind == "verification"`:
`await asyncio.sleep(ms/1000)`; removed with `git checkout -- app/ai/service.py`.

| run | injection | result | measured (ack_ms KS) |
| --- | --- | --- | --- |
| `z4-5ms.log` | 5 ms | **FAIL** `AssertionError: the timing channel is open` | customer vs verification D=0.6400 p=0.0000 shift **6.22 ms**; verification vs canary D=0.6450 p=0.0000 shift **6.25 ms** |
| `z4-2ms.log` | 2 ms | PASS (below the 5 ms material-effect threshold) | verification shifts 3.26 / 2.63 ms, p=0.0000; guard passes by design |
| `z4-clean.log` | removed | PASS | all ack/first-frame shifts <= 0.70 ms, p >= 0.1668 |

Honest limit: a 2 ms class-dependent delay is statistically significant but
below the 5 ms material-effect threshold, so the guard does not fail on it; at
5 ms (and above) the test fails as required. Logs are in
`/home/yatich/c12-evidence/z4-{5ms,2ms,clean}.log`.
