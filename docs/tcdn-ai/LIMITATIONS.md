# TCDN-AI — limitations and simulated components

This file is the counterweight to the feature list. If something below is not in
your deployment, the corresponding guarantee does not exist.

## Simulated adapters (labelled, refused in production)

| Component | State | Why | What fails closed |
|---|---|---|---|
| Attestation (`SimulatedVerifier`) | **Simulated** | No confidential-computing hardware or vendor roots in this environment | Production config rejects simulated attestation; verdicts carry `status="simulated"` and are refused by `AttestationService.accept` in production |
| Attestation (`SevSnpVerifier`, `TdxVerifier`, `NvidiaGpuVerifier`) | **Fail closed** | Vendor report parsing/root chains are not shipped | Always raise `attestation_verifier_unavailable`; never return "verified" by default |
| Inference (`EchoBackend`) | **Dev stub** | No GPU/engine in CI | Refuses to construct when `TCDN_AI_ALLOW_DEV_STUB_BACKEND=false`; `/health` reports `dev-stub` |
| Payments (`FakePaymentProvider`) | **Dev only** | No live provider credentials here | Refuses construction in production; production uses Paystack |
| Burn module | **Dry run only** | Needs legal/tax review | Disabled by default; enabling in production requires explicit legal ack; no transaction code exists |

## Real gaps

1. **Direct-to-VRAM loading is not implemented.** `GpuDirectSink` raises
   `HardwareUnavailable` (no CUDA bindings/pinned-memory allocator in this repo).
   `DiskSink` writes verified shards to a directory; tmpfs is the closest
   available behaviour. The docs do **not** claim diskless loading.
2. **No Python WebRTC/WebTorrent transport.** The browser P2P layer cannot be
   reused from a Python worker. `ShardPeer` is the transport seam; the manifest,
   Merkle proof, integrity checks, peer banning and resume logic are implemented
   and tested with in-process peers. A production worker needs a transport adapter:
   the **HTTPS origin fallback is now shipped** (`HttpsOriginPeer`: https-only, an
   explicit host allowlist through `ssrf.py`, no cross-host redirects, and a
   response capped at the declared shard size — tested in
   `TestOriginFallback`), but a peer-to-peer transport (libtorrent or a JS
   sidecar) is still not shipped, so a real swarm is untested.
3. **Confidential tier is not usable with real hardware in this build.** The
   interfaces, policy enforcement and key binding exist and are tested; real
   verdict-producing verifiers do not.
4. **Redundant execution is automatic in gateway mode, impossible in SDK mode.**
   A sampled job gets a second signed ticket for a *different* operator at
   placement, and the gateway dispatches the same request to it in the
   background — the gateway holds the plaintext, so it is the only party that
   can. In SDK mode the coordinator never sees the prompt, so it cannot re-run
   the job: the sample is recorded as `not_dispatched_sdk_mode` and never
   compared. Three further limits are real: the sample is bucketed on the job id
   with a fixed salt, so a worker can predict which of its jobs will be sampled;
   the decision is taken at placement rather than after a commitment; and the
   comparison is exact-hash, so two honest but non-deterministic runs disagree
   and are recorded as `inconclusive` with no penalty instead of attributed.
