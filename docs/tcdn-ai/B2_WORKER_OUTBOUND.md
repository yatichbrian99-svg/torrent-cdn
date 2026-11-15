# B2 — Worker outbound-connection mode (pull): design note

Design note. **No code in this document's PR.** It builds directly on
`docs/tcdn-ai/WORKER_NETWORKING.md` (169 lines, written earlier), which already
specifies a long-poll pull channel. This note does not restate that document: it
decides the questions that document left open, states every place I would deviate
from it and why, and — the reason it is a separate PR — records what the
implementation actually has to touch. Read §4 before §1 if you only read one.

## 1. The problem, in one paragraph

Today the coordinator dials the worker: `http_worker_transport` in
`ai/gateway.py` POSTs the sealed envelope to `{endpoint}/v1/jobs` and reads the
reply. That requires an inbound-reachable HTTPS endpoint per worker — a tunnel, a
port forward, or a public host — which is the single biggest onboarding obstacle
for a volunteer GPU. `register_node` accepts an `endpoint`, and
`WORKER_NETWORKING.md` §2 already records the failure mode: a worker that is up
but unreachable is *healthy* by heartbeat and *selected* by placement, so the
gateway waits on a dial that never connects.

## 2. Protocol choice: long-poll, not WebSocket

| | Long-poll (chosen) | WebSocket |
|---|---|---|
| Through Cloudflare/Render proxies | plain HTTPS, no upgrade quirks | upgrade can be stripped or buffered by the proxy tier; the failure is intermittent and environment-specific |
| Auth | the same signed envelope on every request | auth on the upgrade handshake, then a stateful socket the rest of the codebase has no model for |
| Reconnect | implicit — every request is a fresh connection | explicit reconnect/backoff/liveness protocol to build |
| Framing | a job is one JSON body | needs a frame protocol on top, plus backpressure the HTTP path gets from the response body |
| Server cost | one blocked Redis read per parked worker | one held socket per worker, plus a pub/sub fan-out |

WebSocket wins on latency and on carrying frames inline; long-poll wins on
"works through the proxy we already have", which is the whole point of outbound
mode. Frames still upload over HTTP POSTs, so bandwidth is identical.
**Revisit threshold, stated so the decision is falsifiable:** if p50
dispatch→first-frame exceeds 1 s under load, or more than 5 % of parks time out at
25 s, the long-poll is the bottleneck and a socket is worth the reconnect work.

## 3. What rides over the channel (nothing new is invented)

- **The job is still the sealed envelope.** `Gateway.open` builds it exactly as it
  does today (`node.session_public_key` sealing, `decode_frames` on the way back);
  the pull response body *is* the envelope that `http_worker_transport` would
  have POSTed. E2E encryption is untouched because the payload never changes
  shape, only the direction it travels.
- **Frames** upload as `POST /api/ai/v1/nodes/{node_id}/jobs/{job_id}/frames`,
  the same request body the push path's response stream carries.
- **The ticket is still verified by the coordinator, in the same place.**
  `TicketService.verify` + the replay claim happen before the envelope is ever
  queued, so a pull worker cannot see a job whose ticket failed — the replay
  cache (B1) remains the single delivery gate.
- **Receipts are unchanged**: the worker signs the same receipt, the gateway's own
  token count still outranks it, billing split and `record_node_billing` are
  untouched.

## 4. Deviations from `WORKER_NETWORKING.md`, and why

Each row is a real decision, not a polish note. The document is not wrong; it
was written before B1 fixed the key namespace and before anyone asked what
happens on two instances.

