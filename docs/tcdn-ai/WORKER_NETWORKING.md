# Worker networking: push, and the pull channel

Status: **push and pull are both implemented on this branch; neither is enabled
in `render.yaml`.** C2 added the signed `transport` field, scheduler filters and
server-derived health. C3 added the Redis-backed park/claim/wake channel
(`POST /api/ai/v1/nodes/{node_id}/pull`, up to 25 s, 204 on timeout). C4
completes the loop: an authenticated start ack, a streaming frame upload, a
gateway consumer that reads the same sealed frames out of Redis, and
`scripts/ai_worker.py --transport pull`. The surface is mounted only when
`TCDN_AI_PULL_TRANSPORT=true` and `REDIS_URL` is set. It is **gateway-only**,
**at-most-once**, and **excluded from verification**; a NAT worker needs no
inbound port. See §11 for the operator runbook.

## 1. What happens today

Every job travels over a connection the **coordinator** opens:

1. The worker registers (`POST /api/ai/v1/nodes/register`) with an `endpoint`
   field — the HTTPS URL it serves. The body is a self-signed envelope
   (Ed25519 over `tcdn-ai/node-register/v1`) **and** the request needs an API
   key with the `worker` scope. `transport` defaults to `push`; `pull` is
   accepted and stored; a pull node can be selected only through the C3 park
   path (see §3).
2. It heartbeats every 30 s (`POST /api/ai/v1/nodes/heartbeat`), signed with
   its identity key. This route has **no API-key dependency**: the signature
   against the already-registered node key is the authentication.
3. Placement drops nodes with no heartbeat in the last 120 s
   (`HEARTBEAT_TIMEOUT_SECONDS`) and nodes that are suspended. Health is
   **derived by the coordinator from heartbeat age**; the heartbeat's
   `relay_reachable` field is accepted for compatibility and ignored (C2/P2).
   A worker cannot make itself placeable or unplaceable with that boolean.
4. The gateway dials the winner: `POST {endpoint}/v1/jobs`
   (`gateway.http_worker_transport`), checks the TLS scheme (HTTPS, except
   loopback) and streams the worker's encrypted frames back **on that same
   response**.
5. `dispatched_at` is written just before the first byte can reach the worker;
   in direct/SDK mode it is written before the ticket is returned. It is a
   `TIMESTAMPTZ` column (K2), **not a job status** — the status stays `placed`.
   Once set, `abandon_placement` refuses, so a post-dispatch failure is left to
   the sweep rather than releasing a hold under a job that may be running.
6. The worker posts its signed receipt (`POST /api/ai/v1/jobs/{job_id}/receipt`;
   signature only, no API key), which is what bills the job.
7. A job that never settles is expired by the TTL sweep after
   `JOB_TTL_SECONDS = 900` (15 min) from creation, which also releases the
   hold. There is no 60 s per-job upload deadline in the code today.

So registration and heartbeats are outbound, but **the work itself is
inbound**.

## 2. Consequence

A worker behind NAT, CGNAT, a home router, a corporate firewall, or a laptop on
mobile data:

- registers successfully (outbound works);
- looks healthy on the heartbeat-age rule (`/api/ai/v1/status` counts it), then
  fails every placement with `worker_unreachable` (or `worker_rejected_job` if
  something answers), because the coordinator cannot open a TCP connection;
- and the job holds credits until the 900 s sweep expires it.

Tunnels (cloudflared, Tailscale Funnel, ngrok) are the only way to contribute
such a machine today, which excludes the "share your idle GPU" story.

## 3. What C2 and C3 added

`ai_nodes.transport` is `VARCHAR(16) NOT NULL DEFAULT 'push'` (idempotent
`ALTER`), set from the signed registration payload, and a change is audited as
`node.transport_changed` with `from`/`to`. The scheduler applies hard filters
**before scoring**:

| Candidate | Placement | Rejection |
|---|---|---|
| `pull` node, SDK/direct placement | never | `pull_requires_gateway` |
| `pull` node, gateway placement, not parked | never | `pull_not_parked` |
| `pull` node, gateway placement, parked | allowed | — |
| `push` node with empty endpoint | never | `no_endpoint` |
| unknown transport value | never | `unknown_transport` |

C3 fills `parked` from Redis at selection time and re-checks it at claim. A
push node's score, winner and counts are pinned unchanged in
`tests/test_ai_components.py`. The admin route `GET /api/ai/v1/admin/workers`
reports registered/healthy counts per transport, `pull_unverified` and a
`pull_runtime` block (parked count, active parks, capacity, pool size, frames in
flight, dispatch p50/p95, skipped/early-failed/backpressure/idle/strike
counters). The public `/api/ai/v1/status` payload keeps its old keys.

### C3 keys and lifecycle

