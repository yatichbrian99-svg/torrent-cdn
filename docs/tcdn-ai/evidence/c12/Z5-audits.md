# C12/Z5 — audits that did not run, Docker Hub CI failure, and proposals

## Port owners (name only; nothing killed)

`ss -ltnp` on the host shows no listener on `127.0.0.1:5432` or `127.0.0.1:6379`
(host ports free; the containers `c10-pg`/`c10-redis` publish 55432/56379). Port
`127.0.0.1:9000` is owned by the Docker-published container `posta-posta-1`
(127.0.0.1:9000->9000). No foreign process was stopped.

## fullstack-audit on alternate ports

* Override file used (outside the repository):
  `/home/yatich/c12-evidence/compose-alt.yml` maps host ports
  postgres 55433->5432, redis 56380->6379, minio 59000->9000 / 59001->9001,
  backend 18000->8000; `docker-compose.yml` was not edited.
* Command: `CI_LOCAL_COMPOSE_ARGS='-f docker-compose.yml -f /home/yatich/c12-evidence/compose-alt.yml -p c12-audit' CI_LOCAL_API_PORT=18000 bash scripts/ci_local.sh --job fullstack-audit`
* Result: **PASS** — `36 [OK] 0 [FAIL]`, 91 s, `FULLSTACK_EXIT=0`
  (`/home/yatich/c12-evidence/fullstack-alt.log`). Postgres/Redis/MinIO/backend
  came up on 55433/56380/59000-1/18000 with the `!override` compose override;
  the original `:9000` owner was untouched.

## semgrep and trivy (installed without sudo in ~/.local/bin)

* `~/.local/bin/semgrep` 1.182.1 (venv at `~/.local/share/semgrep-venv`).
  CI command from `.github/workflows/security.yml` sast:
  `semgrep scan --config p/python --config p/secrets --severity ERROR --error --sarif --output semgrep.sarif app scripts tcdn_ai_sdk`
  from `backend`.
  Result: **exit 0, Findings: 0 (0 blocking)**; log `/home/yatich/c12-evidence/semgrep.log`,
  SARIF `/home/yatich/c12-evidence/semgrep.sarif`.
* `~/.local/bin/trivy` 0.77.0. CI command from `.github/workflows/ci-fullstack.yml`
  container-scan: build `tcdn-backend:ci` from `backend`, then
  `trivy image --scanners vuln --severity CRITICAL,HIGH --ignore-unfixed --ignorefile backend/.trivyignore --format table --exit-code 1 tcdn-backend:ci`.
  Result: built `tcdn-backend:ci` (`sha256:db25fbeb...`, build exit 0) and scanned:
  **exit 1** — 25 HIGH, 0 CRITICAL vulnerabilities, all in the Debian 12 OS
  packages of `python:3.11.9-slim` (libtiff6, libuuid1, util-linux, login/passwd,
  mount, libzstd1, zlib1g, etc.); 0 vulnerabilities in Python packages.
  Log `/home/yatich/c12-evidence/trivy.log`. This would fail the CI
  `container-scan` once Docker Hub pulls succeed; base image rebuild/upgrade or
  `.trivyignore` triage is an owner decision (not changed here).

## Docker Hub CI failure — proposed fix, NOT applied

GitHub Actions runners fail before tests with:
`failed to authorize: failed to fetch oauth token: unexpected status from POST request to https://auth.docker.io/token: 429 Too Many Requests: too many failed login attempts for username or IP address`
(pulling `redis:7.4.2-alpine` in 3 redis-policy tests; `python:3.11.9-slim` in image builds).
This is an external runner/IP limit, not a repository failure; CI is **not green**.

Images and references (all Docker Hub unless noted):

| image | referenced at | used by |
| --- | --- | --- |
| `postgres:16.4-alpine` | `docker-compose.yml:3` | CI fullstack/ai-store service, local dev |
| `redis:7.4.2-alpine` | `docker-compose.yml:21`, `.github/workflows/tcdn-ai-engine.yml:71`, `backend/tests/test_ai_pull_redis_policy.py:234`, `backend/scripts/redis_budget_probe.py:50` | pull redis policy tests, engine workflow, compose |
| `pgsty/silo:RELEASE.2026-09-16T00-00-00Z` | `docker-compose.yml:40` | fullstack-audit minio service |
| `python:3.11.9-slim` | `backend/Dockerfile:4` | backend image build (`tests`, `container-scan`, `ai-store`, `fullstack-audit`, ZAP) |
| `node:20.18.0-alpine` | `frontend/Dockerfile:2` | frontend image build |
| `busybox:1.36.1-musl` | `deploy/mediamtx/Dockerfile:10` | mediamtx edge build |
| `bluenviron/mediamtx:1.11.3` | `deploy/mediamtx/Dockerfile:12` | mediamtx edge build |
| `caddy:2.8.4-alpine` | `docker-compose.yml:214` | dev edge stack |
| `alpine:3.20` | `docker-compose.yml:112` | dev edge ddns profile |
| `zaproxy/zap-stable` | `.github/workflows/dast-zap.yml:197` (`docker pull`) | ZAP job |

Proposal (owner approval required before any change):
1. **Pin every image above by digest** (`@sha256:...`) in the listed files (and
   `postgres:16.4-alpine`/`redis:7.4.2-alpine` in `.github/workflows/tcdn-ai-engine.yml`
   services, `pgsty/silo`, `python`, `node`, `busybox`, `bluenviron/mediamtx`,
   `caddy`, `alpine`, `zaproxy`). Digest pins make the exact bytes reproducible
   but do not by themselves remove Docker Hub token dependency.
2. **Mirror the same digests to GHCR** (`ghcr.io/yatichbrian99-svg/...`) or a
   registry pull-through cache; update the references above to GHCR. This
   removes the anonymous Docker Hub 429 from GitHub-hosted runners. Keep
   `docker-compose.yml` unchanged for this C12 task until approved.
3. Re-run `.github/workflows` jobs (`tests`, `ZAP`, `ai-store`, `container-scan`,
   `fullstack-audit`) after the mirror/pin change; until then record CI as
   externally blocked, not green.

## CI re-watch on tip

(pending; to be filled from `gh pr checks 89` after the C12 pushes)
