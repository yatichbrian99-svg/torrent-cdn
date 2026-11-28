# Staging with the pull transport — owner checklist

**Status: not applied.** Nothing in this file has been deployed, and
`render.staging.yaml` is unchanged. It is the ordered list of what an owner has
to do, what to expect, and how to undo it.

Everything below that is a *number* was measured on this branch; everything that
depends on the Render account is marked **unknown** where it could not be
measured from this machine.

---

## 0. What exists today

From `render.staging.yaml` (155 lines, read on 2026-11-28):

| Resource | Type | Plan | Notes |
|---|---|---|---|
| `torrentcdn-staging-ai` | web | free | `APP_ENV=production`, `ENABLE_TCDN_AI=true`, `WEB_CONCURRENCY=1`, single instance |
| `torrentcdn-staging-db` | postgres | free | `torrentcdn_staging`, closed to the internet |
| `torrentcdn-staging-redis` | keyvalue | free | `maxmemoryPolicy: volatile-lru`, closed to the internet |

The AI surface is **mounted** on staging (`ENABLE_TCDN_AI=true`), the pull
transport is **off** (`TCDN_AI_PULL_TRANSPORT` is not set), and the AI store is
the staging Redis.

## 1. What must change for two instances with pull on

**1a. A second Key Value instance for pull state.** Reusing
`torrentcdn-staging-redis` is refused twice over: it is the same URL as
`REDIS_URL`, and its policy is `volatile-lru`, which the startup check rejects
(volatile keys are evicted before their TTL, and a claim lives up to 900 s).

```yaml
  - type: keyvalue
    name: torrentcdn-staging-pull-redis
    region: oregon
    plan: free
    maxmemoryPolicy: noeviction
    ipAllowList: []
```

**1b. Wire it in as `TCDN_AI_REDIS_URL`, not `REDIS_URL`.**

```yaml
      - key: TCDN_AI_REDIS_URL
        fromService:
          type: keyvalue
          name: torrentcdn-staging-pull-redis
          property: connectionString
      - key: TCDN_AI_PULL_TRANSPORT
        value: "true"
```

`REDIS_URL` keeps pointing at `torrentcdn-staging-redis`: tickets, nonces and
rate limits still live there, and the mount decision requires both.

**1c. Check the pools, because the budget is per process per instance.** The
free Key Value plan allows **50 connections** (docs/tcdn-ai/LIMITATIONS.md).
The store builds two pools of the same size on that URL (parks, and everything
non-blocking), so the mount check is:

```
2 * TCDN_AI_PULL_PARK_POOL_SIZE * WEB_CONCURRENCY + TCDN_AI_REDIS_RESERVED_SHARED
  <=  TCDN_AI_REDIS_MAX_CONNECTIONS      # default 50
```

