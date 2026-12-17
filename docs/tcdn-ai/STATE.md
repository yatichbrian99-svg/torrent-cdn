# TCDN-AI — STATE (single source of truth)

Last updated: **2026-12-17** (C12: Z1b coordinator shedding fix — park
reservation release, orphan-hold sweep, pull-start ack retry — Z2b late
measurement wait; PR #89 stays DRAFT; CI externally blocked by Docker Hub 429).

Previous: **2026-11-28** (Phase C5: pull state moved to a dedicated
noeviction Redis with a startup policy gate, a decoded-output cap on the push
relay, and a local CI runner; no billing, flag or deploy change)

Previous: **2026-11-27** (Phase B2 closure K1–K6 plus K5b/K3b: EOS delta
root-caused, `ai_jobs.dispatched_at` dispatch marker, shedding tokenizer gate,
artifact-load hardening, container-proven image, isolated tokenizer lock,
shadow skips for capacity refusals, admin error/skip breakdown; no billing
change. Phase C2 transport plumbing: signed `nodes.transport`, server-derived
health, scheduler transport filters, admin worker counts. Also this date:
V-12 hardening)

Previous: **2026-11-26** (audit refresh: AI code confirmed on `main`, V-12
store posture, deprecated `TCDN_AI_ENABLED` removed)

**Where it lives.** TCDN-AI is on **`main` @ `cef4b43`** — merged as `284d1fd`
(recorded as PR #47 in `PUSH_CHECKLIST.md`), including the F-10 fix. Production
nevertheless serves it **dark**: `ENABLE_TCDN_AI` is not set in `render.yaml`, so
`/api/ai/v1/*` and `/v1/*` are not mounted there. Earlier revisions of this file
said `main` carried no AI code and no F-10 fix; that was true before `284d1fd`
and is not true now. The feature branches named in older notes
(`fix/tcdn-ai-redis-replay-nonce`, `fix/product-security-hardening`) are merged
and are history, not current work.

**Measured 2026-11-26** on a worktree whose `app/ai` and `tcdn_ai_sdk` trees are
identical to `main` (`898a7b1`, a CDN auth-only branch): AI subset with the flag
on — **580 passed, 33 skipped, 0 failed**, 30 s, exit 0. Every skip is one of the
real-service lanes (`TEST_POSTGRES_URL` / `TEST_REDIS_URL` unset), not a
disabled test. `scripts/dead_code_audit.py` **passes** with 0 findings. Level 1
status recomputed from `PUSH_CHECKLIST.md` (not copied): **56 P1 rows — 47
clean `VERIFIED`, 7 `VERIFIED` carrying a qualifier, 2 `PARTIAL` (4.4 live
Paystack, 6.1 verification)**; 0 `MISSING`. The seven qualifier cells, verbatim:
`**VERIFIED (scope in notes)**` (1.9), `**VERIFIED (limited)**` (3.1),
`**VERIFIED (self-review)**` (5.1), `**VERIFIED (limited)**` (5.3),
`**VERIFIED (one HIGH accepted on evidence)**` (5.5), `**VERIFIED** (real swarm
still absent)` (7.1), `**VERIFIED (limit found)**` (10.2).

*Corrected 2026-11-27:* this paragraph previously said 55 rows / 53 verified.
The parser had dropped **2.4b**, the only P1 row with a non-numeric id. No row
status changes: the same file parsed correctly gives 56, and the old figure is
withdrawn.

**Launch-relevant qualifiers (2026-11-27).** Two of those seven rows are
launch-relevant rather than hygiene, and are flagged here so a launch review
cannot miss them: **5.5** `**VERIFIED (one HIGH accepted on evidence)**` — an
accepted HIGH plus no ZAP run against a live stack; and **7.1** `**VERIFIED**
(real swarm still absent)` — the origin fallback is shipped and tested, a real
peer-to-peer swarm is not. **No status changes:** the cells are quoted exactly as
`PUSH_CHECKLIST.md` has them.

**Phase C4 — pull transport end to end (2026-11-28, branch
`fix/tcdn-ai-phase-a`, pushed as draft PR #89).** The listener-less worker loop, streaming
frame upload and gateway consumer now exist behind the same
`TCDN_AI_PULL_TRANSPORT` flag (default **off**; off means the routes are absent).
`scripts/ai_worker.py --transport pull` parks with jittered backoff, signs a
start ack over `{job_id, claim_id}`, uploads the worker's sealed frames, and
reports a job it cannot run; nothing listens. The gateway `XREAD`s the same
sealed frames from Redis and produces the same SSE/JSON, gateway measurement and
tokenizer-shadow row as push. Frames are bounded at 8 MiB each and 4 MiB per
upload, and an unread or stalled stream is aborted `pull_backpressure`. A worker
that dies after ack fails the job once (no re-offer, no billing); a replica can
be killed while a worker is parked and it re-parks. The real Redis
stop/start matrix passes for park, claim, upload and consume, and the canary
scan is clean across completion, cancel, expiry, worker kill and replica kill.
Admin status reports `frames_in_flight`, `backpressure_aborts` and
`idle_timeouts` alongside strikes. Stock OpenAI-client runs (stream and
non-stream) settle through Echo and through a real Ollama `qwen2.5:0.5b`
engine. Still absent: verification or confidential work over pull, lease/requeue,
and any `render.yaml` enablement.

*Correction (2026-11-28):* this paragraph used to call the branch "unpushed".
It is pushed — `fix/tcdn-ai-phase-a` at `53ffd04`, opened as **draft PR #89**
against `main` and deliberately left unmerged. The commits added after
`53ffd04` by Phase C5 are local to the worktree until someone pushes them.

**Phase C5 — pull state is not cache (2026-11-28, branch
`fix/tcdn-ai-phase-a`, after `53ffd04`, unpushed).** Three closure items that
change what a deployment must provide, and no change to how a job is priced:

* **The pull store is its own Redis database.** `TCDN_AI_REDIS_URL` must be
  set, and must not equal `REDIS_URL`: parks, claims, queue entries, frame
  streams, strikes, nonces and tickets are live work, and the CDN's cache URL
  is a database whose keys are allowed to disappear. The mount decision
  refuses pull without it, naming both settings.
* **Its eviction policy is verified at startup.** `CONFIG GET
  maxmemory-policy` must answer `noeviction`; anything else refuses to boot
  with an ERROR naming the setting, including `volatile-*` (a TTL does not stop
  eviction before expiry, and a claim lives 900 s). A provider that forbids
  `CONFIG` is supported through `TCDN_AI_REDIS_NOEVICTION_ACK=true`, which is
  logged as an OPERATOR ASSERTION and cannot override a policy it can read.
  Both Render spellings seen on this account are refused as shipped:
  `render.yaml` declares `volatile-lru` for `torrentcdn-redis`, and the live
  service reported `allkeys_lru` in the Nov 2026 inventory.
* **The push relay bounds decoded output.** A worker that streams token frames
  and never sends a receipt used to make the coordinator buffer an unbounded
  completion. The cap is the smaller of 4 MiB (the pull upload cap) and
  `max_tokens * 32` bytes, refuses with `worker_output_too_large`, and bills
  nothing because no receipt is read.

Making the pull store its own database also fixed a latent split: park keys
were written through the coordinator's shared client while `BLPOP` read the
pull client, so the two agreed only while both pointed at one database. Both of the store's pools now live on the pull URL, which is also why the G2 budget
formula changed twice: from `park_pool * workers + reserved` to
`(park_pool + reserved) * workers` (the reserve is per process too), and then
to `2 * park_pool * workers` after a real 40-park run showed that a smaller
side pool starves the fleet (36 of 40 parks reached the nonce stage within the
parks' own 10 s window), and finally to `2 * park_pool * workers + reserve`
when the ruling restored the reserve to the formula. The defaults are sized to
the plan production runs on: `TCDN_AI_PULL_PARK_POOL_SIZE=20` and
`TCDN_AI_REDIS_MAX_CONNECTIONS=50`, so 2 × 20 × 1 worker + 10 reserve = 50,
exactly the free plan's allowance.

**Phase C5 measured (2026-11-28, this worktree).** Real Postgres 16.4 + Redis
7.4.2, flag on: the AI subset (`tests/test_ai_*.py`, part3 coverage,
authorization matrix) is **965 passed, 6 skipped, 1 flaky** — the flake is
`test_ai_pull_real_app.py::test_the_default_pool_saturates_at_forty`, which
passed standalone twice and is timing-bound (10 s deadline for 40 parks), not
assertion-bound. Full suite without the service lanes: **1832 passed, 87
skipped, 0 failed**. `ruff check`, `ruff format --check`, `mypy-ai.ini`,
`dead_code_audit.py`, `sql_injection_audit.py`, `security_audit.py`,
`check_lockfile.py` (runtime and dev), the full-tree secret scan and the
blocking image build are all green locally.

**Phase C3 — pull channel (2026-11-27, branch `fix/tcdn-ai-phase-a`, unpushed).**
A Redis-backed park/claim/wake path now exists behind
`TCDN_AI_PULL_TRANSPORT` (default **off**; off means the routes are absent).
`POST /api/ai/v1/nodes/{id}/pull` long-polls up to 25 s, returns 204 on timeout,
and holds no DB connection; parks are random `park_id` keys (no `SET NX`), so a
zombie request can never receive a later job. Claim is DB-first (`dispatched_at`
conditional update) then LPUSH; a failed push or a missing start ack within 30 s
fails the job early, releases the hold, and refuses a late receipt `job_failed`.
Auth is a worker-scope API key plus a signed envelope in `tcdn-ai/pull/v1` with
a single-use nonce. Pull nodes are gateway-only and excluded from verification
(`pull_unverified`) until C4. Redis is mandatory: pull on without `REDIS_URL`
refuses the AI mount with an ERROR naming both settings. The free Render Key
Value plan allows 50 connections; the dedicated park pool defaults to 40 and the
per-instance cap is lowered to that. Verified with a live Redis lane, an opt-in
container outage test, and two real uvicorn processes against one Postgres and
one Redis. No frame upload, gateway consumer, worker loop, or `render.yaml`
enablement. `ENABLE_TCDN_AI` remains unset in `render.yaml`.

**Phase B2 — canonical token counting is shadow-only (2026-11-27, branch
`fix/tcdn-ai-phase-a`, unpushed).** The gateway now counts the chat-rendered,
profile-normalized prompt and the delivered text with the pinned
`tokenizers==0.23.3` reference tokenizer, stores both on `ai_jobs`
(`tokenizer_id`, `profile_hash`, `shadow_prompt_tokens`, `shadow_output_tokens`
and their deltas), and reports the distribution on the admin-only
`GET /api/ai/v1/admin/tokenizer-shadow`. **It changes no money:** a settlement
test runs the same overclaiming job with and without shadow rows and asserts
identical status, hold, billed tokens, split, ledger entries and review flag. A
profile is a manifest artifact: fetched through the existing SSRF-safe path at
registration, verified against the manifest hash, refused with
`tokenizer_profile_mismatch`; a model without one is refused with
`unknown_tokenizer_profile` unless `TCDN_AI_GATEWAY_UNKNOWN_TOKENIZER=experimental`.
The go/no-go bar is ≥2000 requests, prompts exact, outputs within +1 token, none
beyond 1 % past that tolerance; the local 76-request corpus (prompt 76/76 exact,
output delta 0 or −1) and the K1 52-request re-run are **not** a go/no-go, and
the runner says so. Enforcement remains a later phase. `ENABLE_TCDN_AI` is
still unset in `render.yaml`.

**Phase B2 closure (K1–K6, 2026-11-27, same branch).** K1 root-caused the −1:
re-running the corpus with `done_reason` and an ends-at-EOS check gives delta
exactly −1 for all 42 natural stops and exactly 0 for all 10 length stops, and
adding one EOS reproduces the engine's count in every group — the tolerance is
unchanged and now explained. K2 replaced the receipt/measurement proxy for
abandonment with `ai_jobs.dispatched_at`, set atomically before the first byte
to a worker (gateway) or before the ticket is returned (direct mode);
`abandon_placement` refuses a dispatched job and the TTL sweep owns it. K3 made
the counting gate shed load (`tokenizer_busy`, 503 + `Retry-After`) and released
a slot only when the tokenizer thread ends. K3b then changed what the *shadow
path* does with that refusal: `tokenizer_busy` and `tokenizer_timeout` no longer
fail a chat request. The count is skipped, `tokenizer.shadow_skipped` records
the reason and the UTF-8 context bound that stood in for `prompt_too_long`, and
the request proceeds. `prompt_too_long` is still refused before a hold when a
count proves it; when the counter is unavailable, bytes ≤ `max_context` prove
the prompt fits and the existing `max_prompt_chars`/body limits guard the rest.
K4 hardened artifact loading (bare-digest names, no symlink escape, no-follow
non-blocking open, 64 MiB cap before parse, hash check before parse). K5 built
the real image and counted in it, which exposed that the T0 lock was unbuildable
for missing transitive pins. K5b audited those nine pins: four were uploaded
within 14 days of the audit, the closure is declared by `tokenizers` only for
`from_pretrained` (never called here), and the image now installs `tokenizers`
alone from `requirements-tokenizers.lock` with `--no-deps --require-hashes`.
K6 added the shadow-error breakdown by reason; the report also counts skips by
reason. The suite on this tree is **793 passed, 5 skipped** with real
Postgres+Redis (no lanes: 743/38 earlier on this branch) against a `b22de03`
baseline of 680/4.

**Phase C2 — transport plumbing, no push behaviour change (2026-11-27, same
branch).** `ai_nodes.transport` is a signed registration field (`push` default,
`pull` accepted), added by an idempotent `ALTER`, with `node.transport_changed`
audited when it changes. Placement applies hard filters before scoring: a pull
node is rejected as `pull_requires_gateway` for SDK/direct placement and
`pull_not_parked` for the gateway until a parked registry exists (so pull nodes
are never selected today); a push node with no endpoint is `no_endpoint`.
Push-node winners, scores and counts are pinned unchanged. Heartbeat health is
now derived from heartbeat age, not the worker-supplied `relay_reachable`, and
the public status payload keeps its existing keys; push/pull counts live behind
`GET /api/ai/v1/admin/workers` (`require_admin_jwt`).

**Measured 2026-10-30, the security scanners** (CI run **41013374030**, all three
jobs green on `3b3c588`): the blocking Trivy gate reports **0** fixed CRITICAL/HIGH
findings — debian 12.15 **0**, python-pkg **0** — with `backend/.trivyignore`
**empty**, so nothing is tolerated. The five HIGHs it had been failing on were
not installed packages at all: pip ships vendored copies of msgpack, urllib3 and
setuptools (`pip/_vendor/vendor.txt`) and the scan reads those declarations as
installed, so no dependency bump could clear them. The image installs nothing at
run time, so pip is now removed after the dependency install; `constraints.txt`
keeps a floor under urllib3 (reachable only through botocore's `>=1.25.4`) and
setuptools. Fuzzing ran the full budget: **6 targets × 60 s, 22.8 M cases, 0
findings** (`evidence/03-security/fuzz-ai-60s.json`). ZAP is the one scanner that
has not run — there is no live stack to attack — and that is why row 5.5 stays
`PARTIAL`.

**Measured 2026-10-27** (this pass, no Postgres or Redis attached locally — those lanes
run in CI): full suite flag **on** **1056 passed, 21 skipped**, 97 s, exit 0; flag **off**
**996 passed, 81 skipped**, 81 s, exit 0. CI on the pushed commits (run numbers in
`PUSH_CHECKLIST.md` §"CI evidence — the M4 push"): `ai-store` 61 + 18 + **365** passed,
`tests` 997 passed / 81 skipped, frontend 179 passed, JS client **19/19**, real engine
**success**, `container-scan` and `static-audit` **success**.

**Measured 2026-10-28, after the staging kit** (no Postgres/Redis attached, so those
lanes skip): full suite flag **on** **1148 passed, 29 skipped**, 152 s, exit 0; flag
**off** **1072 passed, 105 skipped**, 80 s, exit 0. Route matrix **113 routes**
(public 21 / jwt 45 / admin 23 / api-key 10 / signature 1 / viewer 7 / internal-hook
6). Staging kit verified end to end on a **local production-mode deployment**
(Postgres 16 container, Redis container, `APP_ENV=production`,
`TCDN_AI_ENVIRONMENT=production`, real Ollama `qwen2.5:0.5b` worker): bootstrap
registered the account, the signup grant landed (`credits 500.00`), and
`scripts/staging_smoke.py` printed **PASS — 8/8** twice, exit 0, with the ledger
invariant and `ledger balance == /balance` both asserted against the database.
That run found and fixed the launcher heartbeat bug (checklist row 3.2).
New files: `render.staging.yaml`, `docs/tcdn-ai/STAGING.md`,
`docs/tcdn-ai/WORKER_NETWORKING.md` (design for checklist 3.4, P2),
`backend/scripts/{staging_bootstrap,staging_smoke,ai_keyring_init}.py`,
`app/ai/{status,signup}.py`.

**Measured 2026-10-28** (independent-audit fixes F-1…F-6 and Level 1 rows 2.3, 2.6,
3.2; no Postgres/Redis attached, so those lanes skip):
- Full suite, flag **off**: **1057 passed, 99 skipped**, 102 s, exit 0. Flag **on**:
  **1127 passed, 29 skipped**, 70 s, exit 0. One invocation each, no per-file split.
- Break tests **24/24 CAUGHT, 0 unproven** (`evidence/06-break-tests/`).
- Route matrix **112 routes** at that point (public 20 / jwt 45 / admin 23 / api-key 10 /
  signature 1 / viewer 7 / internal-hook 6; the `/api/ai/v1/status` route added by the
  staging kit took it to 113 — see the block above); flag-off OpenAPI **79 paths**,
  flag on **97** (**18** AI paths); schema **17** `ai_*` tables / 8 `ALTER` statements.
- `ruff check .`, `ruff format --check app/ai tcdn_ai_sdk`, `mypy --config-file
  mypy-ai.ini`, the dead-code audit, the SQL-injection audit and the static
  security-header audit all clean.
- Evidence added this pass: `evidence/12-billing-authority/overclaim-tests.txt`
  (ledger postings for a worker that claims 3 000 output tokens and is billed for the
  100 the gateway counted), `evidence/03-security/gitleaks-value-scoped-2026-10-27.txt`.

**Measured 2026-10-26** (evidence in `PUSH_CHECKLIST.md`, `evidence/06-break-tests/`,
`evidence/09-openai-gateway/`):
- Full suite, flag **on** (real Postgres attached): **1030 passed, 4 skipped**, 108 s, exit 0.
- Full suite, flag **off** (real Postgres attached): **971 passed, 63 skipped**, 70 s, exit 0.
- AI subset (flag on): **327 tests**; `ai-store` lane (Postgres + migrations + schema
  contract): **18 passed** on a fresh database.
- **M3 pass, no Postgres attached** (the Postgres lanes skip): flag on
  **1020 passed, 21 skipped** in 81 s, flag off **961 passed, 80 skipped** in 99 s;
  AI subset **303 passed, 21 skipped**; the new `test_ai_redundant_execution.py`
  **7 passed**. `ruff check` + `ruff format --check` clean on every touched file.
- Break tests: **24/24 CAUGHT, 0 unproven** (was 12/13 with the 13th silently
  unproven — the harness's mutation target had drifted and it never printed the
  error; eleven controls were added with the audit and Level 1 fixes: billing
  authority (three), the SSRF pin, the JWT-only admin money routes, the schema
  gate, atomic nonces in both stores, job ownership on ack, the per-key
  concurrency cap, and the supervisor's backoff).
- Official **JavaScript** OpenAI client: **19/19 checks** against a live uvicorn
  gateway (`evidence/09-openai-gateway/js-client.json`), now a committed, CI-gated check.
- Boundary contracts: `CONTRACTS.md` TB1–TB7 + **23** contract tests.
- Open blockers for Level 1 **at that date** (see the 2026-11-26 block at the top
  for the current count): **5** unfinished [P1] rows (0 `MISSING`; 3 `PARTIAL`:
  4.4, 6.1, 12.4). Rows 3.3, 4.5, 7.2, 10.1, 10.2 and 12.5 closed on
  2026-10-29/30, then 5.5, 12.3 and 12.4 on 2026-10-30; 2.3, 2.6 and 3.2 closed on 2026-10-28.
- Release shape: **PR #46 (draft)** carries the CDN fixes **alone** — no `app/ai`, no
  `tcdn_ai_sdk`, no `render.staging.yaml` — for a dark merge; **PR #47 (draft)** carries the AI
  branch. Order, auto-deploy surfaces, migration impact, the production smoke list and the
  one-step rollback are in [`MERGE_PLAN.md`](MERGE_PLAN.md). ZAP now runs **in CI**
  (`.github/workflows/dast-zap.yml`: two passes, authenticated pass proven, 0 HIGH, findings
  recorded in `evidence/03-security/dast-ci-2026-10-30.md`); the hosted staging blueprint has
  still never been applied.

Read this first, then `HANDOFF_AUDIT.md`. The authoritative detail is the audit;
this file is the short, current status.

## 1. Milestone status

| Milestone | Status | Evidence / blocker |
|---|---|---|
| M1 Crypto, keyring, tickets | **Done and verified** | 221 AI tests; break tests 10/10 |
| M2 Models + `ai_*` DDL | **Done and verified** | Fresh DB creates all 14 tables and re-runs cleanly; `tests/test_ai_migrations.py` (row 1.9) proves upgrade from a previous version keeps rows; `tests/test_ai_schema_contract.py` plans every SQL statement in `app/ai` with `PREPARE`, so a query naming a column the DDL never got fails the build instead of production (39 statements, 0 failures); no dead tables; every table has a PK |
| M3 Coordinator: auth, registry, scheduler, placement | **Done and verified** | Live journey `JOURNEY OK` |
| M4 Worker: ticket validation, AEAD, receipts | **Done and verified** | Live journey; e2e test; F-04/F-05 fixed |
| M5 Python SDK + e2e streaming | **Done and verified** | 221 tests; live journey |
| M6 Ledger, credits, holds, settlement | **Done and verified** | Live invariants; in gateway mode the gateway's **own measurement** of the prompt and delivered tokens outranks an overclaiming receipt (the lower count is billed) and per-node overclaim rates suspend a node and hold its payouts (`test_ai_node_billing.py`, 14 tests); billing is driven by the worker's **signed receipt** (the settlement bypass that made completions free for a client that never acked is fixed: `TestEncryptedJob::test_placement_worker_receipt_ack_settlement`); the hold is a hard billing ceiling, over-hold receipts are capped and flagged, and an over-held or mismatched ack flags review without undoing the charge; Postgres lane 7/7 |
| M7 P2P weight streaming | **Partial** | Manifest/Merkle/fetch tested; no real WebRTC/libtorrent transport; no direct-to-VRAM |
| M8 Seeder receipts + payout split | **Partial** | Math/fraud controls unit-tested; no ingestion or payout issuance |
| M9 Result verification (Part 3) | **Partial — wired, keyed and paid in gateway mode** | Placement issues a second signed ticket to a *different* operator and records it in `ai_verifications`; the gateway dispatches it in the background and compares the two output hashes as soon as both receipts land (`test_ai_redundant_execution.py`). Since M4 the sample is `HMAC-SHA-256(coordinator_secret, domain \|\| job_id)` at a **3 %** default (`test_sample_is_not_derivable_from_the_job_id`), and the shadow operator is **paid** the compute share of its own tokens from `platform:revenue`, capped and idempotent per shadow job (`TestShadowPayout`). Still missing: a decision taken **after** a commitment, any SDK-mode path (no plaintext at the coordinator), and real tolerance profiles — 6.1 stays `PARTIAL` with those two clauses named |
| M10 Confidential tier | **Simulated / interfaces only** | Policy + simulated adapter tested; real SEV-SNP/TDX/NVIDIA verifiers fail closed |
| M11 Burn module | **Disabled** | Dry-run only, off by default, legal ack required in production |
| M12 Hardening, docs, full gate | **Partly done** | CI is green on GitHub (all five workflows at `0360b10`, incl. the AI Postgres/Redis job, `ai-types`, and the nightly real-engine job). `container-scan` is now **blocking** and green with 0 fixed CRITICAL/HIGH (run `41013374030`), together with SAST, gitleaks, the full fuzz budget and **ZAP in CI** (two passes, 0 HIGH, findings in `evidence/03-security/dast-ci-2026-10-30.md`); soak/chaos/pentest still missing; coverage 84 % |
| Test-harness fix: full-suite hang | **Fixed and verified** | Root cause: every `TestClient` startup opened a real asyncpg pool from `main.py`'s own `get_db_pool` binding (unpatched). Now hermetic; whole suite in one invocation, 4/4 green (`evidence/09-openai-gateway/full-suite*.txt`) |
| M14 Real engine in CI + real email flow (Section C item 2) | **Done and verified** | Ollama 0.33.2 + `qwen2.5:0.5b` on CPU: `tests/test_ai_engine.py` 4/4; journey 12/12 with real inference and real verification link — `evidence/10-real-engine/`; nightly job `tcdn-ai-engine.yml`. Found and fixed the hold-underestimation bug and H-1 |
| M13 OpenAI gateway (Section C item 1) | **Done and verified** | `/v1/models`, `/v1/chat/completions` (JSON + SSE); 14 tests incl. official OpenAI Python client; official JS client driven against a live uvicorn server: `evidence/09-openai-gateway/` |

## 2. What is verified (ran in this session)

- Live end-to-end: signup → verified → 2FA enforced → API keys → credits
  (duplicate callback idempotent) → model registration → worker registration →
  non-streaming + streaming inference → balance/usage → ledger/hold/canary
  invariants. Raw: `evidence/08-handoff-audit/journey.txt`.
- **Whole backend suite in ONE pytest invocation, flag on and flag off**, twice
each, no hang: `925 passed, 11 skipped` (flag on) and `879 passed, 57 skipped`
(flag off) in 70-100 s. Raw: `evidence/09-openai-gateway/full-suite-on.txt`,
`full-suite-off.txt`.
- The 13 break-test controls (receipt/ticket/crypto/ledger/attestation/admin/
  Merkle/payments/gateway/hold-headroom/dispute-hold-release/ownership) —
  `evidence/06-break-tests/`.
- OpenAI gateway: official OpenAI **Python** client (non-streaming and streaming
  with `include_usage`, tools rejected with OpenAI's error shape) and official
  **JavaScript** client against a live uvicorn server — `evidence/09-openai-gateway/`.
  Canary tests prove the prompt is absent from logs and stored rows.
- **Real inference + real email verification**: Ollama 0.33.2, `qwen2.5:0.5b`,
  CPU. Adapter tests 4/4, journey 12/12 in 8 s, settlement with `held_micro=0`,
  ledger net equals balance, no canary retention — `evidence/10-real-engine/`.
  The account was unverified until the token from the recorded email was used.
- **Redundant execution** (checklist 6.1): a sampled job runs twice on two
  registered operators, the second run's receipt is verified against its own
  node key, the pair is compared once both arrive, the customer is billed once,
  and the refusal paths (`no_alternate_node`, `daily_cap_reached`,
  `not_dispatched_sdk_mode`, `dispatch_failed`) are recorded rather than silent —
  `tests/test_ai_redundant_execution.py`. The sample is keyed with a
  coordinator-side secret (3 % default, shared daily cap), and the shadow run is
  paid from `platform:revenue` with one ledger entry per shadow job.
- **M4 artifacts**: `CRYPTO_REVIEW.md` (16 primitives, citation-checked),
  `KEY_INVENTORY.md` (9 keys, rotation/revocation), the dependency-derived
  authorization matrix (68 routes, `unclassified` fails), two coordinators over
  one Redis (`test_ai_two_instances.py`, 6 tests) **and over a real Redis**
  (`test_ai_two_instances_live.py`, 6 tests, database 15), the environment-wide
  canary scanner (`scripts/canary_scan.py`), and the payout kill switch
  (`ai_controls`, `409 payouts_paused`, audited).
- **Blocker-class defect found by the live lane and fixed**: the Redis-backed
  replay/nonce stores drove an `redis.asyncio` client through a sync bridge that
  ran on a fresh event loop, so every command raised `got Future attached to a
  different loop` and the fail-closed branch refused **every ticket as a replay**
  whenever Redis was configured. The stores now derive a blocking client from the
  pool's own connection settings. Without the fix the live file fails 2 of 6;
  with it, 6/6.
- Break tests `24/24` CAUGHT, 0 unproven.
- `ruff` clean; SQL-injection audit clean; gitleaks history 0 findings;
  `secret_scan.sh --full` clean; `pip-audit` no known vulnerabilities.
- Frontend `tsc --noEmit` clean, `179` Vitest tests pass.
- **M2 data layer, against real Postgres** (fresh throwaway schema per test):
  `test_ai_postgres.py` + `test_ai_migrations.py` + `test_ai_schema_contract.py`
  = **17 passed** on one fresh database (the exact `ai-store` CI lane). The
  schema contract's negative control proves the check can fail: `PREPARE`
  rejects `SELECT does_not_exist FROM ai_jobs`, so a green run is meaningful.
- **Production probes fail closed on the scheduled run.** All four
  `*_audit_prod.sh` probes skip a rejected `E2E_ADMIN_TOKEN` on branch/PR runs
  (warning annotation, exit 0) but on the scheduled run on `main`
  (`PROBE_STRICT_CREDENTIALS`) they emit an `::error` and exit non-zero, so the
  daily job goes red instead of silently passing. Behaviour pinned by
  `tests/test_probe_strict_credentials.py` (12 tests: 4 probes x skip/strict/
  caller-propagation).
- **Dependency-audit exceptions verified against what actually ships.**
  `undici` and `vitest` are `dev=true` in `package-lock.json` (undici only via
  `jsdom`), absent from `npm ci --omit=dev`, and imported by nothing outside
  tests. `tailwindcss` was **wrongly** a runtime dependency: it is a PostCSS
  compiler, so it moved to `devDependencies` and `frontend/Dockerfile` now runs
  `npm prune --omit=dev` after the build. Verified **inside the built image**:
  `undici`, `vitest`, `tailwindcss` and `jsdom` are all absent, 302 packages
  remain, `next` and its CLI are intact, and the image serves `GET /` -> 200 in
  2 s as the non-root `node` user. The browser bundle (`.next/static`, 55
  chunks) greps clean for all three, and none is traced into `.next/standalone`
  (the only `undici` strings are URLs in Next's own comments).
- **Frontend production build succeeds** (the earlier Google-Fonts blocker was
  environmental): `npm run build` exit 0, webtorrent patch guard OK.

## 3. What is NOT verified

- The OpenAI-compatible gateway has **not** been run against a real inference
  engine (only the echo worker) and has no load/soak test yet.
- Coverage gate (84 % < 85 %).
- Real vLLM/Ollama inference, real GPU, real attestation hardware, live
  Paystack, M-Pesa.
- 30-min sustained / 4-h soak / 10× spike, chaos (kill, partition, disk, clock,
  provider outage), full-budget fuzzing, ZAP, Trivy, SBOM re-run, independent
  pentest/crypto review.
- ~~Any CI run of an AI test on GitHub~~ **Now verified**: the Postgres/Redis
  job runs `test_ai_core.py`, `test_ai_redis.py` and the real-Postgres
  `test_ai_postgres.py` on every push to the trial branch and passes in ~50 s
  (run `40184119060`), and the nightly engine job runs real Ollama inference
  (`40184119132`).
- The canary scanner's **Postgres and Redis modes** have not been executed
  anywhere: CI has no service container for it and this environment has neither
  service. The store snapshot it scans is the same object graph those modes
  persist from, so the assertion is equivalent, not identical.
- **F-10 is fixed on `fix/product-security-hardening` only** — `main` still has
  the un-required `decode_access_token`. Nothing is deployed until that branch
  merges.

## 4. What is simulated (and labelled)

| Component | Label | Production behaviour |
|---|---|---|
| `SimulatedVerifier` (attestation) | `status="simulated"`, reason string | Refused by `AttestationService.accept` — **but** see the config trap below |
| `SevSnpVerifier` / `TdxVerifier` / `NvidiaGpuVerifier` | fail closed | Raise `attestation_verifier_unavailable` |
| `EchoBackend` inference | `/health` says `dev-stub` | Refuses when `ALLOW_DEV_STUB_BACKEND=false` |
| `FakePaymentProvider` | event provider `"fake"` | Refuses construction in production |
| `GpuDirectSink` | raises `HardwareUnavailable` | Never pretends to load weights |

## 5. Decisions in force (details in `ASSUMPTIONS.md`)

- Python/FastAPI inside `backend/`; no new runtime. SDK is Python; TS is a port
  spec only.
- Postgres via asyncpg, hand-written idempotent DDL at startup, no Alembic.
- `cryptography` primitives only: Ed25519, X25519, HKDF-SHA-256, AES-256-GCM.
- Canonical JSON = sorted keys, `,`/`:`, UTF-8; every signature covers
  `domain || 0x00 || canonical_json(payload)`.
- Money is `int` micro-credits (1 credit = 1e6; $1 = 1e8). Floats rejected.
- Split is `compute//100`, `seeder//100`, platform absorbs remainder.
- IDs: `node_<hex>`, `job_<uuid>`; timestamps are UTC epoch seconds.
- Errors: JSON `{"error":{"code","message","details"}}`; codes in
  `app/ai/errors.py`.
- In-process state (rate limit, replay cache, nonces) is a documented
  limitation, not a design goal.

## 6. Known problems (current, ordered)

1. ~~Nothing is on `main`~~ **Fixed**: the AI code is on `main` (`284d1fd`,
   recorded as PR #47) and `main` is at `cef4b43`. What remains is not code —
   it is that production has never had the flag on, so none of it has served a
   real request there.
2. ~~Feature flag is ineffective~~ **Fixed**: `ENABLE_TCDN_AI` defaults **off**,
gates the `/api/ai/v1` routes, and now also gates the startup `ai_*` schema
migration — a flag-off deployment no longer creates 17 AI tables
(`test_the_ai_schema_is_only_migrated_when_the_flag_is_on` records the
statements startup issues in both positions; break-tested).
3. **Production env trap**: `TCDN_AI_ENVIRONMENT` defaults to `development`
   under `APP_ENV=production`, allowing simulated attestation / fake payments.
4. ~~Disputed jobs freeze the hold forever~~ **Fixed** (H-1), and the dispute
   path is now a **review** path: a receipt that exceeds the hold is billed *at*
   the hold and flagged, a mismatched client ack flags the job without cancelling
   the charge, and the reservation is always settled or released — nothing is
   left open. Break-tested (`an over-hold receipt is capped at the hold and
   flagged`, `a worker receipt bills the job with no client ack`). The related
   hold-underestimation bug found with a real engine is also fixed (reservation
   headroom for chat-template tokens).
5. **OpenAI gateway covers chat completions only** — no tools, JSON mode,
   embeddings, or `n > 1` (Section C item 11).
6. **Verification is wired for gateway jobs only, and its sample is predictable.**
   A sampled gateway job is re-run on a different operator and compared; an SDK
   job cannot be (the coordinator has no plaintext) and is recorded as
   `not_dispatched_sdk_mode`. The bucket seed is `sha256(fixed salt + job_id)`, so
   a node can compute which of its jobs will be sampled, and the decision is
   taken at placement rather than after a commitment. Exact-hash comparison with
   two executions reports a disagreement as `inconclusive` and penalises nobody.
   Tolerance profiles are still placeholders.
7. **CI now covers the AI code remotely** — the Postgres/Redis job
   (`40184119060`) and the nightly engine job (`40184119132`) are green at
   `0360b10`; the caveat is that the *scheduled* run is red until O1 is done.
   Coverage below gate (84 % < 85 %). Ollama-served jobs carry no verification transcript
   (its logprobs have no token ids) — see `LIMITATIONS.md` §8.
8. Missing: host onboarding, payout issuance, legal drafts, alerting, and the
   hosted staging deployment. (The old "Redis-backed ephemeral state" clause is
   stale: `RedisNonceStore`, `RedisReplayCache` and `RedisRateLimiter` ship, and
   since V-12 a production deployment must use them or explicitly opt out of
   shared state — see §6.11.)
9. Docs overclaim: `RedactingFilter` does not exist; suspension is unreachable
   in the normal sample. The dead-code audit clause is **stale**: the audit runs
   clean (`[OK] No dead code found`, 0 findings, 2026-11-26). (The journey's
   PASS-on-404 probe is gone: it now asserts the real gateway with the official
   client.)
10. Junk in the tree: `backend/.coverage` (gitignored build artefact), frontend
    debug scripts.
11. ~~Ephemeral state falls back silently~~ **Fixed (V-12, 2026-11-26;
    hardened 2026-11-27)**: the nonce store, ticket replay cache, rate limiter and
    daily verification counter each used to fall back to per-process state
    without a word. A construction failure now logs at ERROR, and production
    refuses to boot without Redis unless
    `TCDN_AI_ALLOW_IN_PROCESS_STORES=true` is set (a real limiter, never a no-op,
    is used in that opted-in case). The rule binds only when `ENABLE_TCDN_AI` is
    on: a flag-off CDN is never refused a boot by an AI-only requirement, and the
    mount decision (`app/ai/mount.py`) reads the flag before it constructs any AI
    settings, logging an ERROR that names the setting to fix when a flag-on
    deployment is refused. The detailed posture (`ephemeral_state`,
    `redis_failures`) is **admin-only** at `GET /api/ai/v1/admin/stores`;
    `/api/ai/v1/status` keeps only what it exposed before V-12. Runtime Redis loss
    after a successful boot now fails closed with a stable code on every path —
    `ticket_store_unavailable`, `nonce_store_unavailable`,
    `rate_limit_unavailable` — with no fallback to a per-process dictionary, and
    recovery is automatic (no restart). **Residual:** an opted-in single-instance
    production deployment still has per-process replay protection; the ERROR log
    and the admin posture route make it visible but cannot make it safe across
    instances.

## 7. Next three actions

Dependency order from the 2026-11-26 audit. The first two items this list used to
carry — Redis-backed ephemeral state and “get the code onto `main`” — are done.

1. Apply the hosted staging blueprint (`render.staging.yaml`) and run
   `scripts/staging_bootstrap.py` + `scripts/staging_smoke.py` against it. Until
   that run exists, every production-shaped claim is local-host evidence only.
2. Checklist 3.4: outbound worker mode per `WORKER_NETWORKING.md`. Today a worker
   behind NAT registers, heartbeats, looks healthy and then fails every placement
   with `worker_unreachable` — a liveness lie the scheduler cannot see through.
3. Checklist 2.8: canonical token counting at the gateway (a real tokenizer per
   model, not `len(text)//4`), because billing authority currently rests on an
   estimate that favours the client.

## 8. Exact commands

All backend commands run from `backend/` unless stated.

```bash
# --- install ---
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -r requirements-dev.txt   # ruff + official openai client (tests)

# --- infrastructure (repo root) ---
docker compose -f deploy/tcdn-ai/docker-compose.dev.yml up -d postgres redis

# --- coordinator ---
ENABLE_TCDN_AI=true TCDN_AI_ENVIRONMENT=development \
TCDN_AI_API_KEY_PEPPER=dev-pepper-change-me TCDN_AI_PAYMENT_PROVIDER=fake \
DATABASE_URL=postgresql://tcdn:tcdn@127.0.0.1:5432/tcdn \
REDIS_URL=redis://127.0.0.1:6379/0 \
JWT_SECRET=this-is-a-32-char-secret-for-testing-only!! \
.venv/bin/python -m uvicorn app.main:app --port 8000

# --- full end-to-end (starts its own echo worker) ---
.venv/bin/python scripts/live_ai_journey.py \
  --base-url http://127.0.0.1:8000 \
  --database-url postgresql://tcdn:tcdn@127.0.0.1:5432/tcdn \
  --out ../docs/tcdn-ai/evidence/04-e2e/journey.json

# --- tests: whole suite, one invocation, both flag states ---
ENABLE_TCDN_AI=true .venv/bin/python -m pytest -q     # 925 passed, 11 skipped
ENABLE_TCDN_AI=false .venv/bin/python -m pytest -q    # 879 passed, 57 skipped
# AI-only subset (flag on):
ENABLE_TCDN_AI=true TEST_POSTGRES_URL=postgresql://tcdn:tcdn@127.0.0.1:5432/tcdn \
  .venv/bin/python -m pytest tests/test_ai_*.py tests/test_part3_coverage.py \
  tests/test_authorization_matrix.py -q

# --- lint / audits ---
.venv/bin/python -m ruff check app tests scripts
ENABLE_TCDN_AI=true .venv/bin/python scripts/break_tests.py   # 24/24 controls

# --- real engine (Ollama) — see DEV_SETUP.md §6 for the full bring-up ---
TCDN_AI_ENGINE_URL=http://127.0.0.1:11434 TCDN_AI_ENGINE_MODEL=qwen2.5:0.5b \
  .venv/bin/python -m pytest tests/test_ai_engine.py -q   # 4 passed with an engine
.venv/bin/python scripts/live_ai_journey.py --backend ollama \
  --engine-url http://127.0.0.1:11434 --model qwen2.5:0.5b \
  --email-stub-url http://127.0.0.1:8765 --email-out /tmp/tcdn-ai-emails.jsonl
# CI: .github/workflows/tcdn-ai-engine.yml (nightly + manual, not on push)

# --- OpenAI-compatible gateway (gateway mode) ---
ENABLE_TCDN_AI=true .venv/bin/python -m pytest tests/test_ai_openai_compat.py -q
# live check with the official JS client: see evidence/09-openai-gateway/README.md
.venv/bin/python scripts/sql_injection_audit.py
.venv/bin/python scripts/dead_code_audit.py          # passes: [OK] no dead code
.venv/bin/python scripts/secret_scan.sh --full       # via bash
bash scripts/secret_scan.sh --full
gitleaks git --no-banner --redact
.venv/bin/python -m pip_audit -r requirements.txt

# --- frontend ---
cd ../frontend && npm ci && npx tsc --noEmit && npm test && npm run build
```

Evidence from the handoff audit: `docs/tcdn-ai/evidence/08-handoff-audit/`
(`ruff.txt`, `ai-suite.txt`, `legacy-per-file.txt`, `full-suite-attempt.txt`,
`journey.txt`, `journey.json`).

## 9. Owner actions pending (not code — cannot be done from this repo)

The first one is currently the *cause* of a red scheduled run; the rest are
decisions or settings that no commit can make.

| # | Action | Why it blocks something | Where it lives |
|---|---|---|---|
| **O1** | **Refresh `E2E_ADMIN_TOKEN`** — create a non-revoked admin key in production and replace the repository secret | The four production probes (`*_audit_prod.sh`) verify a throwaway account through `POST /admin/users/{id}/verify`. The current key is rejected (`Invalid or revoked API key`). On `workflow_dispatch` the probes **skip** and say "not exercised"; on the **scheduled run on `main` they now FAIL** by design (`PROBE_STRICT_CREDENTIALS`, pinned by `tests/test_probe_strict_credentials.py`: 12 tests driving the real extracted `verify_account`/caller pair with a stubbed 401 — skip→exit 0, strict→`::error`+exit 2). So the daily job stays red until this is refreshed — that red is the truth, not a flake | GitHub → Settings → Secrets → Actions |
| **O2** | **Classify `frontend/torrentcdn-integration.html`** — commit it if it is a real artefact of the product, delete it if it was scratch work | It is deliberately **untracked and un-ignored** (checklist 1.6): it does not look like a build output, so it was left for the owner instead of guessed at. Until then it is neither shipped nor forgotten | working tree |
| **O3** | **Choose the API hostname and create its DNS** — one canonical host for the API (today `www.torrentcdn.store/v1` via the Vercel proxy → Render), plus the storage host `cdn.torrentcdn.store` (custom domain + `MINIO_PUBLIC_URL`) | `backend/app/ai/routes_openai.py` advertises `https://www.torrentcdn.store/v1` because that is the only origin that resolves; a dedicated `api.` host needs DNS (two records, `R2_MIGRATION_RUNBOOK.md` §DNS) before any doc can promise it. The domain guard in CI only allows origins that actually resolve, so this is a decision, not a code fix | DNS / Cloudflare |
| **O4** | **Enable branch protection on `main`** — require the five workflows (Tests & Security, full-stack Docker, backend-lint, engine, Dependency Audit), no force-push, no direct merges | Every gate in M1 only binds if a merge must pass it; `main` is currently unprotected, so the green runs at `0360b10` can be bypassed | GitHub → Settings → Branches |

## 10. Handoff checklist for the next session

1. Read `HANDOFF_AUDIT.md` (critical alerts and §5 matrix) and this file.
2. Confirm the working tree still contains the AI files; if not, stop — they
   were lost.
3. Re-run the AI suite and the live journey before trusting any status here.
4. Do not describe the system as OpenAI-compatible, production-ready, or
   confidential-tier capable until the audit's Phase B items are verified.

## 11. C10 close-out (2026-12-12)

C10 is finished at `08eed12` on `fix/tcdn-ai-phase-a` (PR #89, still DRAFT).
The one-page result is [C10_FINAL.md](C10_FINAL.md); the evidence is
[C10_REPORT.md](C10_REPORT.md) §5a–§5m.

* Measured: S-a 30 min (26,046 settled, 0 5xx, holds 0, duplicates 0, ledger
  PASS), S-b 10 min (7,525 settled), park recovery 14.3/6.5/25.2/7.9 s and S-b
  not recovered in 600 s, reserved floor 53.0 % vs 48.3 % coverage at 25 clients
  with an 11-owner pool, the 4 leftover holds released by the real sweep, full
  AI lane 1147 passed / 13 skipped / 0 failed, `ci_local` 27 passed / 2 failed /
  3 skipped, break_tests 32/32, fuzz 2 seeds 0 5xx, dark boot PASS.
* Not measured: S2–S5 standalone lanes (patches do not apply), the full flag-off
  AI suite at the tip, `ci_local`'s fullstack curl audit (port 9000 busy), and
  the four launch rows 4.4 / 6.1 / 5.5 / 7.1.
* No P1 status changed. Backlog and the two money/trust items are listed in
  C10_FINAL.md.


---

## C12 work in progress (2026-12-17, branch `fix/tcdn-ai-phase-a`)

Tip after this work: see git log in `.worktrees/c12`; PR #89 remains **DRAFT**
and is not merged. Product fixes: Z1b park-reservation release + orphan-hold
sweep + pull-start ack retry, Z2b bounded wait for late abort-path gateway
measurement. Z3 dispatch-delay `unknown job` is test-side (scheduled canary in
shared DB swept to `dispatch_failed`); Z4 injection proof and Z5/Z6/Z7 results
are recorded under `docs/tcdn-ai/evidence/c12/` and `C10_PROGRESS.md`.
CI is **not green**: GitHub runners cannot pull Docker Hub images
(`redis:7.4.2-alpine`, `python:3.11.9-slim`; 429 token failures). Proposal to
pin digests and mirror to GHCR is in `evidence/c12/Z5-audits.md`; not applied.