5. **Coordination state is shared only when Redis is configured.** The
   Redis-backed nonce store, ticket replay cache and rate limiter ship
   (`app/ai/redis_cache.py`, `app/ai/ratelimit.py`), and since audit V-12 a
   production deployment refuses to boot without `REDIS_URL` unless
   `TCDN_AI_ALLOW_IN_PROCESS_STORES=true` is set explicitly. The residual risk is
   the opted-in case: with per-process state, limits multiply across coordinator
   instances and a ticket could be claimed on two of them. The opted-in posture is
   logged at ERROR and published on the admin posture route
   (`GET /api/ai/v1/admin/stores`), so it is visible rather than silent, but it is
   still unsafe for more than one instance.
   **A Redis outage after a successful boot fails closed on all three paths**
   (C3): a ticket whose replay claim cannot reach Redis is refused
   `503 ticket_store_unavailable`, a nonce that cannot be popped is refused
   `nonce_store_unavailable`, and a rate-limit check that cannot reach Redis is
   refused `503 rate_limit_unavailable` rather than allowing an unbounded
   budget. The absolute paths are unchanged. No path falls back to a per-process
   dictionary: `tests/test_ai_fail_closed.py` proves each refusal and that the
   same object accepts the operation once Redis answers again, i.e. recovery is
   automatic and does not require a restart. Note that the rate-limiter
   behaviour is a deliberate reversal of the earlier fail-open choice: with
   Redis configured, placement is already refused by the replay/nonce paths
   during an outage, so a distinct 503 is more honest than a silent burst.
   **Pull mode (C3) makes shared Redis mandatory.** A park is a Redis key plus a
   blocking pop, so `TCDN_AI_PULL_TRANSPORT=true` without `REDIS_URL` refuses to
   mount AI instead of pretending a per-process rendezvous would work. A pull job
   is **at-most-once**: once claimed it is never re-offered, and a worker that dies
   after popping cannot hand it back. It is **gateway-only** (an SDK/direct client
   dials the worker itself), **excluded from verification** (the scheduler rejects
   pull nodes and the admin report counts them as unverified), and the frame
   upload is bounded rather than lossless: 8 MiB per frame, 4 MiB per decoded
   upload, and a 5 s consumer-read deadline. A worker that stalls past those
   bounds is aborted `pull_backpressure`; Redis is the only frame store, so a
   Redis restart loses an in-flight completion (the job fails at the idle/start
   bound with no billing, and the worker re-parks). Nothing is re-offered.
   Redis connection budget: the free Render Key Value plan allows 50
   connections; parks use a dedicated pool of 20, and parking is refused above
   that cap before a connection is taken. **The budget is per process.** The
   Dockerfile starts `gunicorn --workers $WEB_CONCURRENCY`, and each worker builds
   its own pools on `TCDN_AI_REDIS_URL`, and both pools are the same size, so
   the fleet's usage is `2 * TCDN_AI_PULL_PARK_POOL_SIZE * WEB_CONCURRENCY +
   TCDN_AI_REDIS_RESERVED_SHARED` — **50** in production's shape
   (2 × 20 × 1 + 10). When that exceeds `TCDN_AI_REDIS_MAX_CONNECTIONS`
   (default **50**, the free plan's limit) the mount decision refuses the AI
   surface at boot with an ERROR naming the settings, rather than mounting a
   deployment whose pools would starve each other. The side pool is not smaller
   on purpose: with 40 parks and a 10-connection side pool only 36 of 40 parks
   reached the nonce stage inside the parks' own 10 s window, because every park
   also uses the side pool before and after its blocking pop. So the defaults fit
   the free plan exactly, and anything larger needs a matching limit: two
   workers need `TCDN_AI_REDIS_MAX_CONNECTIONS=90` (2 × 20 × 2 + 10), and a
   4-worker fleet needs 170. `render.yaml` pins `WEB_CONCURRENCY=1` and sets no
   pool size, so the shipped production shape is one instance at 50 connections.
   **Pull state is not in the CDN's Redis.** Parks, claims, queues, frame
   streams, strikes and pull nonces live on `TCDN_AI_REDIS_URL`, which must
   differ from `REDIS_URL` and must report `maxmemory-policy noeviction` at
   startup (`TCDN_AI_REDIS_NOEVICTION_ACK=true` is the documented operator
   assertion for a provider that forbids `CONFIG`). Both pools — parks and the
   non-blocking reserve — are built on that URL, so frame streams add no
   connections beyond the budget above.
6. **Admin surface shares the backend listener.** It is protected by the existing
   admin JWT and cannot be reached with an AI key, but the prompt asked for a
   separate listener or strong separation. Network-level separation is a follow-up.
7. **Alerting is absent.** Audit rows exist but no alert rules ship with this module.
   SBOM generation is handled at the repo level (`.github/workflows/dependency-audit.yml`
   emits CycloneDX for the shipped backend environment), not by AI code.
8. **No model serving engine is bundled.** `VLLMBackend`/`OllamaBackend` are HTTP
   clients to a loopback engine. They ARE now exercised against a real engine:
   locally and in the nightly/manual `tcdn-ai-engine.yml` job, with Ollama 0.33.2
   and `qwen2.5:0.5b` on CPU (`evidence/10-real-engine/`). vLLM itself is still
   unverified (it needs a GPU); its adapter is tested against Ollama's
   OpenAI-compatible `/v1` surface, the same wire protocol.
   **Ollama jobs are not covered by the Part 3 transcript protocol:** Ollama's
   logprobs carry `token`/`bytes` and no token id, and a verifier re-scores by
   vocabulary id, so the adapter discards them and the receipt carries no
   verification block. Fixing this needs a tokenizer-backed id mapping (or a
   pinned verifier) — it is not done, and the engine does not claim otherwise.
9. **SQL is now tested against real Postgres in CI.** `tests/test_ai_postgres.py`
   (holds, credits, idempotency, expiry) plus `tests/test_ai_migrations.py` and
   `tests/test_ai_schema_contract.py` run in the `ai-store` job against a real
   Postgres container, and the whole suite still uses `MemoryStore` everywhere
   else. What remains untested is **multi-instance** behaviour: the advisory
   locks protect concurrent writers, not a second coordinator process sharing
   in-memory rate limits and replay caches (gap 5).
10. **Only the Python SDK exists.** A TypeScript SDK is specified
    (`SDK-PORT-SPEC.md`) but not implemented, per the single-language rule.
11. **Worker heartbeat/rotation scheduling is not a daemon.** The launcher registers
    and serves; periodic heartbeats are trivial to add with a task, but a crashed
    heartbeat loop is not restarted by a supervisor in this build.
12. **Free-credit abuse controls: address verification yes, device signals no.**
    A grant now requires `users.verified` (the account system's email-verification
    flag, read through the store), one grant per account, a per-IP cap and a
    monthly platform budget. What is still missing is device fingerprinting and
    phone verification: a farm of distinct verified addresses on distinct IPs can
    still claim the credit until the monthly budget stops it.
13. **Seeder payouts stop short of issuance.** Co-signed transfer-receipt
    verification, the fraud controls (ticketed downloader, pair caps, duplicate and
    same-owner flags) and the exact largest-remainder distribution are implemented
    and tested, and the seeder share accrues to `pool:seeders` at settlement. There
    is no endpoint that ingests transfer receipts or exports a payout statement yet,
    so no seeder payout is paid out by this build. The `ai_transfer_receipts` /
    `ai_payouts` tables exist for that follow-up.

14. **Gateway mode (OpenAI-compatible `/v1`) exposes prompts to the coordinator in
    transit.** `POST /v1/chat/completions` exists so an unmodified official OpenAI
    client works, which means the coordinator relays plaintext prompts to the worker
    over the same encrypted session the SDK would open. Prompts and completions are
    never logged, stored, or persisted (canary-tested), and the tier is always
    standard (`confidentiality: "none"`), but the platform does see them on the
    way through. End-to-end encryption requires SDK mode. Gateway mode is not a
    substitute for the confidential tier and rejects a `confidential` parameter.
15. **Gateway mode implements chat completions only.** `tools` / `tool_choice`,
    `response_format` (JSON mode), `logprobs`, `seed`, sampling penalties,
    `n > 1` and embeddings return an explicit `400 unsupported_parameter`; they
    are not silently dropped. These are Section C item 11 work.
16. **Gateway streaming errors after the first token are in-band.** Headers are
    already sent when a worker dies mid-stream, so the failure is delivered as an
    SSE `error` event. Such a job never produces a (complete) receipt, so nothing
    is billed for it; it expires and the hold is released. A job that *did*
    produce a receipt is billed by that receipt regardless of what the client
    does next, including a truncated stream the client abandoned.

17. **A worker must be reachable from the coordinator; NAT/CGNAT workers cannot
    receive jobs.** The coordinator dials `POST {endpoint}/v1/jobs`, so a worker
    behind a home router registers, heartbeats and looks healthy, then fails
    every placement with `worker_unreachable`. Staging works around it with a
    public VM or a tunnel (`STAGING.md` §5); the outbound-connection mode that
    removes the requirement is design-only (`WORKER_NETWORKING.md`, checklist
    row **3.4**, P2).

18. **The gateway's token count is a count of frames plus a text estimate, not a
tokenizer.** No tokenizer ships with this build (row 2.8 is `MISSING`), so the
gateway measures the completion as the number of token frames the worker
streamed, floored by `len(text) // 4`. For a gateway-mode job that measurement is
the exact ceiling on billable output (C10/R9), so the count being approximate is
what limits the ceiling: a worker that streams fewer, larger frames than its
engine's real token count is paid for what the gateway counted, not for what it
produced. An engine whose own tokenisation differs from the estimate is flagged
as an under-claim rather than corrected. The fix is a real tokenizer at the
gateway, which is the same work as row 2.8.

