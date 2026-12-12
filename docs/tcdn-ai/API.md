# TCDN-AI API (v1)

Native base path: `/api/ai/v1`. A second, OpenAI-compatible surface lives at the
application root (`/v1/...`) for gateway mode — see below. All timestamps are UTC
epoch seconds. All money is integer micro-credits (1 credit = 1,000,000 micro;
100 credits = US$1).
The generated OpenAPI document is served by the backend at `/openapi.json`
(disabled in production builds as with the rest of the API).

## Authentication

| Surface | Credential |
|---|---|
| Developer endpoints | `Authorization: Bearer tcdn_ai_…` (or `X-API-Key`) |
| Worker receipt/heartbeat | Request body signed with the node's Ed25519 identity key |
| Worker register/attestation | API key with the `worker` scope **and** a signed body |
| Admin | Existing admin JWT (`users.is_admin`); AI API keys are rejected |
| Payment webhook | Provider HMAC signature over the raw body |

API keys are shown once. Only `HMAC-SHA-256(pepper, key)` is stored.

## Endpoints

### Catalogue

`GET /models` — allowlisted models with launch prices.

```json
[{
  "model_id": "llama-3.1-8b-instruct",
  "format": "safetensors",
  "manifest_hash": "…64 hex…",
  "input_micro_per_mtok": 3000000,
  "output_micro_per_mtok": 6000000,
  "confidential_input_micro_per_mtok": 3750000,
  "confidential_output_micro_per_mtok": 7500000,
  "launch_pricing_until": "2027-04-01"
}]
```

### Placement

`POST /placements`

```json
{"model": "llama-3.1-8b-instruct", "max_tokens": 512,
 "prompt_tokens_estimate": 40, "confidential": false,
 "max_price_micro": 100000, "region": "eu-west", "latency_target_ms": 300}
```

**No messages field exists.** Prompt content never reaches the coordinator.

Response:

```json
{
  "job_id": "8f…",
  "model": "llama-3.1-8b-instruct",
  "confidentiality": "none",
  "confidentiality_notice": "Standard tier (confidentiality: none). …",
  "worker_endpoint": "https://worker.example",
  "worker_public_key": "<X25519 base64url>",
  "key_attestation_ref": null,
  "expires_at": 1760000120,
  "tier": "standard",
  "ticket": {"key_id": "…", "alg": "Ed25519", "domain": "tcdn-ai/ticket/v1",
             "payload": {"job_id": "…", "worker_public_key": "…", "max_tokens": 512, …},
             "sig": "…"},
  "coordinator_key_id": "…"
}
```

Credit behaviour: a hold for the worst-case cost (`prompt estimate + max_tokens`)
is placed atomically. Insufficient balance → `402 insufficient_credits`.

### Receipt and acknowledgement

`POST /jobs/{job_id}/receipt` (worker; body signed, no API key)

```json
{"payload": {"job_id": "…", "node_id": "node_…", "account_id": "…",
             "model": "…", "manifest_hash": "…", "input_tokens": 40,
             "output_tokens": 120, "output_sha256": "…",
             "started_at": 1760000000, "finished_at": 1760000002},
 "key_id": "…", "alg": "Ed25519", "sig": "…"}
```

`POST /jobs/{job_id}/ack` (developer)

```json
{"job_id": "…", "tokens_received": 120, "output_sha256": "…", "acked_at": 1760000003}
```

In gateway mode the `usage` in every response is the **gateway's own measurement**
of the prompt it encrypted and the tokens it delivered, not the worker's claim.
That measurement is the authority for output: billable output is
`min(receipt_output_tokens, gateway-measured delivered tokens)` — a token frame
the gateway never delivered is output it cannot bill, exactly rather than within
a tolerance band. Where the two disagree the lower count is billed and the node
is flagged. A pull job that streamed zero frames therefore bills **zero output**
(the input hold is released by the same settlement). A gateway-mode receipt
that arrives before the measurement is **recorded and deferred**: the response
is a 200 with `status: running` and a reason naming the measurement, because a
pull worker posts its receipt inside the frame upload that the gateway still has
to consume. The measurement settles the job when it lands; if none arrives
within `TCDN_AI_GATEWAY_MEASUREMENT_WAIT_SECONDS` (default 5 s), a background
task closes the job at zero output and flags `gateway_output_unmeasured`. A
measurement that lands after settlement flags
`gateway_measured_after_settlement` instead of rewriting the charge. In SDK mode
the receipt is the only count there is and none of this applies.

