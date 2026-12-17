# Multi-model readiness audit (C12/A1-A4), report only

Scope: the tree at the C12 commit (`fix/tcdn-ai-phase-a`, PR #89). No code
changed by this audit. Everything is a file:line fact from the tree, or a
number from a tool output; "unknown" is written where it is not known.

## A1. Qwen-specific and single-model points in the tree

| area | file:line | what is single-model today | what must generalize |
| --- | --- | --- | --- |
| chat template registry | `backend/app/ai/chat_templates.py:92` | `CHAT_TEMPLATE_SOURCES = {"qwen2.5-chatml": QWEN2_5_CHATML}` — one template id in code | a registry keyed by template id whose source is the model's own `chat_template` (from its `tokenizer_config.json`), pinned by `chat_template_sha256` in the profile |
| Qwen template text | `chat_templates.py:36` (`QWEN2_5_CHATML`), `:30` (`QWEN_DEFAULT_SYSTEM_PROMPT`) | the renderer is a Python re-implementation of Qwen2.5's Jinja template (`render_qwen_chatml`, `:192`) with Qwen's default system prompt | render from the profile's template text (or a verified per-family renderer) and the model's own default system prompt; refuse unknown ids (`unknown_chat_template`, `:105`, `:235`) |
| render dispatch | `chat_templates.py:225` `RENDERERS`, `:228` `render_chat` | `RENDERERS = {"qwen2.5-chatml": render_qwen_chatml}` | renderer per template family; tool-call / name / function keys already refused (`:103`) but the refusal rules are Qwen-shaped |
| tokenizer profile shape | `tokenizer_profiles.py:64-72` (`_PROFILE_FIELDS`), `:79` `TokenProfile`, `:120` `verify_profile_document`, `:186` `fetch_profile_document`, `:237` `ProfileRegistry`, `:283` `select_profile` | shape is generic (model_id, manifest_hash, tokenizer_id/sha256, chat_template_id/sha256, max_context); the only qwen-specific part is the template id it must name | accept any registered `chat_template_id`; fetch per model; decide the unknown-profile policy per model (`TCDN_AI_GATEWAY_UNKNOWN_TOKENIZER`) |
| canonical counting | `tokenizer_count.py:43` `_import_tokenizers`, `:63` `TokenizerArtifactStore`, `:171` `load`, `:226` `TokenCounter`, `:314` `count_text`, `:323` `count_prompt` | generic: loads the `tokenizer.json` named by the profile's sha256 through the `tokenizers` library; only the comment at `:57` and the note at `:333` (Qwen NFC normalizer) are Qwen-specific | works for any profile whose tokenizer file is a `tokenizers` JSON; confirm each family's tokenizer file is loadable and its normalizer/decoding is compatible; keep the 64 MiB cap |
| worker backends | `worker.py:79` `InferenceBackend` protocol, `:104` `EchoBackend` (dev stub, `output_tokens = chars // 4` at `:558`), `:162` `_HttpBackend`, `:176` `OllamaBackend` (POST `/api/chat`), `:240` `VLLMBackend` (POST `/v1/chat/completions`) | already multi-engine by name; both HTTP backends send `messages` as-is and let the engine apply its own template; the token estimate `max(1, output_chars // 4)` (`:558`) is a single heuristic fallback | no change needed for the backends; the fallback estimate is only a fallback when the engine reports no usage; the model id passed to the engine is the OpenAI-facing model name, which must map to the engine's model tag |
| tokenizer shadow | `config.py:190-214` (`tokenizer_shadow_enabled`, unknown-profile policy), `gateway.py:482` `_measure_prompt`, `:550-551` `_record_shadow_prompt`, `:1207-1209` `_record_shadow_output`, `:1322` shadow counting section, `:1372` `profile.chat_template_id` | shadow counting compares the profile count with the receipt count; the profile/template pair is Qwen-only in practice | run shadow counting per profile; expect a different tokenizer normalization per family; keep `refuse` policy for unprofiled models |
| pricing | `pricing.py:58` `ModelPrice`, `:102` `PriceTable`, `:128` `quote`; `service.py:572` `_price_table` | generic: rows per `model_id` with `effective_from`, configured per model; nothing Qwen-specific in code | no code change; per-model price rows and `license_note` (`service.py:561`) must be filled for every new family |
| scheduler model matching | `scheduler.py:25` (`models: frozenset[str]`), `:115-116` (`if req.model not in node.models: return "model_not_loaded"`) | matches the declared model name string only; no manifest/hash/architecture match | match on (model_id, manifest_hash) or at least reject a worker whose declared manifest differs from the model registry; consider quantization/dtype compatibility |
| registry / manifest shapes | `models.py:154-188` (`WorkerRegistrationPayload.models`, `:159` list of names), `service.py:546-570` `list_models` (`ModelInfo`: model_id, name, format, manifest_hash, size_bytes, required_vram_gb, license_note, ...) | generic per-model record with `format`, `manifest_hash`, `required_vram_gb`, `license_note`; no tokenizer/profile field in the model record itself (the profile lives separately) | add tokenizer profile reference (id/sha256) and template id to the model registry view; `format` already allows other weight formats |
| `/v1/models` | `routes_openai.py:148-154` `list_models`, body built by `model_list_body(service.list_models())` | returns the ModelInfo list for all registered models; no model-family-specific logic | expose the profile/sha and template id per model if clients need it |
| receipts | `receipts.py:41` (`manifest_hash`), `:111` (`receipt.manifest_hash != job.manifest_hash` refused); `worker.py:608` (receipt `manifest_hash = config.models[request["model"]]`) | manifest hash is a 64-hex string per model, already per-model; no tokenizer or template hash in the receipt | add tokenizer/profile hash to receipt and ticket if the canonical count must be proven on the wire |
| canaries / verification | `canary_bank.py:8-30` (schema; example `"model_id": "qwen2.5:0.5b"` at `:20`), `canaries.py` (`generate_parametric_probes`), `verification.py` / `verification2.py:237` (`engine: e.g. "vllm", "ollama"`), `service.py:3270` `_claim_is_live` (verification/canary claim classes) | bank/probe logic is model-agnostic; the private bank file is per `model_id`; verification compares transcripts/sha, not model identity | one bank per model family (prompts + accepted output hashes from two trusted engines); re-run probe generation per model; verification receipts already name engine/version/dtype/quantization (`worker.py:575+`) |
| scripts | `scripts/staging_bootstrap.py:97,103,176` (default model `qwen2.5:0.5b`, name "Qwen2.5 0.5B (staging)", license note "Apache-2.0 (Qwen2.5)"); `canary_register.py:26`; `tokenizer_shadow_corpus.py:27,259` (`chat_template_id="qwen2.5-chatml"`); `live_ai_journey.py:38,300`; `worker.env.example:17` (`TCDN_AI_WORKER_MODELS=qwen2.5-0.5b-instruct=aaaa...`); `determinism_probe.py:270` (default `qwen2.5:0.5b`) | default arguments and the example env all name Qwen2.5:0.5b; `tokenizer_shadow_corpus.py:259` hard-codes the template id | parameterize defaults per family; scripts take `--model`, `--chat-template-id`; env example becomes generic |
| tests / fixtures | `tests/fixtures/tokenizer_goldens/qwen2_5_chatml.json` (one golden vector set, `"chat_template_id": "qwen2.5-chatml"`); `tests/test_ai_chat_templates.py`, `test_ai_tokenizer_profiles.py`, `test_ai_tokenizer_count.py`, `test_ai_tokenizer_shadow.py`, `test_ai_engine.py`, `test_ai_canary_scan.py`, `test_ai_worker_launcher.py`, `test_ai_pull_openai_client.py`, `test_ai_pull_real_app.py`, `test_ai_service.py` name Qwen models or the one template id | one family's goldens | add golden renderer vectors per family (from the real template), profile fixtures per tokenizer, and a test that a second family is refused until its profile exists |
| docs / model naming | `README`/`docs/tcdn-ai/*` mention Qwen2.5:0.5b as the reference model (not audited line by line here) | reference model | list supported families and their license/notice obligations |

Summary: the profile/tokenizer/receipt/pricing/scheduler layers are already
per-model data. The single-model core is the **chat template layer**
(`chat_templates.py`: one hard-coded Qwen2.5 ChatML template and renderer)
and the **scripts/fixtures defaulting to Qwen2.5:0.5b** (`chat_template_id`
`qwen2.5-chatml` hard-coded in `tokenizer_shadow_corpus.py:259`). The
manifest/tokenizer-profile link in the model registry is also missing.

## A2. How a worker declares models, what the heartbeat reports, and whether the coordinator verifies it

**Declaration.** `TCDN_AI_WORKER_MODELS="model_id=manifest_sha256,..."` is
parsed by `backend/scripts/ai_worker.py:78-88` (`_parse_models`): split on
`=`, hash must be 64 lowercase hex, at least one model. The mapping
`model_id -> manifest_hash` becomes `WorkerConfig.models`
(`worker.py:366`). The **registration** payload carries only the model
**names**: `WorkerRegistrationPayload.models: list[str]` (`models.py:159`,
max 64, unique, `_validate_model_name`), plus `gpu_model`, `vram_gb`,
`region`, `price_micro_per_mtok`, `confidentiality`, `software_version`,
`endpoint`, `transport` (`models.py:154-174`). The manifest hashes are **not**
registered anywhere.

**Heartbeat.** `HeartbeatPayload` (`models.py:190-197`): signed
`{node_id, free_vram_gb, loaded_models (list[str]), queue_depth,
relay_reachable, sent_at}` (`worker.py:688` sends `models: sorted(agent.config.models)`).
The coordinator's `heartbeat()` (`service.py:3192-3217`) verifies the
signature and calls `update_node_heartbeat(node_id, load=queue_depth/max_worker_concurrency, healthy=True, at=now, endpoint="")` —
it **ignores `loaded_models` and `free_vram_gb`**, and `relay_reachable` is
accepted for compatibility and ignored ("health is derived by the coordinator
from heartbeat age", `service.py:3205-3208`).

**Verification of what the worker serves.**
* Scheduling: `scheduler._candidate` checks `req.model in node.models`
  (`scheduler.py:115-116`, reason `model_not_loaded`) — a string match against
  the declared names. No manifest, architecture, quantization or tokenizer
  match, and `node.models` is the registration list (heartbeat
  `loaded_models` is not read).
* Tickets: the job's `manifest_hash` (from the registered `ModelRecord`,
  `service.py:872`) is placed in the ticket and the job; the worker checks
  only `ticket.model in self.config.models` (`worker.py:505`) and stamps its
  own `config.models[model]` hash into the receipt (`worker.py:608`); the
  coordinator refuses a receipt whose hash differs from `job.manifest_hash`
  (`receipts.py:111`). So the coordinator checks that the **receipt's**
  claimed hash equals the job's, but never checks that the worker's engine
  actually serves that manifest: the hash is self-declared in the worker env
  and an operator could set any 64-hex value.
* Canaries and verification samples: the only behavioural check — outputs are
  compared with accepted hashes (canary) or transcripts re-run on a verifier
  (verification), and the worker's engine/version/dtype/quantization are
  recorded (`worker.py` verification receipt build; `verification2.py:237`).
  A worker serving a different model would fail those comparisons rather than
  be rejected at registration/claim.

So: **the coordinator trusts the declared model name string and the
worker-supplied manifest hash; there is no proof at registration, heartbeat or
claim that a worker serves what it claims.** What exists: receipt hash
equality with the job's registered manifest, plus random canary/verification
output checks.

## A3. Licensing facts per candidate family (model cards / license files)

Read from the vendors' licence files and model cards linked below. "Gated"
means the Hugging Face repository requires an access request/agreement
before download (so an anonymous registration fetch cannot work).

| family (example checkpoints) | license per card | tokenizer redistributable | gated on HF | consequences for fetching tokenizer artifacts at registration |
| --- | --- | --- | --- | --- |
| **Qwen2.5** (0.5B/1.5B/7B/14B/32B) | Apache-2.0 | yes (same repo/licence, keep LICENSE/NOTICE) | no | anonymous HTTPS fetch works (already the current path). |
| Qwen2.5-3B | Qwen Research License: **non-commercial only** ("FOR NON-COMMERCIAL PURPOSES ONLY"; commercial use needs a licence from Alibaba) | same terms as the model | no | do not register in production; the card's license differs from the rest of the family. |
| Qwen2.5-72B | Qwen License (commercial allowed, request a licence above 100M MAU; notice text required) | same terms | no | fetch works; the notice must be carried; not a default candidate. |
| **Llama 3.x** (3.1/3.2/3.3) | Llama 3.x Community License (custom; commercial use allowed under the Acceptable Use Policy; above 700M MAU must request a licence from Meta; "Built with Llama" display, derivative names start with "Llama", agreement copy + Notice) | yes, as "Llama Materials" with the agreement copy and notices | **yes** (Meta access request via HF) | anonymous fetch fails; the owner must supply the tokenizer files (or an approved HF token, which is a secret) and carry the notices; redistribution is conditional. |
| **Mistral** (Mistral 7B, Ministral, Small 3.x/4) | Apache-2.0 for most open models; some newer models (Medium 3.5, Devstral 2) use a modified MIT with a US$20M/month revenue bar | yes for Apache ones (keep licence) | no for the open repos | anonymous fetch works for Apache-licensed checkpoints; check the per-card licence first because Mistral carries several licences. |
| **Gemma** (Gemma 3 and earlier) | Gemma Terms of Use (custom; no user cap; Prohibited Use Policy restrictions must pass downstream; copy of terms + Notice; Google may restrict use) | yes under Gemma Terms (with the terms and restrictions passed on) | **yes** (Google agreement on HF) | anonymous fetch fails; terms must be copied and the use restrictions made enforceable on downstream users; not a simple "fetch by URL" family. Gemma 4 (2026) cards list Apache-2.0 per Google's announcement, but the earlier family is under the Gemma Terms. |
| **Phi** (Phi-3.x, Phi-4) | MIT (`microsoft/phi-4` card: License MIT) | yes (MIT notice) | not gated (public repos; unknown for any individual checkpoint not checked) | anonymous fetch works; smallest compliance burden alongside Qwen Apache-2.0 and Mistral Apache-2.0. |
| **DeepSeek-R1 distills** (Distill-Qwen-1.5B/7B/14B/32B; Distill-Llama-8B/70B) | main R1 repo MIT; each distill card lists MIT but the base licence also applies: Qwen2.5-Math (Apache-2.0) for the Qwen distills, Llama 3.1-8B / Llama 3.3-70B-Instruct Community Licence for the Llama distills | the distill cards say the tokenizer is slightly modified, so fetch the distill repo's own tokenizer files; redistribution inherits the base notices | the DeepSeek distill repos are public; the Llama-base condition flows into the Llama Community Licence (gated base repo, but the distill repo is not gated — **unknown** whether Meta treats the Llama distill download as needing the Llama agreement; the card states the base licence applies) | fetch works for the Qwen distills (Apache path); the Llama distills carry Llama terms and notices; do not assume MIT alone. |
| **Embedding family: Nomic Embed text** (`nomic-embed-text-v1.5`, and v1) | Apache-2.0 (weights, code, data) | yes (Apache; tokenizer files in the repo) | no | anonymous fetch works; runs through Ollama (`nomic-embed-text`); caution: some other nomic models inherit the Qwen2.5-VL **non-commercial** research licence (e.g. `nomic-embed-multimodal-3b`, `colnomic-embed-multimodal-3b`) — pick the text v1.5 line. |

Sources: Qwen2.5 blog/table and HF LICENSE files (Qwen Research License for
3B, Qwen License for 72B); Llama 3.1 Community License
(llama.com/llama3_1/license); Mistral Help Center licence page; Gemma Terms
of Use / Gemma 4 Apache-2.0 announcement; `microsoft/phi-4` model card (MIT);
DeepSeek-R1 README §7 License and the distill cards; `nomic-ai/nomic-embed-text-v1.5`
card (Apache-2.0) and the multimodal licence note. Each entry is what the
card states; where a card is silent (e.g. gating of a specific port) the row
says "unknown".

## A4. What can run on this machine through Ollama

Measured on the C12 host (Linux, no discrete GPU):

* `nvidia-smi`: not found → **no GPU / no VRAM**; the Intel i7-10610U
  (8 logical CPUs, 1.80 GHz) runs inference on the CPU.
* RAM: 15,338 MB total, 9,331 MB used, ~6,006 MB available at the time of
  the check (c10-pg, c10-redis and test processes were running).
* Disk: 20 GB free on `/` (96 % used).
* Ollama: `/usr/local/bin/ollama`, server running as user `ollama`
  (`ollama serve`, PID 1173). `ollama list` at the audit time:
  * `qwen2.5:0.5b` (397 MB) -- local weights;
  * `R4C3R/qwen2.5-coder-3b-heretic:latest` (6.2 GB) -- a third-party
    quantised Qwen2.5-Coder 3B derivative (license of the derivative not
    checked here; note the upstream Qwen2.5-3B base is under the
    non-commercial Qwen Research License, so this tag is **not** a candidate
    for the product);
  * `gemma4:31b-cloud` -- a cloud-routed tag, no local weights (`-` size),
    so it does not run on this machine locally.
  `ps` of the Ollama API shows `qwen2.5:0.5b` loaded with `size_vram = 0`
  and `size = 484,221,909` bytes: CPU only, no VRAM. (The daemon's model
  directory is under the `ollama` user; `/home/yatich/.ollama/models` shows
  380 MB, so the server user's store was not inspected directly.)
* Measured tokens/sec for `qwen2.5:0.5b` on this machine (three
  `/api/generate` calls, `num_predict=64`, prompt "Write two short sentences
  about the ocean.", `eval_count` and `eval_duration` from the response):
  run 1: 30 tokens in 0.69 s -> **43.5 tok/s** (load 0.81 s); run 2: 16
  tokens in 0.35 s -> **45.1 tok/s**; run 3: 29 tokens in 0.66 s -> **43.8
  tok/s**. That is ~44 tok/s for a 0.5B model on the CPU with the machine
  otherwise idle (c10-pg and c10-redis still running). Prompt-eval and
  load timings are not included in that rate.

Realistic M10 scope on this host: one small CPU-only model (Qwen2.5 0.5B/
1.5B class, or a small Phi/Mistral) and one worker process, enough for
multi-model correctness/protocol work (registration, tokens, receipts,
canaries, cross-family replay); the largest local weight already pulled is a
6.2 GB 3B coder derivative (not a product candidate) and larger models
(7B+) are not realistic on a CPU-only 15 GB box. The embedding candidate
(`nomic-embed-text`) is not pulled yet; it is small and fits the same CPU
budget, but its tokens/sec was not measured.