| Key | Value | TTL |
|---|---|---|
| `ai:pull:park:{node_id}` | `{park_id, instance_id, parked_at}` | `TCDN_AI_PULL_PARK_TTL_SECONDS` (40) |
| `ai:pull:queue:{node_id}:{park_id}` | sealed job JSON, list | `TCDN_AI_PULL_QUEUE_TTL_SECONDS` (60) |
| `ai:pull:nonce:{node_id}:{nonce}` | replay marker | `TCDN_AI_PULL_NONCE_TTL_SECONDS` (120) |
| `ai:pull:claimed:{job_id}` / `started:{job_id}` | handoff/start markers | queue TTL |
| `ai:pull:frames:{job_id}` | sealed frame stream (token frames + final receipt) | `TCDN_AI_PULL_FRAME_TTL_SECONDS` (300) |
| `ai:pull:frames:progress:{job_id}` | last time the gateway read the stream | frame TTL |
| `ai:pull:inflight:{node_id}:{park_id}` | popped-but-unclaimed handoff | park TTL |
| `ai:pull:strikes:{node_id}` / `backoff:{node_id}` | consecutive start-window failures / suppression deadline | backoff cap (300 s) |

All ids in these keys are opaque (node id, park id, job id); no key or value
ever contains prompt or completion text. `tests/test_ai_pull_canary.py` scans
Redis keys and values, every Postgres table, the audit table and coordinator
logs after completion, cancellation, an expired start, a killed worker and a
killed replica, and enforces this key grammar.

Every park generates a random `park_id`; there is **no `SET NX`**. A newer park
simply overwrites the key, and a claim reads only the current key and LPUSHes to
that park's queue. An older request keeps blocking on its own queue and never
receives a later job; its cleanup compares the value before deleting, so it
cannot remove the replacement key. This is the zombie-park rule (R1), tested in
`tests/test_ai_pull.py` and across two processes in
`tests/test_ai_pull_two_replicas.py`.

The claim is DB-first: `mark_dispatched` runs the conditional
`UPDATE ... WHERE dispatched_at IS NULL AND status='placed'`, then the sealed
envelope is pushed. If the push fails, or the parked worker does not acknowledge
start within `TCDN_AI_PULL_START_TIMEOUT_SECONDS` (default 30), the job fails
early, the hold is released, and a late receipt is refused with `job_failed`.

### Built in C4

The worker loop lives in `scripts/ai_worker.py --transport pull` (or
`TCDN_AI_WORKER_TRANSPORT=pull`); it binds no listener. It parks with jittered
exponential backoff, signs the start ack before executing, uploads the worker's
sealed frames to `POST /api/ai/v1/jobs/{job_id}/pull-frames`, and reports a
failure it cannot run with `POST /api/ai/v1/jobs/{job_id}/pull-fail`. The
gateway consumes the stream with `XREAD BLOCK` and produces the identical SSE,
JSON, `GatewayMeasurement` and shadow row the push path produces.

Still not built or deliberately excluded: verification over pull (the scheduler
rejects pull nodes `pull_unverified`), confidential/attested work over pull, a
lease/requeue protocol (a claimed job is at-most-once and never re-offered), and
`render.yaml` enablement. A worker that dies after popping cannot hand the job
back.

The pull surface needs a **shared Redis**; with `TCDN_AI_PULL_TRANSPORT=true` and
no `REDIS_URL`, `decide_ai_mount` refuses to mount AI with an ERROR naming both
settings. The flag defaults off, and off means the routes are absent from the
route table, not merely refusing requests.

## 4. The park endpoint (implemented)

The worker inverts the direction. It parks a request on the coordinator; the
coordinator answers that request with a job when it has one for that node.

```
worker                                   coordinator
  |  POST /api/ai/v1/nodes/{id}/pull  (signed + worker key, wait <= 25 s)
  |--------------------------------------->|  writes a random park key, BLMOVE-compatible park
  |                                        |  ... placement selects this node ...
  |<---------------------------------------|  200 {job_id, claim_id, sealed, ticket}
  |  POST /api/ai/v1/jobs/{job}/pull-start  |  signed ack over {job_id, claim_id}
  |--------------------------------------->|
  |  POST /api/ai/v1/jobs/{job}/pull-frames |  streamed sealed frames, then final receipt
  |--------------------------------------->|  XADD -> gateway XREAD -> SSE/JSON
```

The route returns 204 on timeout, 503 `pull_capacity` + `Retry-After` when this
instance has no free park slot, and 503 `pull_store_unavailable` + `Retry-After`
when Redis fails. It holds **no database connection while parked**: the node
lookup and signature check finish before the blocking pop, and client disconnect
cancels the pop.