The receipt settles the job by itself: it is the worker's signed claim, and it is
billed on its own token counts (capped at the placed hold) **whether or not the
client ever acks** — a client that never acks, or acks a different hash, cannot
make the completion free. The ack is evidence, not a payment trigger: a hash or
count mismatch records a review flag on the job while the charge stands.

Settlement (both endpoints return the same shape):

```json
{"job_id": "…", "status": "settled",
 "billable_input_tokens": 40, "billable_output_tokens": 120,
 "total_micro": 840, "compute_micro": 588, "seeder_micro": 84,
 "platform_micro": 168, "reason": null}
```

`status` is `running` only while no receipt exists (nothing is billed yet),
then `settled` — including when the client's ack disagrees, in which case
`reason` says so (`billed from the worker receipt; flagged for review:
output_hash_mismatch`). `reason` also reports `already settled` for a retried
receipt or a late ack, and `settled with no billable tokens` for a receipt that
reports zero tokens.

### Node registry

`POST /nodes/register` — API key (`worker` scope) + `SignedEnvelope` whose payload
is a `WorkerRegistrationPayload`; signature domain `tcdn-ai/node-register/v1`.
The server derives `node_id` from the identity key; a client cannot choose it.
The signed payload may carry `transport` (`push` default, or `pull`); a change
on re-registration is audited as `node.transport_changed`. Pull nodes are
selected only through the park endpoint below, are gateway-only, and are
excluded from verification until C4 (see `WORKER_NETWORKING.md`).

`POST /nodes/heartbeat` — signed `HeartbeatPayload`, domain `tcdn-ai/heartbeat/v1`.
No API key: the signature against the registered node key is the
authentication. `relay_reachable` is accepted and ignored for placement; health
is heartbeat age measured by the coordinator.

`POST /nodes/{node_id}/pull` — **only mounted when
`TCDN_AI_PULL_TRANSPORT=true`.** Requires a `worker`-scoped API key **and** a
`SignedEnvelope` over `{node_id, park_nonce, wait_seconds, sent_at}` in domain
`tcdn-ai/pull/v1`, verified against the node's identity key; `wait_seconds` is
capped at 25 and `sent_at` must be fresh (30 s). Long-polls for a job: **200**
`{job_id, sealed}` when one is claimed for this park, **204** on timeout, **503
`pull_capacity`** with `Retry-After` when the instance has no free park slot,
**503 `pull_store_unavailable`** with `Retry-After` when Redis cannot be
reached. Parking holds no database connection. A nonce is single-use; replay is
`409 pull_nonce_replayed`. The response gained `claim_id` in C4: it is the
handoff proof every later pull call must carry.

`POST /jobs/{job_id}/pull-start` — worker-scope API key + `SignedEnvelope` over
`{node_id, job_id, claim_id, sent_at}` in domain `tcdn-ai/pull-start/v1`, signed
by the node identity key. Acknowledges start before execution; idempotent on
replay of the same proof, and refused `job_failed` once the job is terminal.
The job must then be started within `TCDN_AI_PULL_START_TIMEOUT_SECONDS` (30 s)
or it fails early and the hold is released.

`POST /jobs/{job_id}/pull-fail` — the same signed claim proof, for a worker that
started but cannot run the job. Fails the job once and releases the hold.