19. **An unmeasured gateway job bills zero output, and a measurement that lands
late only flags.** R9 makes unmeasured output unbillable. A gateway-mode receipt
that arrives without a measurement is acknowledged as `running` and settled out
of band: the measurement settles it, and a background task closes the window at
zero output (`gateway_output_unmeasured`) after
`TCDN_AI_GATEWAY_MEASUREMENT_WAIT_SECONDS` (default 5 s). That is the safe
direction: it costs the node revenue and never charges the customer for
undelivered tokens. A measurement that arrives after that settlement is recorded
and flags `gateway_measured_after_settlement`; it does not rewrite the settled
charge, because money moves only through the admin refund path. Two residual
properties: the window is a wall-clock bound, not an ordering guarantee (a
gateway stalled past it bills zero output just like a gateway that measured
nothing); and the deferred settlement lives in the receiving process, so a
replica that exits inside the window leaves the job to the TTL sweep — which
releases the hold and likewise bills nothing.

## Canonical token counting is shadow-only (Phase B2)

1. **It is measured, never billed.** `tokenizer_count` computes the pinned
   reference tokenizer's count of the chat-rendered, profile-normalized text and
   writes it to `ai_jobs.shadow_prompt_tokens` / `shadow_output_tokens`, with
   the delta against the number the hold and settlement used. No price, hold,
   ledger entry or review decision reads those columns. Enforcement is a later
   phase, decided from the aggregate.