| # | `WORKER_NETWORKING.md` says | This note does | Why |
|---|---|---|---|
| 1 | keys `ai:pull:{node_id}`, `ai:pull-jobs:{node_id}` | `tcdn-ai:pull-live:{node_id}`, `tcdn-ai:pull-jobs:{node_id}` | Every other key is `tcdn-ai:…`; B1 D2 renames the one straggler, so a `SCAN tcdn-ai:*` audit must be complete. Introducing a third prefix now would recreate the drift B1 removes. |
| 2 | registration declares `transport: "push" \| "pull"` (§4.1 step 2, §4.3) | the registration field is an **advisory request**; eligibility comes from a **live park**, i.e. `tcdn-ai:pull-live:{node_id}` with a 30 s TTL | A declared field is a claim. A key that is refreshed by an actual parked request is a fact, and it expires on its own — so a worker whose tunnel-less connection died becomes ineligible within 30 s instead of being "healthy but unreachable", which is the §2 bug this mode exists to fix. Same principle as the project rule that no client-supplied field decides identity or behaviour. |
| 3 | "parks an asyncio waiter keyed by node id" plus a Redis visibility key, so cross-instance coordination is "visible" (§4.1) | the park **is** a Redis blocking read: `BRPOP tcdn-ai:pull-jobs:{node_id}` with a 25 s timeout, so a job pushed by *any* instance wakes the park held by *any* instance | An in-process waiter plus a visibility key cannot deliver across instances: instance B sees that A has a waiter, and still cannot hand A a job. Making the queue the park removes the whole class. `BRPOP` is cancellation-safe under `redis.asyncio`. |
| 4 | no Redis ⇒ in-process park only | **pull mode is refused when no Redis client exists** (registration rejected with a clear error) | Two instances with an in-process park silently deliver nothing; one instance without Redis works but can never be scaled. Failing at registration is honest, and the flag-off deployment is unaffected. |
| 5 | job dispatched, no upload within 60 s ⇒ "expired via the existing stale-job sweep" (§4.2) | a dedicated `dispatched_at` age check (60 s) releases the hold and fails the job as `worker_timeout`; `JOB_TTL_SECONDS` (900 s) stays for customer-side slowness | The existing sweep is 15 minutes. A hold stuck for 15 minutes is 15 minutes of the customer's credits reserved for nothing. Two different clocks for two different failure modes. |
| 6 | open question: concurrency > 1 needs N parks or a worker-side queue; "lower the advertised concurrency" | one park = one in-flight job, and the **server enforces** it: placement clamps a pull node to 1 concurrent job instead of trusting the advertised number | An advertised number the server does not enforce is load-shedding waiting to happen. Worker-side queues add a scheduler inside the worker with no way to observe it. |
| 7 | frames upload implied to share the connection | the worker uses **two connections**: one parked long-poll, one for uploads. `httpx` multiplexes only with `http2=True`, which needs the `h2` package | Adding `h2` means touching `requirements.lock`, which is exactly PR #73's file — a dependency change that buys nothing at "tens of workers, TCP connection limits in the thousands". Revisit if worker count approaches the connection cap. |
| 8 | (silent on pull-request replay) | the pull request carries `node_id`, `sent_at` and a signature under a distinct domain `tcdn-ai/pull/v1`, rejected outside ±60 s — the heartbeat's rule | A signed request that is valid forever is a credential. The distinct domain stops a heartbeat signature from being replayed as a pull (and vice versa). |
| 9 | "`Gateway.open` does not dial; it writes the envelope to `ai:pull-jobs:{node_id}`" | same, plus **`LPUSH` + a depth cap of 1 per node** — a second job for the same node is a placement bug, and it is refused with `ConflictError` rather than queued | One job per park is the invariant #6 enforces; the queue is the place it would silently break. |

## 5. What placement and dispatch change (and what does not)

- `ai/models.py`: `NodeRegistrationPayload.transport` (default `push`),
  `WorkerCandidate.transport`, `NodeRecord.transport`.
- `ai/scheduler.py`: `select_worker`'s signature is unchanged; `_reject_reason`
  gains `transport_mismatch` and `not_parked`. Both are rejections with a reason
  string, so the console's "why was nothing placed" answer stays specific.