`POST /jobs/{job_id}/pull-frames` — the streaming frame upload. The signed claim
proof travels in headers (`X-TCDN-Node-Id`, `X-TCDN-Claim-Id`, `X-TCDN-Sent-At`,
`X-TCDN-Signature`); the body is the same encoded frame sequence the push
response carries (sealed token frames, then the signed final receipt). Frames
are appended to a Redis stream as they arrive, so the gateway can start before
the upload ends. Caps: `MAX_FRAME_BYTES` (8 MiB) per frame and
`TCDN_AI_PULL_UPLOAD_MAX_BYTES` (4 MiB) over the whole decoded body; a stream
nobody reads within `TCDN_AI_PULL_FRAME_BACKPRESSURE_SECONDS` (5 s), a stalled
consumer, or a full stream is `503 pull_backpressure` with `Retry-After: 2`.
A missing start ack is `409 pull_not_started`, a second upload
`409 pull_upload_replayed`, and a malformed/missing final frame `422 bad_frame`
with no stream left behind. This route is absent unless the transport is on.

`POST /nodes/{node_id}/attestation-nonce` — API key; returns a single-use nonce.

`POST /attestations` — API key + signed evidence (`AttestationEvidencePayload`).
The `session_key_sha256` must equal `SHA-256(raw session X25519 public key)`.

`GET /keys/coordinator` — signed public key bundle and revocation list. Public;
SDKs pin these keys out of band for confidential workloads.

### Account

`GET /balance` → `{account_id, credits, micro_credits, held_micro, available_micro}`.

`GET /usage?limit=100` → jobs owned by the authenticated key, with token counts,
status and cost. Another account's jobs are never visible (404 on direct access).

### Billing

`POST /billing/webhook` — raw provider event with `X-Paystack-Signature`
(HMAC-SHA-512 over the raw body) or `X-TCDN-Signature` for the dev provider.
Credits are idempotent per provider reference.

### Admin

All require the existing admin JWT.

- `POST /admin/api-keys?account_id=<uuid>&scopes=inference,worker` — returns the
  raw key once.
- `GET /admin/workers` — `{"transports": {"push": {"registered", "healthy"},
  "pull": {…}, "unknown": {…}}, "health_source": "heartbeat_age",
  "heartbeat_timeout_seconds": 120, "pull_unverified": <registered pull>,
  "pull_runtime": {"parked", "active_parks", "capacity", "pool_size",
  "frames_in_flight", "strikes", "backoff_seconds",
  "dispatch": {"p50_ms", "p95_ms", "samples", "default_in_use",
  "skipped_parks", "early_failed_handoffs", "backpressure_aborts",
  "idle_timeouts", "strikes_recorded", …}}}`. Counts only; the public status
  payload keeps its existing keys. `frames_in_flight` is a live count of frame
  streams in Redis; `backpressure_aborts` and `idle_timeouts` are the F8
  counters. `dispatch` uses the server-measured enqueue→pop latency and the
  flagged 250 ms default until 20 samples.
- `GET /admin/kill-switch` — `{"paused": bool, "state": {…}}`, the money-out
  switch every coordinator instance honours.
- `POST /admin/kill-switch` with body `{"paused": true|false, "reason": "…"}` —
  stops or resumes **refunds and payouts** immediately, persisted in `ai_controls`
  (so a redeploy cannot clear it) and audited as `admin.payout_kill_switch` with
  the operator and the reason. A paused switch makes `POST /admin/refunds` and
  payout recording fail with `409 payouts_paused`; job settlement and existing
  credits are unaffected.
- `POST /admin/verification?job_id=…` with body `{"node_a": "<hash>", "node_b": "<hash>"}`
  — records sampled execution hashes, resolves majority and penalises/suspends the
  faulty worker. This is the manual path; a sampled **gateway** request is
  re-executed on a different operator automatically and reconciled when both
  receipts arrive, without an operator action. A sampled **SDK** request cannot
  be — the coordinator never holds its plaintext — and is recorded as
  `not_dispatched_sdk_mode`. Neither the re-execution nor an admin settlement of
  one is billed to the customer.
