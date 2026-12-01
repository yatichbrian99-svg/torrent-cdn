# C9/L4 — detection soak (900 s, owner gate on, aged owners)

Isolated stack: Postgres `c8-pg` (127.0.0.1:55432), Redis `c8-redis`
(127.0.0.1:56379), soak database `soak_1796115065_d9489e`.

Command:

```
scripts/pull_soak.py --duration 900 --clients 24 --workers 24 \
  --park-pool-size 12 --temperature 0 --verification-sample-pct 8 \
  --owners 5 --cheaters 3 --cheat-shared-salt --cheat-prob 1.0 \
  --colluding-pairs 1 --canaries --age-owners-seconds 172800 \
  --no-coordinator-restart --redis-restart-at 999 --kill-interval 9999 \
  --redis-container c8-redis \
  --database-url postgresql://tcdn:tcdn@127.0.0.1:55432/tcdn \
  --redis-url redis://127.0.0.1:56379/0 --out /tmp/l4_soak2.json
```

Environment: `TCDN_AI_VERIFICATION_OWNER_GATE_ENABLED=true`,
`TCDN_AI_CANARY_INTERVAL_SECONDS=60`, `TCDN_AI_CANARY_DISPATCH_BATCH=24`,
`TCDN_AI_VERIFICATION_DAILY_CAP=6000`, `TCDN_AI_REDIS_MAX_CONNECTIONS=200`.

Owners are aged through the production eligibility query: every `users` row is
verified and every `ai_accounts.created_at` is backdated 48 h, so the gate admits
them instead of being switched off (`--age-owners-seconds 172800`).

## Load

```
soak: 24 workers, 24 clients, 900.0s load + 1.2s drain, database soak_1796115065_d9489e
client attempts=9512 ok=9257 failed=0 retried=255
error codes: {'no_eligible_worker': 64, 'pull_handoff_failed': 178, 'worker_stream_incomplete': 13}
jobs by status: {'failed': 178, 'settled': 9270}
settled 9270 for 408069 micro
duplicate executions: 20
ledger invariants: PASS ([])
open holds after sweep: 0 (0 micro)
```

## Verification and canaries

```
verifications_by_status: {'dispatched': 2, 'dispatch_failed': 53,
                          'completed': 352, 'lost_sample': 330, 'scheduled': 8}

canary.deferred          83
canary.scheduled         46
canary.dispatched        43
canary.passed            36
canary.failed             8
canary.observed           4
node.verification_failed  3
canary.confirmed_failure  3
canary.dispatch_failed    2
```

## Per-node outcome

| node kind | owner | jobs | forged | detected | seconds to detection | reputation |
|---|---|---|---|---|---|---|
| cheater | 1 | 480 | 480 | no | — | 50 |
| cheater | 2 | 192 | 194 | **yes** | **396.9** | 30 |
| cheater | 3 | 396 | 396 | no | — | 50 |
| colluding-pair | 4 | 219 | 219 | **yes** | **109.4** | 10 |
| colluding-pair | 4 | 384 | 384 | no | — | 50 |
| honest | 0 | 19 nodes, 353–463 each | 0 | — | — | 50 (all) |

Honest side: `{"nodes": 19, "faults": 0, "suspended": 0, "penalties": 0,
"penalty_events": 0}`.

## What this run establishes, and what it does not

* Detection works through the conviction path: 8 canary mismatches, 3 confirmed
  by a second confirmed probe, 3 strikes, two cheating nodes punished, **no
  honest node penalised** in 15 minutes.
* Time to detection with a 60 s canary cadence: 109.4 s and 396.9 s. The default
  cadence is 600 s (`canary_interval_seconds`), so the default worst case is
  one interval plus re-probe latency, not these figures.
* No node was suspended: the decayed strike weight stayed below the 3.0
  threshold (2 strikes at most), which is the intended ladder — suspension needs
  three confirmed failures inside the decay window.
* Not detection for all three cheaters. A cheater node is only caught when a
  canary lands on it; with 24 nodes and one probe per dispatch round, coverage
  is probabilistic. Raising `canary_dispatch_batch` or lowering the interval
  trades cost for speed.
* Coverage is still the weak link under saturation: 352 of 745 samples completed
  (47.2 %; the rest is 53 dispatch_failed and 8 still scheduled), 330 were
  `lost_sample` because no free park slot could be held. The
  lane is one handoff per parked worker (L1), and at 24 clients/12 parks a
  sample competes with customer traffic for the same slots.
