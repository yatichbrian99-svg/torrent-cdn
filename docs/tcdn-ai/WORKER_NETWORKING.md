# Worker networking: push, and the C3 pull channel

Status: **push and pull are both implemented on this branch; neither is enabled
in `render.yaml`.** C2 added the signed `transport` field, scheduler filters and
server-derived health. C3 adds a Redis-backed park/claim/wake channel:
`POST /api/ai/v1/nodes/{node_id}/pull` parks for up to 25 s and returns 204 on
timeout, and a placement for a pull node claims the job in Postgres and pushes
it to the current park. The surface is mounted only when
`TCDN_AI_PULL_TRANSPORT=true` and `REDIS_URL` is set. It is **gateway-only**,
**at-most-once**, **unverified** (C4), and a full worker-side loop and frame
upload do not exist; see the gaps at the end of §3.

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
`pull_runtime` block (parked count, active parks, capacity, pool size, dispatch
p50/p95 and skipped/early-failed counters). The public `/api/ai/v1/status`
payload keeps its old keys.

### C3 keys and lifecycle

| Key | Value | TTL |
|---|---|---|
| `ai:pull:park:{node_id}` | `{park_id, instance_id, parked_at}` | `TCDN_AI_PULL_PARK_TTL_SECONDS` (40) |
| `ai:pull:queue:{node_id}:{park_id}` | sealed job JSON, list | `TCDN_AI_PULL_QUEUE_TTL_SECONDS` (60) |
| `ai:pull:nonce:{node_id}:{nonce}` | replay marker | `TCDN_AI_PULL_NONCE_TTL_SECONDS` (120) |
| `ai:pull:claimed:{job_id}` / `started:{job_id}` | handoff/start markers | queue TTL |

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

### Not built in C3

No frame upload, no gateway consumer, no worker-side claim loop, no verification
over pull (pull nodes are excluded and reported unverified), and nothing is
enabled in `render.yaml`. A pull job is **at-most-once**: once claimed there is
no re-offer, and a worker that dies after popping cannot hand the job back.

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
  |--------------------------------------->|  writes a random park key, BLPOPs its queue
  |                                        |  ... placement selects this node ...
  |<---------------------------------------|  200 {job_id, sealed}  |  204 on timeout
  |  POST /api/ai/v1/jobs/{job}/receipt     |  (unchanged; this is what bills)
  |--------------------------------------->|
```

The route returns 204 on timeout, 503 `pull_capacity` + `Retry-After` when this
instance has no free park slot, and 503 `pull_store_unavailable` + `Retry-After`
when Redis fails. It holds **no database connection while parked**: the node
lookup and signature check finish before the blocking pop, and client disconnect
cancels the pop.

Long-poll, not WebSocket: a plain HTTPS POST survives every proxy in the path
(Render, Cloudflare), 25 s is under their idle timeouts, and backpressure is
one parked request per node. The frame upload is still **not built**, so the
pull path currently ends at the claim; the existing receipt route is unchanged.

### Redis connection budget

A blocking pop holds one connection per parked worker. The plan in
`render.yaml` is Render Key Value **free** (25 MB), whose documented limit is
**50 connections** (`render.com/docs/compute-plans`, Key Value tab). C3 uses a
**dedicated bounded pool** (`TCDN_AI_PULL_PARK_POOL_SIZE`, default **40**) and a
per-instance parked cap (`TCDN_AI_PULL_MAX_PARKED_PER_INSTANCE`, default 200)
that is lowered to the pool size, i.e. **40**. Above the cap, parking returns 503
**before** a connection is taken. The remaining ~10 connections are for the
shared client (tickets, nonces, rate limits); a live test holds all 40 park
slots and proves the shared client still answers.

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

## 7. Redundant execution and pull nodes

A sampled verification is an ordinary signed ticket for a **different operator**,
built by `_schedule_verification`. In gateway mode `_collect_verification`
fetches that assignment and `run_verification` dials the verification node's
`endpoint` through the same push transport. C3 adds a hard filter: the
verification placement sets `Requirements.verification=True`, and every pull
node is rejected with `pull_unverified` until C4 gives verification a pull path.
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

## 10. Open questions

- Does the pull channel carry verification jobs, or are pull nodes excluded
  from the sample? (Section 7.)
- One parked request per node or N? (Section 8.)
- Does the pull request need the worker-scoped API key as well as the signature?
  (Section 5.)
- Does a pull node's health include parked recency, and what is the exact rule
  when it is registered but not parked? C2 currently uses heartbeat age only.