- `POST /admin/canaries/load` — loads the private canary bank from the
  server-configured path (`TCDN_AI_CANARY_BANK_FILE`, default
  `<repo-parent>/.tcdn-canary/canary_bank.json`), retiring probes the file no
  longer contains. The request body cannot name a path. Returns counts only:
  `{"model_id", "loaded", "confirmed", "retired", "total_registered",
  "source": "private_file"}` — never a prompt or an accepted output hash.
  A path inside the repository is refused (`422 canary_bank_inside_repo`); a
  missing file is `422 canary_bank_missing`.
- `GET /admin/canaries?model_id=…` — `{"model_id", "probes", "live",
  "confirmed", "retired", "uses"}`. Counts only. The bank itself is never
  returned by any route; the registry is populated from the private file.

The canary bank is not in the repository. `app/ai/canaries.py` ships the
mechanism plus synthetic test fixtures; production probes are generated from a
secret seed (`scripts/canary_register.py --generate`) or written by an
operator, then loaded as above. Rotation is a registry operation: absent probes
are retired, and `canary_probe_cooldown_seconds` (default 86 400) keeps one
node from being asked the same probe twice in a row (relaxed, and audited as
`canary.cooldown_relaxed`, if the bank is too small).

## OpenAI-compatible surface (`gateway mode`)

Mounted at the application root only when `ENABLE_TCDN_AI=true`, so an
unmodified OpenAI client works unchanged:

```python
from openai import OpenAI
client = OpenAI(api_key="tcdn_ai_…", base_url="https://api.torrentcdn.store/v1")
client.models.list()
client.chat.completions.create(model="llama-3.1-8b-instruct",
                               messages=[{"role": "user", "content": "hi"}])
```

| Method | Path | Notes |
|---|---|---|
| `GET` | `/v1/models` | OpenAI list shape; each entry also carries prices/licence under `tcdn` |
| `POST` | `/v1/chat/completions` | JSON or SSE (`stream: true`), same API key auth and rate limits |

**This is not the end-to-end-encrypted path, and it is labelled as such.** In
gateway mode the coordinator relays the request to the worker, so **the platform
gateway sees the prompt and the completion in transit**. It never logs, stores,
or persists them (canary tests in `tests/test_ai_openai_compat.py`), and the
tier is always **standard** (`confidentiality: "none"`). Responses carry
`tcdn.mode = "gateway"` and `tcdn.prompt_visibility = "gateway"`.

Use the TCDN-AI SDK (`chat.completions.create(..., confidential=True)`) for
end-to-end encryption and the confidential tier; gateway mode rejects a
`confidential` parameter instead of silently downgrading.

Supported request parameters: `model`, `messages` (string content, roles
`system`/`user`/`assistant`), `temperature`, `top_p`, `max_tokens` /
`max_completion_tokens`, `stop` (≤4), `stream`, `stream_options.include_usage`,
`n` (must be 1), `user` (accepted and discarded — never stored).

Everything else is rejected with `400 unsupported_parameter` and the offending
`param`, never ignored: `tools`, `tool_choice`, `response_format`, `logprobs`,
`top_logprobs`, `presence_penalty`, `frequency_penalty`, `logit_bias`, `seed`,
`modalities`, `audio`, `parallel_tool_calls`, `service_tier`, `metadata`,
`store`, `confidential`.

Errors on this surface use OpenAI's shape:

```json
{"error": {"message": "tools is not supported: tool calling is not enabled on this deployment",
           "type": "invalid_request_error", "param": "tools",
           "code": "unsupported_parameter"}}
```

Status mapping: validation 400, auth 401, insufficient credits 402, forbidden
403, unknown model 404, body over `TCDN_AI_MAX_BODY_BYTES` 413 (413, not 429: a
retried identically-oversized body cannot succeed), rate limit 429 (with
`Retry-After`), no worker 503.

Tiers and visibility are disclosed in `LIMITATIONS.md` §"Tier and visibility
disclosure": every `/v1` response is standard tier, and `tcdn.prompt_visibility
= "gateway"` says the platform relays the prompt.

## Error format

```json
{"error": {"code": "insufficient_credits",
           "message": "insufficient credit balance for this job",
           "details": {"available_micro": 0, "required_micro": 630}}}