2. **The bar has not been met.** The agreed bar is ≥2000 requests, outputs up to
   `max_tokens` 4096 included, multi-turn, system prompts, non-English,
   whitespace-heavy and code; ≥99 % of requests within an absolute +1 token, and
   none off by more than 1 % of tokens beyond that tolerance. The local runs are
   **76 measured requests** against `qwen2.5:0.5b` (16 corpus cases, repeated
   five times, the 4096-token case once): prompt counts exact 76/76, output
   delta 0 (6) or −1 (70), none past the tolerance, all six coverage categories
   present; and the K1 re-run, **52 measured requests** (18 cases, `repeat 3`,
   two of them length-capped), prompt exact 52/52, output 0 (10) or −1 (42),
   none past the tolerance. Both are smoke tests, not a go/no-go: 76 and 52 are
   far below 2000, and `scripts/tokenizer_shadow_corpus.py` prints
   `INSUFFICIENT SAMPLE — do not read this as go/no-go`.
3. **One model family.** The only chat-template renderer is Qwen2.5 ChatML
   (`qwen2.5-chatml`), checked byte-for-byte against golden vectors generated
   from the pinned `chat_template` string. Any other family needs its own
   renderer and its own goldens; the profile's `chat_template_id` makes that
   explicit rather than silent.
