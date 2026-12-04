# Sybil cost of convicting an honest node (C9/L3)

**Status:** analysis, with the measured pieces marked. Every figure here is
either a pasted tool output or an explicit assumption; where it is an assumption
the method for replacing it with a measurement is named.

## 1. What an attacker is trying to do

A sampled job is executed by a primary and then by one or more independent
verifiers. The verdict comes from `app/ai/verification.py::resolve_executions`:

* one **owner** is one vote, so several nodes of one account collapse to a single
  vote;
* a hash is only acted on when at least `verification_majority_owners` (default
  **3**) distinct **eligible** owners agree on it and the owners behind every
  other hash together are strictly fewer;
* an owner that contradicts itself (two nodes, two hashes) is dropped entirely.

An attacker therefore wants either to convict an honest node (make it lose
reputation, accumulate strikes, be suspended) or to escape a verdict on its own
forged output. Both require **eligible owners**, not just nodes.

## 2. What makes an owner eligible

`app/ai/store.py::owner_verification_eligible` (gate:
`verification_owner_gate_enabled`, default on) requires:

| Requirement | Source | Attack cost |
|---|---|---|
| a verified email | `users.verified` | one inbox per account |
| an account at least `verification_owner_min_age_seconds` old (24 h) | `ai_accounts.created_at`, written when the AI key is first minted | ≥ 24 h of waiting per account, not avoidable by paying more |
| a registered node that can be selected | `ai_nodes` (parked for pull, heartbeating) | a real GPU host that passes the admission path |

`created_at` is written server-side on key minting, so the age cannot be
backdated from outside; the 24 h requirement is a *time* cost, the only part of
the attack that money cannot buy.

An ineligible owner's votes are dropped from the count in **both** directions:
it cannot help form a majority and cannot be penalised by one. A fresh farm can
therefore not convict anyone; it can only waste its own executions.

Measured, C9/L1 soak with the gate on but owners created moments earlier
(database `soak_1796108766_3b7610`):

```
             event             | count
-------------------------------+-------
 job.verification_inconclusive |    61
 job.verification_completed    |    50
 verification.owner_ineligible |   388

      o       | count
----------------+-------
 agreed       |     1
 inconclusive  |    49
```

The 388 dropped votes are the gate doing its job on owners that existed only
seconds; not one of the 50 completed verdicts reached `majority`, so none of
those votes could take reputation from anyone.

## 3. Cost to control a majority

To convict an honest node on one verdict the attacker needs **3 eligible
owners** whose nodes actually receive the executions, and enough of them to
outnumber the honest side. With 5 executions (`verification_max_executions`),
an attacker needs 3 of them to be its own: it must win ~60 % of dispatch slots
for the victim's jobs, three times over, for one strike.

Per account, the irreducible costs:

| Item | Cost | Note |
|---|---|---|
| inbox + verification | **assumed** ≤ $1 for a bulk provider | replace with the provider's current bulk rate; the cost only has to exceed the value of one strike |
| account age | **24 h waiting** | cannot be bought down; bounds farm *rate*, not farm *size* |
| a selectable node | **assumed** ≥ one GPU + hosting for a day | the node must be parked/heartbeating and win selection on reputation and latency |
| per-verdict compute | one inference per slot won | paid by the platform for verification runs, so the attacker's own node is paid for its execution |

The strike it buys is bounded by design: one strike is 20 reputation
(`verification_reputation_penalty`), no verdict suspends on its own
(`verification_strike_suspend_threshold` 3.0), a strike halves daily, and
reputation loss is capped at 40/day/account (`verification_reputation_daily_cap`).
So the attacker needs **three** confirmed verdicts inside the decay window
against one honest node to suspend it, each needing its own 3-owner majority and
its own won slots.

## 4. What the conviction rule (C9/L2) changes

Before L2, three colluding owners were enough to take 20 reputation from an
honest node on a disagreement. After L2, a majority only **queues a known-answer
canary** for the disagreeing node; the strike lands only if that canary — whose
accepted hash was recorded by two independent trusted engines before the node
existed — confirms the node cannot reproduce a known answer. A model without a
confirmed probe keeps the lower-confidence majority strike, because there is no
ground truth to appeal to.

The attacker therefore has to do both of these at once:

1. own 3 eligible accounts (24 h old each) that win the victim's execution
   slots, **and**
2. make the victim's node fail a temperature-0 canary that the attacker cannot
   influence.

Point 2 is the part that is not for sale: the canary's accepted output is fixed
before the verdict and is compared against a self-signed receipt from the
victim's own key. An attacker with no control of the victim's node cannot cause
that mismatch, so the *expected* value of the 3-owner farm drops from "one strike
per disagreement" to "nothing, unless the victim is genuinely broken".

Measured, C9/L4 900 s soak with the gate on, five aged owners, three cheaters
and a colluding pair (`docs/tcdn-ai/evidence/C9_L4_detection_soak.md`): 8 canary
mismatches, 3 confirmed failures, 3 strikes, 2 cheating nodes punished at
109.4 s and 396.9 s, **0 honest nodes penalised** (19 honest nodes, faults 0,
penalties 0, suspended 0). No honest node was convicted by a majority.

Residual: a **selectively cheating** operator (forges customer outputs, answers
canaries correctly) passes the canary and is convicted by the majority path
only for models with no confirmed probe. That is the documented trade-off:
canaries catch always-broken nodes cheaply, majorities catch cheaters on models
without ground truth at the cost of the Sybil exposure above.

## 5. Sybil exposure that remains

| Surface | State |
|---|---|
| Owner gate (email + age) | on by default, enforced once per verdict |
| Vote collapsing per owner | enforced in `resolve_executions` |
| Self-contradicting owner | dropped before counting |
| Suspension scope | **node-wide**, not per model: a confirmed failure on one model suspends the node. Broader than the per-model plan, so it can over-punish a multi-model honest node whose single model is broken; it cannot under-punish |
| Canary ground truth | needs two independent trusted engines per probe; a model with none falls back to the majority path |
| Conviction canary when not parked | queued as `scheduled` and dispatched by the canary sweep; a node that never parks again is never confirmed and never struck |

## 6. Open questions

1. What is the real bulk cost of a verified inbox at the provider the operator
   would use? Replace the ≤ $1 assumption and recompute the break-even.
2. Should the age gate be raised above 24 h for models with high verification
   value, or paired with a proof-of-work/payment at signup?
3. Per-model suspension needs a store column and a candidate filter; until
   then the node-wide suspension is the safe (over-broad) choice.
4. Does the canary sweep's 10-minute interval let a selectively cheating
   operator time its forgeries around probes? `canary_interval_seconds` and
   `canary_dispatch_batch` govern this; measure it before relying on canaries for
   time-sensitive detection.