```

Stable codes: `unauthenticated`, `forbidden`, `not_found`, `invalid_request`,
`conflict`, `insufficient_credits`, `limit_exceeded`, `rate_limited`,
`body_too_large`, `no_eligible_worker`, `no_attested_worker`, `invalid_ticket`,
`replayed_ticket`, `expired_ticket`, `crypto_failure`, `aead_auth_failed`,
`bad_signature`, `invalid_receipt`, `attestation_failed`,
`attestation_verifier_unavailable`, `simulated_verdict_rejected`,
`worker_not_attested`, `unsupported_currency`, `burn_disabled`, `pull_capacity`,
`pull_store_unavailable`, `pull_handoff_failed`, `pull_start_timeout`,
`pull_nonce_replayed`, `stale_pull_request`, `pull_unverified`,
`job_failed`, `db_pool_exhausted`.

Canonical token counting (Phase B2) adds these. They describe counting, not
billing: a counting failure is recorded and the request proceeds. In shadow
mode the same is true of `tokenizer_busy` and `tokenizer_timeout` (K3b): the
count is skipped, `tokenizer.shadow_skipped` is recorded, and the completion
proceeds. `prompt_too_long` is the one counting refusal that still reaches the
caller, and only when a count proves it (see `LIMITATIONS.md` §"Canonical token
counting is shadow-only"). The two capacity codes remain counter-level 503s for
callers that require a canonical count.

| code | status | meaning |
|---|---|---|
| `tokenizer_profile_mismatch` | 422 | the tokenizer artifact or profile document does not match the model's signed manifest |
| `unknown_tokenizer_profile` | 422 | no verified profile for this model, under `TCDN_AI_GATEWAY_UNKNOWN_TOKENIZER=refuse` |
| `tokenizer_unavailable` | 503 | the pinned tokenizer cannot be imported, or its artifact is missing |
| `tokenizer_timeout` | 503 | counter-level: the count exceeded `TCDN_AI_TOKENIZER_DEADLINE_SECONDS`; in shadow mode this is a recorded skip, not a response |
| `tokenizer_busy` | 503 | counter-level: all `TCDN_AI_TOKENIZER_CONCURRENCY` counting slots are held (never queued), `Retry-After: 1`; in shadow mode this is a recorded skip, not a response |
| `prompt_too_long` | 422 | the rendered prompt exceeds the profile's `max_context`; refused before any hold |
| `job_already_dispatched` | 409 | the gateway tried to dispatch a job whose `dispatched_at` was already set |
| `pull_capacity` | 503 | this instance has no free park slot; `Retry-After: 1`, refused before parking |
| `pull_store_unavailable` | 503 | the pull Redis is unreachable; `Retry-After: 2`, no hold is taken |
| `pull_handoff_failed` | 503 | the DB claim succeeded but the queue push failed; the job failed early and the hold was released |
| `pull_start_timeout` | 409 | no start acknowledgement within `TCDN_AI_PULL_START_TIMEOUT_SECONDS`; the job is terminal and a late receipt is refused |
| `pull_nonce_replayed` | 409 | the park nonce was already spent |
| `stale_pull_request` | 400 | park `sent_at` is outside the 30 s skew window |
| `pull_unverified` | — | scheduler rejection: pull nodes are excluded from verification |
| `pull_not_started` | 409 | frame upload before the start ack; no frame stream is created |
| `pull_upload_replayed` | 409 | a second upload for the same job |
| `pull_backpressure` | 503 | full stream, no consumer, or a stalled consumer; the upload is aborted |
| `pull_upload_too_large` | 413 | decoded upload over `TCDN_AI_PULL_UPLOAD_MAX_BYTES` |
| `bad_frame` | 413/422 | a frame over 8 MiB, or a malformed/missing final receipt |
| `pull_claim_expired` | 409 | the handoff claim outlived `TCDN_AI_PULL_CLAIM_TTL_SECONDS` |
| `bad_claim_proof` | 403 | the proof does not match this node's handoff `claim_id` |
| `job_failed` | 409 | a receipt arrived for a job that already failed or expired |
| `invalid_text_encoding` | 400 | the text contains an unpaired surrogate |
| `unsupported_message_part` | 400 | tools, tool roles, named messages or non-text content parts |
| `invalid_role_order` | 400 | assistant first, system not first, empty conversation |
| `unknown_chat_template` | 400 | the profile names a renderer this build does not have |
| `worker_stream_incomplete` | 503 | the worker's completion never finished: the stream ended without its receipt, went idle, or a frame did not authenticate (`details.cause` names the crypto code) |
| `worker_stream_failed` | 500 | a non-`AIError` failure after the SSE headers were sent |

The admin-only `GET /api/ai/v1/admin/tokenizer-shadow` reports the aggregate
(counts, delta distribution, `shadow_error` and `shadow_skipped` codes by
reason) together with the go/no-go bar the decision will be made against.

**A worker's broken stream is retryable; the customer's request was fine.**
`503 worker_stream_incomplete` is returned when the upstream completion never
finished: the worker's stream ended without its final receipt, the frame stream
went idle, or a frame did not authenticate. A frame that does not authenticate
is indistinguishable to the gateway from a worker that died mid-frame, so it is
classified as the *worker's* failure and carried with
`details.cause = "aead_auth_failed"` (the crypto code is unchanged; it is still a
400 `aead_auth_failed` where the customer's own input is decoded, on the worker
and on the receipt/ticket paths). No hold is left behind and nothing is billed
for an unfinished stream, so retrying the same request — normally landing on a
different worker — is safe. The OpenAI-compatible surface reports it as a 503
`server_error` (or an SSE error event with the same code when headers were
already sent), which is retryable; the Python SDK maps it to
`StoreUnavailableError` and retries with backoff. `worker_stream_failed` (500)
is the same class for a non-`AIError` failure after headers.

**A saturated DB pool is a 503 with a code, never a hang.** One HTTP request
gets ONE bounded wait of `DB_POOL_ACQUIRE_TIMEOUT` (default 5 s) for a
database-pool connection, shared by every acquire it makes. When that budget is
spent the request is answered **`503 db_pool_exhausted`** with
`Retry-After: 5` instead of queueing again — before this, a route that acquires
twice (`/admin/health/status`) waited the full bound twice, which surfaced as a
20 s stall with no 5xx to classify. Retry after the header's delay: a request
refused this way created no hold, no job and no charge. The code applies to
every route, the AI surface included, and its response shape is
`{"code": "db_pool_exhausted", "detail": ...}`.

**Transient store outages are retryable.** `503 ticket_store_unavailable` (the
ticket replay store could not be reached, so single use cannot be proven) and
`503 rate_limit_unavailable` (the shared limiter could not be reached, so the
request was refused rather than run with an unbounded budget) both carry
`Retry-After` and were not judged on their merits. Retrying the same request is
safe — no hold is left behind and no job row survives a placement that failed
this way. `503 no_eligible_worker` is **not** retryable with the same meaning:
it is a routing answer, not an outage. The Python SDK maps the two outage codes
to `StoreUnavailableError` and retries them with backoff, honouring
`Retry-After` (capped at 30 s).

## SDK

```python
from tcdn_ai_sdk import Client

client = Client(api_key="tcdn_ai_…", base_url="https://api.torrentcdn.store")
completion = client.chat.completions.create(
    model="llama-3.1-8b-instruct",
    messages=[{"role": "user", "content": "Explain HKDF in one line."}],
)
print(completion.choices[0].message.content)
print(completion.tcdn["job_id"], completion.tcdn["confidentiality"])
```

Streaming:

```python
for chunk in client.chat.completions.create(..., stream=True):
    print(chunk.choices[0].delta.content or "", end="")
```

Confidential tier requires pinned coordinator keys:

```python
client = Client(..., coordinator_public_keys={"<key_id>": "<base64url>"})
client.chat.completions.create(..., confidential=True)
```

See `SDK.md` for full behaviour and `SDK-PORT-SPEC.md` for the wire protocol.