4. **The engine counts one extra output token, and only at a natural stop.**
   Root-caused in K1 by re-running the corpus with `done_reason` and an
   ends-at-EOS check per response (52 measured requests, `repeat 3`, plus two
   corpus cases with an 8/16-token cap to force a length stop):

   | group | n | mean (canonical − engine) | distribution | mean with one EOS added |
   | --- | --- | --- | --- | --- |
   | `stop` | 42 | −1.000 | {−1: 42} | 0.000 |
   | `length` | 10 | 0.000 | {0: 10} | +1.000 |
   | `stop`, no trailing EOS in text | 42 | −1.000 | {−1: 42} | 0.000 |
   | `length`, no trailing EOS in text | 10 | 0.000 | {0: 10} | +1.000 |

   So the delta is not an off-by-one in our counting: it is the EOS the engine
   samples and bills but does not deliver. On a length stop no EOS is emitted,
   and the counts agree exactly. No frame or template suffix contributes:
   every one of the 52 deltas is explained by that single token, and adding it
   reproduces the engine's number in every group. The tolerance therefore stays
   +1 on outputs and **0** on prompts (unchanged by K1); a profile with a
   different behaviour needs a different tolerance, and that is a decision, not
   a default.
5. **Python/platform constraint.** The canonical tokenizer is the pinned
   `tokenizers==0.23.3` wheel (Apache-2.0, abi3, `manylinux_2_17_x86_64`). The
   deploy image is `python:3.11.9-slim` on amd64 and is covered; a deployment on
   a different platform or a Python that cannot use that wheel is covered only
   if the index has a matching wheel. With the flag on and the import
   unavailable, `decide_ai_mount` refuses to mount AI with an ERROR — it never
   serves an uncounted billing path.
6. **A tokenizer artifact must be present.** Counting loads
   `<TCDN_AI_TOKENIZER_ARTIFACT_DIR>/<sha256>.json` and verifies the digest on
   load. The real Qwen `tokenizer.json` is ~7 MB and is **not** committed; with
   no artifact directory (or a missing/mismatched file) the request proceeds and
   records `tokenizer_unavailable` / `tokenizer_profile_mismatch` as a shadow
   error.
7. **One refusal and three skips, all before a hold.** A prompt whose canonical
   count exceeds the profile's `max_context` is refused with `prompt_too_long`
   when a count proves it. A saturated tokenizer (`tokenizer_busy`), a count past
   its deadline (`tokenizer_timeout`), or any other counting failure is a shadow
   **skip**: the request proceeds uncounted, and the reason is recorded. K3b
   also answers the `prompt_too_long` question in the skip case: UTF-8 bytes are
   a lower bound on tokens, so a rendered prompt at or under `max_context`
   cannot exceed it; above that bound the request continues on the existing
   `max_prompt_chars`/body limits rather than being refused on an unproven
   guess. No skip leaves a hold, job row or ledger entry behind beyond the
   ordinary placement that follows.
8. **Counting is bounded by refusal, not by queueing (K3).** An exact count is
   CPU-unbounded on adversarial input, so counts run behind a slot counter
   (`TCDN_AI_TOKENIZER_CONCURRENCY`, default 4) and under a wall-clock deadline
   (`TCDN_AI_TOKENIZER_DEADLINE_SECONDS`, default 5). A full gate refuses
   immediately with 503 `tokenizer_busy` and `Retry-After: 1` — there is no
   waiter queue, so a slow tokenizer cannot turn into unbounded pinned
   requests. A slot is released when the tokenizer **thread** ends, not when the
   awaiting request times out, so a hung thread keeps its slot. In shadow mode
   that 503 is caught one layer up and turned into a recorded skip (item 7), so
   the customer never sees it; the counter still returns it to any caller that
   requires a canonical count.