Long-poll, not WebSocket: a plain HTTPS POST survives every proxy in the path
(Render, Cloudflare), 25 s is under their idle timeouts, and backpressure is one
parked request per node. The frame upload follows the ack and is itself a
streaming POST, so a proxy only has to forward a bounded body; the worker still
posts its signed receipt through the frames (the interim receipt route remains
for push and for compatibility).

### Redis connection budget

A blocking pop holds one connection per parked worker. The plan in
`render.yaml` is Render Key Value **free** (25 MB), whose documented limit is
**50 connections** (`render.com/docs/compute-plans`, Key Value tab). C3 uses a
**dedicated bounded pool** (`TCDN_AI_PULL_PARK_POOL_SIZE`, default **20**) and a
per-instance parked cap (`TCDN_AI_PULL_MAX_PARKED_PER_INSTANCE`, default 200)
that is lowered to the pool size, i.e. **20**. Above the cap, parking returns 503
**before** a connection is taken. A second, non-blocking pool of the same size
serves tickets, nonces and rate limits on the pull store, so one worker holds
2 × 20 + 10 reserve = 50 connections — the whole free-plan budget. A live test
holds every park slot and proves the shared client still answers.

Privacy invariant: only ciphertext sealed to the node's session key may be
written to a queue; plaintext must never touch Redis or Postgres, and no key is
derived from prompt text. `tests/test_ai_pull_live.py` scans every pull key and
value for a canary.

## 5. Authentication on the pull path

A park needs **both** a `worker`-scoped API key **and** a signed envelope over
`{node_id, park_nonce, wait_seconds, sent_at}` in domain `tcdn-ai/pull/v1`,
verified against `nodes.identity_public_key`. The nonce is stored in Redis with
a TTL and is single-use, and `sent_at` must be within
`TCDN_AI_PULL_CLOCK_SKEW_SECONDS` (30). So a leaked API key alone cannot park
for another node, a wrong-scope key is refused, and a replayed or stale request
is refused. Tests: `test_a_leaked_key_cannot_park_for_another_account`,
`test_wrong_scope_stale_time_and_wait_cap_are_refused`,
`test_park_nonce_is_single_use`.

## 6. Failure semantics

Today, for push nodes:

| Event | Behaviour |
|---|---|
| No endpoint on the chosen node | `no_endpoint` now rejects it during placement; `gateway`'s `no_worker_endpoint` remains as defence in depth |
| Worker refuses the POST | `worker_rejected_job`; the gateway abandons the placement, because dispatch was not marked |
| Connection drops before/while streaming | `worker_unreachable`; after dispatch the job cannot be abandoned, so the sweep expires it and frees the hold |
| Empty or truncated frame stream | `worker_empty_response` / `worker_stream_incomplete`; same sweep path |
| Client disconnects mid-stream | the gateway has already dispatched; the worker's receipt still settles what it produced |
| Coordinator dies after dispatch | `dispatched_at` is set; the job stays `placed` until the 900 s sweep expires it |
| Duplicate dispatch attempt | `job_already_dispatched` (409) |

For pull mode: the claim sets `dispatched_at` before the push (a job handed to a
parked worker has left the coordinator), so `abandon_placement` refuses it. If
the push fails, or start is not acknowledged within the 30 s window, the job
fails **early** with `pull_handoff_failed` / `pull_start_timeout`, releases the
hold immediately, and is never re-offered; a later receipt is refused
`job_failed`. If the coordinator dies between claim and push, the durable sweep
still expires the job at 900 s. The partial-delivery billing semantics are the
same as push's `worker_stream_incomplete`: no receipt means no billing.

| Frame-phase event | Behaviour |
|---|---|
| Upload before the start ack | `409 pull_not_started`; the frame stream is not created |
| Replayed upload | `409 pull_upload_replayed` |
| No consumer / stalled consumer / full stream | `503 pull_backpressure` with `Retry-After: 2`; the upload is aborted and its stream deleted |
| Frame over the protocol cap | `413 bad_frame` |
| Body over `TCDN_AI_PULL_UPLOAD_MAX_BYTES` | `413 pull_upload_too_large` |
| Missing final receipt | `422 bad_frame`; no stream left behind |
| Gateway idle (default 30 s) with no frame | `503 worker_stream_incomplete` and the job fails early |
| Client disconnect / gateway exit | the Redis stream is deleted; the job is never re-offered |
| Redis lost mid-upload or mid-consume | fail closed with a stable error; the worker keeps parking and a new job succeeds after Redis returns (`tests/test_ai_pull_redis_outage.py`) |

## 7. Redundant execution and pull nodes

A sampled verification is an ordinary signed ticket for a **different operator**,
built by `_schedule_verification`. In gateway mode `_collect_verification`
fetches that assignment and `run_verification` dials the verification node's
`endpoint` through the same push transport. C3 added a hard filter and C4 keeps
it: the verification placement sets `Requirements.verification=True`, and every
pull node is rejected with `pull_unverified` because a verification run must not
travel over the unverified transport.
The admin report counts every registered pull node as unverified rather than
silently sampling it and failing the second run.