- `ai/service.py`: the park registry (`BRPOP` wrapper), `pull_live` presence
  bookkeeping, `dispatch` branching on the candidate's transport, the 60 s
  `worker_timeout` check in the existing sweep loop.
- `ai/gateway.py`: `WorkerTransport` stays the seam — a second implementation
  (`park_worker_transport`) is selected per job instead of a rewrite. `open`'s
  error taxonomy gains `worker_timeout` next to `worker_unreachable`.
- `ai/routes.py`: `POST /nodes/{node_id}/jobs/pull`,
  `POST /nodes/{node_id}/jobs/{job_id}/frames`, both under the existing
  authenticate + body-size middleware, both with a negative authz test (a signed
  request for another node's id; an unsigned request; a stale `sent_at`; a frame
  upload for a job this node does not hold).
- `scripts/ai_worker.py`: `--transport pull` loop — park, execute, upload frames,
  re-park with 0–250 ms jitter after a 204, backoff 1→30 s on errors, heartbeat
  unaffected and still running on its own supervisor.
- **Unchanged:** ticket verification and replay claim, envelope sealing, receipt
  signing, token accounting, billing split, retention rules, the push transport
  for every existing node, registration's identity/key flow.

## 6. Files this touches, and the overlap

| File | Change | Also touched by |
|---|---|---|
| `backend/app/ai/models.py` | `transport` on registration/candidate/record | — |
| `backend/app/ai/scheduler.py` | two rejection reasons | — |
| `backend/app/ai/service.py` | park registry, dispatch branch, `worker_timeout` | **#71** (same file), **B1** |
| `backend/app/ai/gateway.py` | second `WorkerTransport` implementation | — |
| `backend/app/ai/routes.py` | pull + frames endpoints | **B1** |
| `backend/app/ai/store.py` | `transport` column/field; memory + Postgres impls | **#71** (same file) |
| `backend/app/ai/config.py` | park timeout, live TTL, timeout seconds | — |
| `backend/scripts/ai_worker.py` | pull loop | **B3** (heartbeat fields) |
| `docs/tcdn-ai/WORKER_NETWORKING.md` | mark the deviations as decided | — |
| `backend/tests/test_ai_pull.py` (new), `test_ai_scheduler*`, `test_ai_service*` | new/updated | **#71** touches `tests/` |
| `frontend/app/…/worker-node-card` (console shows transport) | optional; only if the console has a transport row to add | — |

Deliberately **not** touched: `requirements*.lock` (deviation #7), the Docker
image, workflows. A dependency-free PR keeps this off #73's file list.

## 7. Open questions for you

1. **Keep the registration `transport` field at all?** I would keep it as a hint
   and never as the source of truth (deviation #2). The alternative is dropping
   it from the payload entirely and making pull purely emergent, which is
   stricter but means a worker cannot say what it intends to do.
2. **One job per pull node, enforced** (deviation #6)? It costs throughput per
   worker and buys an inspectable invariant. A volunteer with a big GPU might
   reasonably want 2.
3. **The 25 s park vs the proxy's idle timeout.** Vercel/Render edge timeouts are
   not visible in this repo; 25 s is chosen to stay under the common 30 s and is
   a constant, so staging measures it once and the number is set there. If you
   already know the edge timeout, say it and I will set the constant from it.
4. **Does the frames upload need its own ticket?** Today the push reply carries
   the frames for that request; under pull, `job_id` + a node-signed body is the
   only binding. I would add the job's `jti` to the signature (deviation #8's
   domain widened to cover the upload) rather than mint a new credential.

## 8. Not verifiable from the repo

- Vercel and Render edge idle timeouts, and whether Render's managed Redis allows
  blocking commands (`BRPOP`) for the 25 s the design needs. Both are
  infrastructure properties, measurable only on staging.
- Whether volunteers' networks survive a 25 s idle TCP connection (NAT rebinding
  is the usual killer). Mitigation is the reconnect-on-204 jitter already
  specified; the rate is unknown until there are real workers.