9. **Artifact loading is a trust boundary (K4).** The artifact name must be a
   bare lowercase sha256 — no separators, no extensions beyond the added
   `.json`, no symlinks — the resolved path must be a direct child of the
   resolved artifact directory, the open does not follow links and is
   non-blocking (a planted FIFO previously hung the coordinator before any
   check), the file must be a regular file, and a 64 MiB ceiling is enforced on
   the open descriptor before a byte reaches the parser. A hash mismatch is
   detected before parsing; a mismatched file is never handed to the tokenizer
   library.
10. **The deploy image is proven, and the tokenizer is isolated (K5, K5b).** The
    production image (`python:3.11.9-slim`) builds, imports `tokenizers 0.23.3`,
    and counts inside the container; with the flag off, `app.main` imports with
    `tokenizers` made unimportable. K5b audited the nine-package Hub closure the
    earlier lock carried. `tokenizers` declares `huggingface-hub` for
    `from_pretrained`, but no source file imports it or calls any download API;
    the artifact is loaded with `Tokenizer.from_str`. The image therefore
    installs `tokenizers` alone from `requirements-tokenizers.lock` with
    `--no-deps --require-hashes`, and `check_lockfile.py` gates both files (an
    extra-lock package absent from `requirements.txt` is refused). Four of the
    nine dropped pins (huggingface-hub 2.5.0, filelock 4.3.1, httpx2/httpcore2
    2.16.2, PyYAML 6.0.4) were uploaded within 14 days of the audit; none is in
    the image now. `httpx2`/`httpcore2` are the pydantic-maintained continuation
    of httpx/httpcore (Tom Christie, BSD-3), not lookalikes; `hf-xet` is a
    compiled Rust wheel, also absent.

## Dispatch, abandonment and the sweep (K2)

`ai_jobs.dispatched_at` is the authoritative record that a job left the
coordinator. It is set in a single atomic statement (`UPDATE … WHERE
dispatched_at IS NULL RETURNING job_id`) at exactly two points: in the gateway
immediately before the first encrypted byte can reach a worker, and in the
direct placement route immediately before the ticket is returned to the SDK
client. `abandon_placement` refuses any job with it set, so a failure between
dispatch and settlement can no longer release a hold for work a worker may
already be running; the TTL sweep expires those jobs and frees the hold when no
receipt has arrived. A failure *between placement and dispatch* (a ticket that
does not verify, an encryption error) still abandons and releases the hold.
The previous proxy — "has a receipt or a gateway measurement" — is gone: it
missed exactly the pre-receipt window it was meant to cover and could be raced.

## Result verification is probabilistic — read this before trusting a result

Verification of inferenced output is **probabilistic, not a proof**. What the
design does:

- a deterministic sample of jobs (default `TCDN_AI_VERIFICATION_SAMPLE_PCT=3`)
  is chosen for redundant execution. The bucket is
  `HMAC-SHA-256(coordinator_secret, domain || job_id)`, so the job id alone does
  not reveal the decision;
- the sampled job is re-executed on a *different* operator, and the transcript
  commitments are compared (majority wins, disagreeing node loses reputation
  and can be suspended);
- the coordinator records the decision, the faulty node ids and the transcript
  root in the audit log.

What it does **not** do:

- it cannot detect a wrong answer that *every* sampled executor agrees on, or a
  model that is systematically biased rather than tampered with;
- it says nothing about the 97 % of jobs that are never sampled — those are
  trusted as reported;
