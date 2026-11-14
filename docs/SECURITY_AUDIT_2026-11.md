# Security audit — November 2026 (Tier 5 line-by-line pass)

Branch: `fix/audit-pass-2` (draft PR, not merged, not pushed to `main`).

This file records what was actually read line by line, what was found, and what
was **not** reviewed. Nothing here claims the platform is secure or
production-ready. Absence of a finding means "not looked at yet" unless the file
is listed under *Files reviewed*.

The earlier, broader assessment is `docs/security/ASSESSMENT.md` (findings
V-01…V-14). This document is the follow-up: per-file review plus the status of
each finding after the fixes on this branch.

## What "reviewed" means here

- **Line by line** — every line of the file was read in this pass, and the
  listed findings are the result.
- **Ranges** — only the listed line ranges were read (usually the code the fix
  touches). Anything outside them is unreviewed, not "clean".
- **Not reviewed** — no claim is made at all.

## Findings

| ID | Location | Impact | Fix status |
| --- | --- | --- | --- |
| A-01 | `backend/app/routes/upload.py:1184` (old `_PRIVATE_IP_NETS`) | Import-by-URL could reach loopback and cloud metadata through 6to4 (`2002:7f00:1::`), NAT64 (`64:ff9b::7f00:1`) and Teredo, because the guard only listed plain IPv4/IPv6 ranges and never unwrapped the embedded IPv4. Server-side request forgery from an authenticated account. | **Fixed** in `ddf4305`. One classifier (`app/ai/ssrf.py`), shared with the AI fetch path, unwraps IPv4-mapped/NAT64/6to4/Teredo; transitional prefixes are refused wholesale. Test: `tests/test_import_ssrf_embedded.py`. |
| A-02 | `backend/app/routes/upload.py` `_download_import_url` | One authenticated account could start unlimited concurrent imports (each a server-side fetch plus a full media pipeline), occupying every worker. | **Fixed** in `ddf4305`: two concurrent imports per account, `429` beyond that. Test: `tests/test_import_ssrf_embedded.py::TestImportConcurrency`. |
| A-03 | `backend/app/routes/upload.py:782` (`_insert_upload_record`) | The monthly plan cap was checked by a read and then the usage row was incremented by a separate statement, in no transaction. Two concurrent finalizes could both pass the check and both be accounted, overshooting the plan. | **Fixed** in `983c711`: conditional upsert (`WHERE total + new <= limit RETURNING`) inside the same transaction as the upload row. Test: `tests/test_usage_limit_atomic.py`. |
| A-04 | `backend/app/routes/admin.py:42` (`require_admin`) | Any admin's long-lived `tcdn_` API key carried full admin authority on every CDN admin route (stats, user lookup, plan change, admin promotion, user deletion), not just the reads. | **Fixed** in `a427120`: the API-key-capable dependency is deleted; every admin route uses `require_admin_jwt`. Test: `tests/test_admin_jwt_only.py::test_every_admin_route_is_jwt_only`. |
| A-05 | `backend/app/routes/live_internal.py:134` | MediaMTX hook secret compared with `==`, which returns at the first differing byte — a timing oracle on a shared secret. | **Fixed** in `0dca920`: `hmac.compare_digest`. Test: `tests/test_hook_secret.py`. |
| A-06 | `backend/app/routes/live_internal.py:133`, `docker-compose.yml:78` | The hook secret travels as `?secret=` and uvicorn's access log prints the request target, so the shared secret is written to the log file. | **Mitigated**, not eliminated, in `0dca920`. MediaMTX 1.11 cannot send custom headers, so the query form must keep working or ingest goes down. An access-log filter redacts `secret`/`token`/`key`/`api_key`. Residual: the value is still in the URL itself (proxy logs, traces outside this app). |
| A-07 | `backend/app/config.py:290-330` | Production misconfigurations were logged as errors and the process started anyway: `ADMIN_SETUP_ENABLED` without a token (open self-promotion via `POST /auth/setup`), `APP_URL` on localhost, `APP_URL` with no usable scheme/host. | **Fixed** in `a45e5f1` for those three (refuses to boot, all violations listed at once). Tests: `tests/test_security.py::TestFailClosedConfig`, `::TestProductionAppUrlGuard`. |
| A-08 | `.github/workflows/*.yml` | Every action was referenced by mutable tag (`actions/checkout@v7`); repointing the tag runs attacker code with this repository's token. | **Fixed** in `34a4a77`: all 42 references pinned to 40-character SHAs with the version kept as a comment. Test: `tests/test_workflow_pinning.py`. |
| A-09 | `backend/app/config.py:293` | `MINIO_SECRET_KEY` default `minioadmin` in production is a warning only. | **Open**. Cannot be a hard failure as written: the staging blueprint legitimately runs without object storage and the `minio_endpoint` default cannot distinguish "unused" from "misconfigured". Needs an explicit storage-enabled flag first. |
| A-10 | `backend/app/config.py:320` | `TRUSTED_PROXIES` unset in production is a warning only: per-IP rate limits then trust the first `X-Forwarded-For` entry from any peer. | **Open** by deliberate choice — see A-09 reasoning (staging sets no proxies). Direct connections to the `onrender.com` origin can still forge the header. |
| A-11 | `backend/app/routes/live_internal.py:395` (`/not-ready`), `:212` (auth hook) | In development (`APP_ENV` not `production`) with `MEDIAMTX_HOOK_SECRET` unset, the hooks are unauthenticated by design. | **Accepted risk, documented.** Network isolation is the control. `production` fails closed with `503`. |

