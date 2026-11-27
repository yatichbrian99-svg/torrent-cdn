# Worker networking: inbound today, outbound-connection mode not built

Status: **push is the only working mode.** C2 (this branch) added the plumbing
that a pull mode needs — a signed `transport` field, scheduler filters and
server-derived health — but **no pull endpoint exists**, no request is parked,
and a node registered as `pull` is never selected. Checklist row 3.4 stays
`P2, MISSING`; staging works around it with a reachable worker.

## 1. What happens today

Every job travels over a connection the **coordinator** opens:

1. The worker registers (`POST /api/ai/v1/nodes/register`) with an `endpoint`
   field — the HTTPS URL it serves. The body is a self-signed envelope
   (Ed25519 over `tcdn-ai/node-register/v1`) **and** the request needs an API
   key with the `worker` scope. `transport` defaults to `push`; `pull` is
   accepted and stored but not usable yet.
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

## 3. What C2 added, and what it does not do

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

No parked-request registry exists, so `parked` is always false and pull nodes
are unselectable in production. A push node's score, winner and counts are
pinned unchanged in `tests/test_ai_components.py`. The admin route
`GET /api/ai/v1/admin/workers` reports registered/healthy counts per transport;
the public `/api/ai/v1/status` payload deliberately keeps its old keys.

**Never implemented, despite the earlier draft of this file:** the pull
endpoints below, a Redis `ai:pull:{node}` key, a `placed → dispatched` status
transition, a 60 s upload deadline, and any relay.

## 4. Proposed design: a pull channel plus a frame upload (design only)

The worker inverts the direction. It parks a request on the coordinator; the
coordinator answers that request with a job when it has one for that node.
The two endpoints below **do not exist** — this is the C3 shape, not a contract:

```
worker                                   coordinator
  |  POST /api/ai/v1/nodes/{id}/jobs/pull   (signed, wait <= 25 s)   [NOT BUILT]
  |--------------------------------------->|  parks an asyncio waiter keyed by node id
  |                                        |  ... placement picks this node ...
  |<---------------------------------------|  200 {job_id, ticket, sealed_envelope} | 204
  |  POST /api/ai/v1/nodes/{id}/jobs/{job}/frames  (streamed body)  [NOT BUILT]
  |--------------------------------------->|  frames ARE the existing worker stream
  |  POST /api/ai/v1/jobs/{job}/receipt     |  (unchanged; this is what bills)
  |--------------------------------------->|
```

Long-poll, not WebSocket: a plain HTTPS POST survives every proxy in the path
(Render, Cloudflare), 25 s is under their idle timeouts, and backpressure is
one parked request per node. The frame upload's request body is the same
encrypted frame stream the push transport reads from a response body, so the
crypto, receipt and verification code do not change.

The coordinator is a **single Render instance today** (`render.yaml`: one
`type: web` service, `plan: free`, no `numInstances`). A process-local waiter
dict would therefore work for C3, but it would break the moment a second
replica exists, so the design should rendezvous through Redis from the start:
a short stream/list keyed by node with a TTL and MAXLEN for the sealed job, and
a per-job stream for the worker's frames. The full design (keys, caps, wake-up,
cleanup, two-replica tests) is in the Phase C addendum on this branch; it is
not implemented.

Privacy invariant for any rendezvous: only ciphertext sealed to the node's
session key may be persisted or cached; plaintext must never touch Redis or
Postgres, and no cache may be keyed by prompt text.

## 5. Authentication on the proposed pull path

The existing routes authenticate two different ways: registration needs a
worker-scoped API key **and** a signature; heartbeat and receipt need only the
signature, because they act on a node that already registered. A pull request
is closer to heartbeat (it acts as an existing node), so the design proposes
the heartbeat rule: a signed envelope over the node identity key, no new
secret. That choice needs an approval before C3; the older draft's claim that
"no API key is required beyond the existing worker-scoped key" was ambiguous
and is not a specification.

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

For the proposed pull mode, the same rules apply with two changes that must be
designed and tested in C3: the claim itself sets `dispatched_at` (a job handed
to a parked worker has left the coordinator), and a worker that parks but never
uploads is expired by the same sweep. A shorter per-job upload deadline is a
proposal, not current behaviour.

## 7. Redundant execution and pull nodes

A sampled verification is an ordinary signed ticket for a **different operator**,
built by `_schedule_verification`. In gateway mode `_collect_verification`
fetches that assignment and `run_verification` dials the verification node's
`endpoint` through the same push transport. There is no pull path for it. If
pull nodes are ever selected for customer work, verification must gain the same
parked/upload path or pull nodes must be excluded from the verification sample
— silently sampling them would make the second run fail every time.

## 8. `max_worker_concurrency`

This is a coordinator setting (`default 4`), used to turn a heartbeat's
`queue_depth` into `load = queue_depth / max_worker_concurrency`. The worker
does **not** advertise a concurrency value on the wire, so there is nothing for
a pull node to "lower". A pull design that allows N parked requests per node
needs a new field or a fixed protocol constant; until then one parked request
per node is the only shape the code can express.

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