| Shape | Arithmetic | Verdict |
|---|---|---|
| defaults, 1 instance | 2 × 20 × 1 + 10 = **50** | fits exactly (production's shape) |
| defaults, 2 workers | 2 × 20 × 2 + 10 = **90** | refused (90 > 50) |
| park 10, 2 workers | 2 × 10 × 2 + 10 = **50** | fits |
| park 12, 2 instances, 1 worker each | 34 per instance, **68 total** | each instance passes its own check, the 50-connection plan does not |

The mount check is per instance, so a two-instance staging also has to fit the
*sum*: on the free plan that means `TCDN_AI_PULL_PARK_POOL_SIZE=7` or less per
instance (2 × 7 × 1 + 10 = 24 each, 48 together) — which also caps each
instance at 7 concurrent parks. A paid Key Value plan with a higher connection
limit removes the constraint; **the connection allowance of Render's paid Key
Value plans was not measured here (unknown).**

**1d. Two instances.** `numInstances: 2` on the web service is a paid-plan
feature on Render. Staging's web service is `plan: free` today; **whether the
owner's account may run `numInstances: 2` on free was not measured (unknown).**

**1e. `TCDN_AI_REDIS_NOEVICTION_ACK` — only if `CONFIG` is refused.** The
startup probe runs `CONFIG GET maxmemory-policy` on the pull instance. Render
Key Value runs Valkey; **whether it permits `CONFIG` was not measured
(unknown)**. If it does not, the app refuses to boot with a message naming
`TCDN_AI_REDIS_NOEVICTION_ACK`; setting it to `true` is then an operator
assertion, logged as such at startup. Do not set it while `CONFIG` works — it
cannot override a policy the app can read.

## 2. Owner steps, in order

1. Create the `torrentcdn-staging-pull-redis` Key Value instance with
   `maxmemoryPolicy: noeviction`.
2. Confirm the policy by hand from a staging shell:
   `redis-cli -u "$TCDN_AI_REDIS_URL" CONFIG GET maxmemory-policy` →
   expect `noeviction`. If this answers "unknown command", see 1e.
3. Add `TCDN_AI_REDIS_URL` and `TCDN_AI_PULL_TRANSPORT=true`; set
   `TCDN_AI_PULL_PARK_POOL_SIZE=12` if the deployment will have two instances on
   the free plan.
4. Deploy. **Watch the boot log**: a refusal is an ERROR naming
   `TCDN_AI_REDIS_URL`, `TCDN_AI_REDIS_MAX_CONNECTIONS`,
   `TCDN_AI_PULL_PARK_POOL_SIZE` or `TCDN_AI_REDIS_NOEVICTION_ACK`. The app
   does not start when one of them is wrong.
5. Start one pull worker against staging
   (`scripts/ai_worker.py --transport pull --coordinator <staging url>`), then
   scale the web service to two instances.
6. Run `backend/scripts/staging_smoke.py` (see §3) with the API key from
   `scripts/staging_bootstrap.py`.
7. Park/kill drill: kill the worker mid-park, confirm the API answers
   `pull_capacity` only when 10 parks are held on that instance, and that a
   killed replica's park is re-offered (the worker re-parks; nothing is
   re-offered to the same claim).

## 3. Expected smoke output

`staging_smoke.py` currently runs eight steps and prints one line each plus a
verdict. On a healthy staging it ends with:

```
RESULT: PASS — 8/8 steps passed
```

and the steps are, in order: `health`, `status`, `models`, `signup credit`,
`chat (non-streaming)`, `chat (streaming)`, `balance and usage`,
`ledger invariant` (or `[SKIP] 8. ledger invariant --skip-ledger was passed`,
which is not a full pass).

**The pull case is not in the script yet.** R1 asks for a ninth step — park, run
a job through the OpenAI gateway, settle — and it has not been written. Until
it is, a PASS above proves the staging API works over **push**; it says nothing
about the pull transport. Do not read 8/8 as pull coverage.

## 4. Rollback

1. Set `TCDN_AI_PULL_TRANSPORT=false` and redeploy: the pull routes disappear
   and the startup policy probe is skipped (it only runs when pull is on).
2. If the AI surface must come down entirely, set `ENABLE_TCDN_AI=false` and
   redeploy. `/api/ai/v1/*` and `/v1/*` return 404 and `AI_TABLES_DDL` stops
   running; nothing is dropped.
3. Delete the pull Key Value instance only after both steps above. Deleting it
   while pull is on removes every park, claim and frame stream on the next
   restart, which the workers see as `pull_store_unavailable` (stable, retried).
4. Scale the web service back to one instance before lowering
   `TCDN_AI_PULL_PARK_POOL_SIZE`, never after: the budget check is at boot, so a
   mid-flight change is not re-validated.

## 5. What this checklist does not cover

* Verification over pull (C5/V2) — not implemented on this branch, so a pull
  job is still `pull_unverified` in the sampler.
* Any lease/requeue protocol. A pull job is at-most-once: once claimed it is
  never re-offered.
* Production. `render.yaml` is unchanged and `ENABLE_TCDN_AI` remains absent
  there.