## 8. `max_worker_concurrency`

This is a coordinator setting (`default 4`), used to turn a heartbeat's
`queue_depth` into `load = queue_depth / max_worker_concurrency`. The worker
does **not** advertise a concurrency value on the wire, so there is nothing for
a pull node to "lower". C3 keeps **one current park per node**: a second park
replaces the first, which becomes a zombie. Multiple concurrent parks per node
need a concurrency field and a queue selection rule; neither ships.

## 9. Alternatives

| Option | Why not |
|---|---|
| A relay the worker connects to and the coordinator dials | It does remove the worker's inbound port, but it does not "move NAT" for the coordinator: both sides dial out to a third party. The real cost is an extra deployment and an extra party that sees ciphertext plus traffic metadata, for a job the coordinator already relays in gateway mode. |
| WebSocket from worker to coordinator | Works, but adds a protocol upgrade through Cloudflare, a second auth path and framing/backpressure code that long-poll gets from HTTP. Worth revisiting for latency-heavy streaming. |
| Requiring Tailscale/cloudflared on every worker | What staging does today. Fine for operators, unacceptable as the documented way to contribute a home GPU. |
| Polling for work on the heartbeat response | Couples liveness to work and bounds dispatch latency to the 30 s beat. |

## 10. Resolved questions

- **Verification over pull: no.** Pull nodes are excluded from the sample and
  reported as `pull_unverified` (Section 7).
- **One parked request per node.** A second park replaces the first; N-per-node
  needs a concurrency field and a queue selection rule (Section 8).
- **Park auth needs both** the worker-scoped API key and the signed envelope;
  start/fail/frames add a signed claim proof (Section 5).
- **Health stays heartbeat age.** Parkedness only affects placement, not health.

## 11. NAT worker runbook

This is the operational procedure for a worker with no reachable inbound port
(home GPU, CGNAT, corporate firewall, laptop).

1. **Egress only.** Allow outbound TCP 443 (or the coordinator's URL port) and
   DNS to the coordinator host. The pull worker opens no listening socket; the
   push worker's `--host/--port` and TLS certificate are not used.
2. **Configuration.** Set `TCDN_AI_COORDINATOR_URL` (the coordinator root, e.g.
   `https://ai.example.com`), `TCDN_AI_WORKER_API_KEY` (a `worker`-scope key) and
   `TCDN_AI_WORKER_TRANSPORT=pull`; run `python scripts/ai_worker.py` (or pass
   `--transport pull`). `scripts/worker.env.example` lists the full set. Register
   once with `"transport": "pull"` and an empty `endpoint`; the node id is
   derived from the identity key, not chosen.
3. **Clock.** The park envelope and the start/fail/upload proofs must be within
   `TCDN_AI_PULL_CLOCK_SKEW_SECONDS` (30). Keep NTP enabled; a skewed host is
   refused `stale_pull_request`, never silently accepted.
4. **Proxy idle limits.** The park is a 25 s long-poll. A proxy that closes idle
   connections sooner than that will surface as repeated `RemoteProtocolError`
   retries; raise its idle timeout above 25 s, or terminate TLS at the
   coordinator and let the worker dial that directly.
5. **Redis durability.** The pull rendezvous is Redis. If the deployment uses a
   non-persistent Key Value plan, a Redis restart loses parked handoffs: workers
   re-park automatically, and a job already claimed but never uploaded fails at
   the start/idle bound with no billing. This is the intended at-most-once
   trade-off, not a retry queue.
6. **Connection budget.** Parks and frame streams share the dedicated pull pool
   (`TCDN_AI_PULL_PARK_POOL_SIZE`, default 20) and the non-blocking side pool,
   which is sized to the same number. Each gunicorn/uvicorn worker process
   builds both pools; the fleet uses
   `2 * pool * WEB_CONCURRENCY + TCDN_AI_REDIS_RESERVED_SHARED` connections
   against `TCDN_AI_REDIS_MAX_CONNECTIONS` (default 50, the free Render Key
   Value limit). The mount decision refuses to boot when that sum is over
   budget — production's shape is 2 × 20 × 1 + 10 = 50.
7. **Verify.** Watch `GET /api/ai/v1/admin/workers` → `pull_runtime`: `parked`
   should be 1 per idle worker, `frames_in_flight` should return to 0 after each
   job, and `dispatch.idle_timeouts` / `backpressure_aborts` should stay flat.
   `pull_runtime.strikes` rising means the worker is missing its start window;
   check its clock and event-loop stalls before re-registering it.
8. **Do not** carry confidential or verification work over pull: the scheduler
   rejects both by design. Use a push worker with a real HTTPS endpoint (or a
   tunnel) for those.