## Files reviewed

### Line by line

| File | Result |
| --- | --- |
| `backend/app/ai/ssrf.py` | A-01. `validate_url` + pinned-address revalidation unchanged; classifier extracted and widened. |
| `backend/app/routes/live_internal.py` (1-180, 200-240, 290-460) | A-05, A-06, A-11. Slug parsing is anchored (`re.fullmatch`), stream keys compared with `hmac.compare_digest`, `_reject_public` 404s Vercel-proxied requests. |
| `backend/app/log_redaction.py` (new) | A-06 mitigation. |
| `.github/workflows/*.yml` | A-08. |
| `backend/tests/test_import_ssrf_embedded.py`, `test_usage_limit_atomic.py`, `test_hook_secret.py`, `test_workflow_pinning.py` (new) | Regression tests for A-01/A-02, A-03, A-05/A-06, A-08. |

### Ranges only

| File | Ranges read | Result |
| --- | --- | --- |
| `backend/app/routes/upload.py` | 578-650 (`_check_usage_limit`, rate limits), 777-860 (`_insert_upload_record`), 1184-1430 (import-by-URL), 1500-1600, 1780-1820, 1900-1930, 2000-2060 | A-01, A-02, A-03. Idempotency resolution via the partial unique index is intact; rate limit is consumed after dedup. |
| `backend/app/config.py` | 255-420 | A-07, A-09, A-10. Staging live-key gate unchanged. |
| `backend/app/routes/admin.py` | 1-60, plus every `Depends(...)` line via grep | A-04. |
| `backend/app/main.py` | middleware order block, `MaxBodySizeMiddleware`, lifespan | Body-size counter and plan sweep from earlier items; redaction filter installed at import and again on startup. |

### Not reviewed (NOT DONE)

These were not read line by line in this pass. No finding is claimed, positive
or negative:

`backend/app/routes/auth.py`, `routes/files.py` (outside `access_share_link`),
`routes/live.py`, `routes/analytics.py`, `routes/payouts.py` (outside the
write-ahead path), `routes/billing.py` (outside the plan-ending handlers),
`routes/notifications.py`, `routes/csp.py`, `app/auth.py`, `app/security.py`,
`app/mfa.py`, `app/email_service.py`, `app/malware_scan.py`, `app/live_state.py`,
`app/live_p2p.py`, `app/mediamtx.py`, `app/torrent_builder.py`,
`app/pinned_http.py`, `app/database.py`, `app/models.py`, `app/live_models.py`,
`app/ai/store.py`, `app/ai/service.py`, `app/ai/gateway.py`,
`app/ai/routes.py`, `app/ai/routes_console.py`, `app/ai/routes_openai.py`,
`app/ai/payments.py`, `app/ai/ledger.py`, `app/ai/verification2.py`,
`app/ai/worker.py`, `app/ai/shards.py`, `app/ai/keyring.py`,
`app/ai/crypto.py`, `app/ai/tickets.py`, `app/ai/redis_cache.py`,
`app/ai/attestation.py`, `app/ai/signup_policy.py`, `app/ai/config.py`.

Frontend (`frontend/`), `deploy/`, and `docker-compose.yml` were not reviewed
line by line either — only the lines quoted in findings above.

## Residual risk (honest list)

1. **A-06 is not fixed.** The shared hook secret still appears in a query
   string; the redaction covers this application's access log, not proxies,
   traces or upstream aggregators.
2. **A-04 changes behaviour.** Admin reads previously accepted a `tcdn_` API
   key; any script or integration using one for admin work now gets 401. This is
   the intended fix but is a breaking change for such clients.
3. **A-03 assumes the Postgres upsert runs as written.** The test asserts the
   statement and the rollback path against a fake connection; it does not prove
   the SQL against a real Postgres (the postgres suite is deselected locally).
4. **A-01's classifier is shared, not proven.** The AI fetch path and the import
   path now call the same function, but name resolution, DNS rebinding and
   redirects are still separate code paths (the import path re-validates each
   hop; the AI path pins the resolved address).
5. **No dynamic testing.** Everything above is static review plus unit tests.
   Nothing here was exercised against a running deployment, and no request was
   sent to a live Paystack, storage or mail provider.
6. **Several requested items are not in this branch.** The report accompanying
   this document lists each one with its status.