- the **second execution is dispatched automatically in gateway mode** and
  cannot be dispatched in SDK mode, where the coordinator never holds the
  plaintext (gap 4). In gateway mode a sampled job is re-run on another operator
  and the two receipts are compared as soon as both arrive; in SDK mode the
  sample is recorded as `not_dispatched_sdk_mode` and nothing is compared, so
  the guarantee does not exist for SDK jobs at all;
- the sample is **not** derivable by the node from the job id (it is keyed with
  a coordinator secret), but it is still decided at placement, **before any commitment**:
  a compromised gateway — the one process that sees the decision and the
  plaintext — could learn which jobs are checked, and the decision does not bind
  the operator's transcript root;
- the shadow execution is paid: the second operator earns the compute share of
  its own token counts, funded from `platform:revenue` (never from the customer,
  who paid once) and capped per run by
  `TCDN_AI_VERIFICATION_PAYOUT_CAP_MICRO`. At 3 % sampling that is ~2.1 % of
  gross margin at the default 70 % compute share;
- the comparison is exact-hash with two executions, so a disagreement produces
  `inconclusive` and penalises nobody. It detects a *deterministic* divergence
  (a substituted model or binary), not a subtly wrong answer, and the tolerance
  registry that would score near-misses is still a placeholder.

### Which requests can be verified, and what coverage means

- Only a **deterministic** request is sample-eligible: the gateway samples a job
  exactly when `temperature == 0` (and refuses `seed` outright as an
  `unsupported_parameter`). A realistic mix measured with the real parser
  (`backend/scripts/verification_eligibility.py`) is 13 of 100 requests, so at
  the default 3 % sample **0.39 % of all requests** even get a comparison
  attempt. The sampling rate is not the coverage.
- Pairing never falls back to the same owner. If every other eligible node
  belongs to the job's operator, the sample is recorded as `no_alternate_node`.
  **A single-operator fleet cannot be verified at all**: every sample is lost,
  by design, rather than being "verified" by the operator's own second node.
- A sample that never completes (transport failure, no alternate node, endpoint
  refusal, daily cap, non-deterministic request) is a **lost sample**: it is
  recorded with its reason, never retried and never penalises either node.
  `GET /api/ai/v1/admin/verification-coverage` reports sampled, completed,
  in-flight and lost-by-reason, plus `coverage = completed / sampled` and the
  lost-sample rate. Zero samples reports `null`, never 100 %.
- The comparison can run over the pull transport as well: a listener-less pull
  node receives a verification envelope that is indistinguishable from a
  customer job.
- **C7/C2 re-measured (2026-11-30).** `scripts/verification_eligibility.py` on
  this branch still reports `13/100 requests deterministic (13.00%), sample 3%
  -> 0.39% of all requests get a comparison attempt`, and a seeded request is
  still refused with `unsupported_parameter` (shape `seeded_temp0`, count 2,
  `accepted: false`). **No change was made to sampling eligibility**: enabling
  sampling for seeded requests requires an honest-mismatch measurement across
  two real Ollama instances (200 prompts), and no Ollama instance exists on this
  machine, so the measurement is **not measured** and seeded requests stay
  ineligible. The default `temperature` is untouched.
- A 10-minute, 50-client pull soak at 20 % sampling (the C6b C2 run, scratch
  database kept) shows what coverage looks like in practice: **2792 jobs, 598
  verification rows — 475 `agreed/completed`, 98 `not_sampled/daily_cap_reached`,
  17 `dispatch_failed` with reason `verification_transport_failed`, 5
  `scheduled`, 3 `dispatched`**. So the daily cap, not the sampling rate, was
  the binding limit in that shape.

**P1 6.1 is still PARTIAL.** What is shipped: sampling at `temperature == 0`,
owner-distinct pairing, a third execution on disagreement, penalties only on a
majority verdict, pull-transport sampling, and per-reason lost-sample records.
What is not: seeded-request determinism is unverified (so seeded requests are
refused, not sampled), near-miss tolerance is a placeholder, and a single-owner
fleet cannot be verified at all (`no_alternate_node`). Same-owner collusion is
unverifiable by design; the C7 cheater soak in
`docs/tcdn-ai/VERIFICATION_REPORT.md` quantifies the escape fraction.

Nothing in this repository should be read as claiming "verified inference" for
unsampled jobs, or as a substitute for an independent evaluation of a model's
output quality.

## Tier and visibility disclosure

| Tier | State | What the operator can see | Where it is available |
|---|---|---|---|
| **Standard** | Available | In **SDK mode** the prompt and completion are encrypted end-to-end (X25519 + HKDF + AES-256-GCM) and the coordinator never sees either. In **gateway mode** (`/v1/chat/completions`) the coordinator relays the plaintext prompt and completion in transit, never logging or storing them. | Native API (`/api/ai/v1`) and the OpenAI-compatible surface |
| **Confidential** | **Not available in this build** | Nothing — a confidential job may only run on a node with a live, verified TEE attestation, and no real attestation verifier is shipped (gap 3) | Interfaces only; the SDK exposes `confidential=True` and the coordinator will refuse placement with no eligible attested node (`no_eligible_worker`) |

So: **standard is explicitly non-confidential.** Anything that must not be
visible to the platform needs end-to-end encryption, and this build cannot serve
that tier on real hardware. Gateway mode is standard-tier only and rejects a
`confidential` parameter rather than silently downgrading. Track these claims
against `API.md` §"OpenAI-compatible surface" and the `tcdn` object on every
gateway response (`mode`, `prompt_visibility`, `confidentiality`).

## Things that are real, not simulated

- Ed25519 tickets, receipts, manifests and verdict documents; X25519 per-request
  key agreement; HKDF-SHA-256; AES-256-GCM; TLS 1.3-only client contexts.
- Integer micro-credit ledger with holds, idempotency and exact 70/10/20 splits.
- Signed payment webhooks with idempotent replay handling.
- Shard integrity: per-shard SHA-256, Merkle proofs, corrupt-peer banning, resume,
  quota and path-traversal defences.
- Confidential placement filter with no downgrade path, plus worker-side refusal.
- Import-time production config gates that refuse to boot on insecure settings.

## The committed canary bank is burned; the live bank is only as private as its file

C10/C-PRIV removed the bank from the repository: `app/ai/canaries.py` now holds
the mechanism, two synthetic test fixtures and a deterministic parametric
generator, and the real bank lives in a JSON file outside the tree
(`TCDN_AI_CANARY_BANK_FILE`) loaded into the database registry by an admin-only
script or route. Three residuals remain:

1. **The old bank is burned.** It was committed in `6b8ad32` and remained in
   every tree through `84461ec` (45 remote-reachable commits across 823 remote
   commits; see C10_REPORT §3i). The repository is public, so those 24 prompts
   must be assumed known to workers. They are deleted, never registered again,
   and a fresh seed generates the replacement bank.
2. **The private bank is still plaintext on the operator's host.** Anyone who
   can read the file (or the seed) can answer the probes. It is gitignored, the
   secret scanner refuses the path, the loader refuses a path inside the repo,
   and the file is created 0600 — but it is not encrypted at rest. A leak burns
   the bank again: generate a new seed and reload.
3. **Parametric probes have a recognisable *shape*.** The measured bank (40
   probes from one seed) spans 53-87 characters with 18 distinct openings and a
   most-repeated 3-word shingle of 8/40 (20%); 33/40 carry an explicit format
   instruction, because a transformation prompt must say what to transform. A
   worker can therefore sometimes tell it is being probed by shape. It cannot
   answer without the token, which changes with the seed, and rotation is now a
   registry operation rather than a code change.

Registration requires two independent trusted engine sources per accepted hash;
probes loaded from a file with one source never penalise. Canaries remain one
signal among several: redundant execution and the conviction rule do not depend
on them.
