#!/usr/bin/env bash
# Run the CI jobs that fire on a pull request to main, on this machine.
#
# Why this exists: several failures on PR #89 were only ever caught by GitHub,
# because the gates live in seven workflow files that nobody re-reads. This
# script is a transcription of them — one function per job, one line per step,
# in the same order, with the same commands and the same environment — so the
# answer to "would CI pass?" is a local run rather than a push.
#
# It is a transcription, not an import: if a workflow changes, this file must be
# changed with it. Each job below names the workflow and the job id it mirrors so
# the diff is easy to review.
#
# Jobs mirrored (the ones with a `pull_request` trigger):
#   .github/workflows/backend-lint.yml   ruff, ai-types
#   .github/workflows/security.yml       secret-scan, frontend-checks, tests,
#                                        static-audit, sast, fuzz,
#                                        storage-publicity
#   .github/workflows/ci-fullstack.yml   fullstack-audit, container-scan,
#                                        ai-store
#   .github/workflows/dependency-audit.yml  dependency-audit
#   .github/workflows/dast-zap.yml       zap          (opt-in: --with-zap)
#
# NOT mirrored, and why:
#   .github/workflows/ci-e2e.yml         p2p-e2e has no pull_request trigger
#                                        (push to main + nightly), and it drives
#                                        a live production deployment.
#   security.yml api-key-live/dedup-live/import-live/upload-live
#                                        schedule/dispatch only: they write to
#                                        production.
#   tcdn-ai-engine.yml                   scheduled only, needs Ollama.
#
# Anything a step cannot do here (no binary, no network) is reported as SKIP
# with the reason, never as a pass.
#
# Usage:
#   scripts/ci_local.sh               # every job that can run offline
#   scripts/ci_local.sh --list        # print the step table and exit
#   scripts/ci_local.sh --job tests   # one job (repeatable)
#   scripts/ci_local.sh --infra       # export the ai-store Postgres/Redis DSNs
#   scripts/ci_local.sh --with-zap    # include the ZAP pass (needs the image)
#   scripts/ci_local.sh --with-live   # include the production write probes
#
# Exit status: 0 when every executed step passed, 1 when any step failed.
# A skipped step does not fail the run, but the summary prints it loudly.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="$ROOT/backend"
FRONTEND="$ROOT/frontend"
VENV="$BACKEND/.venv"
PY="$VENV/bin/python"

JOBS=()
WITH_ZAP=0
WITH_LIVE=0
WITH_INFRA=0
LIST_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --list) LIST_ONLY=1 ;;
    --job) shift; JOBS+=("${1:-}") ;;
    --infra) WITH_INFRA=1 ;;
    --with-zap) WITH_ZAP=1 ;;
    --with-live) WITH_LIVE=1 ;;
    -h|--help) sed -n '2,50p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

# ── accounting ───────────────────────────────────────────────────────────────
RESULTS=()
FAILED=0
SKIPPED=0
PASSED=0

CURRENT_JOB=""
CURRENT_WORKFLOW=""

job() {
  CURRENT_JOB="$1"
  CURRENT_WORKFLOW="$2"
  echo
  echo "════════════════════════════════════════════════════════════════════"
  echo "  job: $CURRENT_JOB        ($CURRENT_WORKFLOW)"
  echo "════════════════════════════════════════════════════════════════════"
}

# wants JOB → true when this job was selected (or nothing was selected).
wants() {
  [ ${#JOBS[@]} -eq 0 ] && return 0
  requested "$1"
}

# requested JOB → true only when this job was named on the command line.
requested() {
  local want
  for want in "${JOBS[@]}"; do
    [ "$want" = "$1" ] && return 0
  done
  return 1
}

record() { RESULTS+=("$1|$CURRENT_JOB|$2"); }

# step NAME CMD... — run one transcribed step; a failure is recorded and the
# run continues, because CI reports every red step and so must this.
step() {
  local name="$1"; shift
  printf '── %s\n' "$name"
  local start end
  start=$(date +%s)
  if "$@"; then
    end=$(date +%s)
    printf '   PASS (%ss)\n' "$((end - start))"
    PASSED=$((PASSED + 1))
    record PASS "$name"
  else
    local rc=$?
    end=$(date +%s)
    printf '   FAIL rc=%s (%ss)\n' "$rc" "$((end - start))"
    FAILED=$((FAILED + 1))
    record FAIL "$name"
  fi
}

# skip NAME REASON — a step this machine cannot run. Loud, and counted.
skip() {
  local name="$1" reason="$2"
  printf '── %s\n   SKIP (%s)\n' "$name" "$reason"
  SKIPPED=$((SKIPPED + 1))
  record SKIP "$name"
}

# needs BIN → run the step only when the binary exists.
have() { command -v "$1" >/dev/null 2>&1; }

if [ ! -x "$PY" ]; then
  echo "missing $PY — create the venv the way ai-store does:" >&2
  echo "  cd backend && python -m venv .venv && .venv/bin/pip install --require-hashes -r requirements.lock -r requirements-dev.lock" >&2
  exit 2
fi

# ── backend-lint.yml :: ruff ─────────────────────────────────────────────────
# ubuntu-latest, python 3.11, `pip install ruff==0.16.3`. The venv's ruff is the
# pinned one, so the version is whatever the dev lock resolved.
if wants ruff; then
  job ruff .github/workflows/backend-lint.yml
  if have "$VENV/bin/ruff"; then
    step "Lint backend (app, tests, scripts)" \
      bash -c "cd '$BACKEND' && '$VENV/bin/ruff' check app tests scripts"
  else
    skip "Lint backend (app, tests, scripts)" "no ruff in $VENV"
  fi
  step "Lockfiles agree with the requirement files (runtime)" \
    bash -c "cd '$BACKEND' && '$PY' scripts/check_lockfile.py"
  step "Lockfiles agree with the requirement files (dev)" \
    bash -c "cd '$BACKEND' && '$PY' scripts/check_lockfile.py --requirements requirements-dev.txt --lock requirements-dev.lock"
fi

# ── backend-lint.yml :: ai-types ─────────────────────────────────────────────
if wants ai-types; then
  job ai-types .github/workflows/backend-lint.yml
  if have "$VENV/bin/ruff"; then
    step "Formatting (app/ai + SDK)" \
      bash -c "cd '$BACKEND' && '$VENV/bin/ruff' format --check app/ai tcdn_ai_sdk"
  else
    skip "Formatting (app/ai + SDK)" "no ruff in $VENV"
  fi
  if have "$VENV/bin/mypy"; then
    step "Types, non-strict (app/ai + SDK)" \
      bash -c "cd '$BACKEND' && '$VENV/bin/mypy' --config-file mypy-ai.ini"
  else
    skip "Types, non-strict (app/ai + SDK)" "no mypy in $VENV"
  fi
fi

# ── security.yml :: secret-scan ──────────────────────────────────────────────
if wants secret-scan; then
  job secret-scan .github/workflows/security.yml
  BASE="$(git -C "$ROOT" merge-base origin/main HEAD 2>/dev/null || git -C "$ROOT" rev-parse HEAD~67)"
  step "Scan the changeset for committed secrets" \
    bash -c "cd '$ROOT' && bash backend/scripts/secret_scan.sh '$BASE'"
  step "Scan the full tree for committed secrets" \
    bash -c "cd '$ROOT' && bash backend/scripts/secret_scan.sh --full"
fi

# ── security.yml :: tests ────────────────────────────────────────────────────
# The job has no services; TEST_POSTGRES_URL/DATABASE_URL stay unset and the
# Postgres lanes self-skip, exactly as on the runner. --infra exports them so
# the same command also proves the money path (what ci-fullstack's ai-store
# does).
if wants tests; then
  job tests .github/workflows/security.yml
  step "Domain guard (dead host + apex URLs)" \
    bash -c "cd '$BACKEND' && bash scripts/check_domains.sh"
  if [ "$WITH_INFRA" = "1" ]; then
    # C11/B4: the Redis-outage tests stop a container BY NAME. On the runner
    # that name is the service container `redis`; locally it is whatever the
    # isolated container is called, so allow the override instead of letting
    # the tests stop a container that is not serving them ("Redis is still
    # answering after docker stop").
    step "Run test suite (with Postgres + Redis lanes)" \
      bash -c "cd '$BACKEND' && \
        DATABASE_URL='postgresql://tcdn:tcdn@127.0.0.1:5432/tcdn' \
        TEST_POSTGRES_URL='postgresql://tcdn:tcdn@127.0.0.1:5432/tcdn' \
        TEST_REDIS_URL='redis://127.0.0.1:6379/0' \
        TCDN_TEST_REDIS_CONTAINER='${CI_LOCAL_REDIS_CONTAINER:-redis}' \
        JWT_SECRET='ci-test-secret-that-is-at-least-32-chars!!' \
        APP_ENV=development ENABLE_TCDN_AI=true \
        '$PY' -m pytest -q -p no:cacheprovider"
  else
    step "Run test suite" \
      bash -c "cd '$BACKEND' && \
        JWT_SECRET='ci-test-secret-that-is-at-least-32-chars!!' \
        APP_ENV=development ENABLE_TCDN_AI=true \
        '$PY' -m pytest -q -p no:cacheprovider"
  fi
  step "Run the dark-boot lane (flag off, production default)" \
    bash -c "cd '$BACKEND' && \
      JWT_SECRET='ci-test-secret-that-is-at-least-32-chars!!' \
      APP_ENV=development ENABLE_TCDN_AI=false \
      '$PY' -m pytest tests/test_ai_dark_boot.py -q -p no:cacheprovider"
fi

# ── security.yml :: static-audit ─────────────────────────────────────────────
if wants static-audit; then
  job static-audit .github/workflows/security.yml
  step "Run static security header audit" \
    bash -c "cd '$BACKEND' && \
      JWT_SECRET='ci-test-secret-that-is-at-least-32-chars!!' APP_ENV=production \
      APP_URL='https://www.torrentcdn.store' '$PY' scripts/security_audit.py"
  step "Run SQL injection static audit" \
    bash -c "cd '$BACKEND' && '$PY' scripts/sql_injection_audit.py"
  step "Run dead code audit" \
    bash -c "cd '$BACKEND' && '$PY' scripts/dead_code_audit.py"
  if have gitleaks; then
    step "Gitleaks — scan for hardcoded secrets" \
      bash -c "cd '$ROOT' && gitleaks detect --config-path .gitleaks.toml --redact"
  else
    skip "Gitleaks — scan for hardcoded secrets" "gitleaks not installed (the action supplies it)"
  fi
fi

# ── security.yml :: sast ─────────────────────────────────────────────────────
if wants sast; then
  job sast .github/workflows/security.yml
  if have semgrep; then
    step "Semgrep — Python + secrets at ERROR (blocking)" \
      bash -c "cd '$BACKEND' && semgrep scan --config p/python --config p/secrets \
        --severity ERROR --error --sarif --output /tmp/ci-local-semgrep.sarif \
        app scripts tcdn_ai_sdk"
  else
    skip "Semgrep — Python + secrets at ERROR (blocking)" "semgrep not installed (pip install semgrep==1.182.1)"
  fi
fi

# ── security.yml :: fuzz ─────────────────────────────────────────────────────
if wants fuzz; then
  job fuzz .github/workflows/security.yml
  step "Fuzz to budget" \
    bash -c "cd '$BACKEND' && '$PY' scripts/fuzz_ai.py \
      --seconds-per-target 20 --seed 20261029 --out /tmp/ci-local-fuzz-ai.json"
fi

# ── security.yml :: storage-publicity ────────────────────────────────────────
if wants storage-publicity; then
  job storage-publicity .github/workflows/security.yml
  step "Check the storage bucket is public" \
    bash -c "cd '$ROOT' && R2_PUBLIC_URL='https://pub-db587f977d274a458f30d14fa2ddfb9e.r2.dev' \
      bash backend/scripts/check_storage_public.sh"
fi

# ── security.yml :: frontend-checks ──────────────────────────────────────────
if wants frontend-checks; then
  job frontend-checks .github/workflows/security.yml
  if [ -d "$FRONTEND/node_modules" ]; then
    step "Install dependencies" bash -c "cd '$FRONTEND' && npm ci"
  else
    skip "Install dependencies" "npm ci would need the registry; run it once by hand"
  fi
  step "Typecheck" bash -c "cd '$FRONTEND' && npx tsc --noEmit"
  step "Test" bash -c "cd '$FRONTEND' && npm run test:coverage"
  step "Build" bash -c "cd '$FRONTEND' && npm run build"
  step "OG image guard" bash -c "cd '$FRONTEND' && bash scripts/check_og_image.sh"
  step "API baseURL guard" bash -c "cd '$FRONTEND' && bash scripts/check_api_baseurl.sh"
  step "Domain guard (dead host + apex URLs)" \
    bash -c "cd '$FRONTEND' && bash scripts/check_domains.sh"
fi

# ── dependency-audit.yml :: dependency-audit ─────────────────────────────────
if wants dependency-audit; then
  job dependency-audit .github/workflows/dependency-audit.yml
  if have "$VENV/bin/pip-audit"; then
    step "Run pip-audit + npm audit" \
      bash -c "cd '$BACKEND' && '$PY' scripts/dependency_audit_report.py \
        --output /tmp/ci-local-audit-report.md \
        --baseline scripts/dependency-audit-baseline.json"
  else
    skip "Run pip-audit + npm audit" "pip-audit not installed"
  fi
  if have "$VENV/bin/cyclonedx-py"; then
    step "Generate backend SBOM (CycloneDX)" \
      bash -c "cd '$BACKEND' && '$VENV/bin/cyclonedx-py' environment \
        -o /tmp/ci-local-sbom-backend.cdx.json --output-format JSON"
  else
    skip "Generate backend SBOM (CycloneDX)" "cyclonedx-bom not installed"
  fi
fi

# ── ci-fullstack.yml :: container-scan ───────────────────────────────────────
if wants container-scan; then
  job container-scan .github/workflows/ci-fullstack.yml
  if have docker; then
    step "Build backend image" \
      bash -c "cd '$ROOT' && docker build -t tcdn-backend:ci-local backend"
    if have trivy; then
      step "Scan image (OS + libraries, blocking)" \
        bash -c "trivy image --severity CRITICAL,HIGH --exit-code 1 tcdn-backend:ci-local"
    else
      skip "Scan image (OS + libraries, blocking)" "trivy not installed"
    fi
  else
    skip "Build backend image" "docker not available"
  fi
fi

# ── ci-fullstack.yml :: fullstack-audit ──────────────────────────────────────
# The workflow brings up its own Postgres/Redis/MinIO, builds the backend in
# production mode, waits for /health, runs the curl audit, then `compose down -v`.
# It needs :5432/:6379/:9000 free, so a dev stack on those ports must be stopped
# first; the teardown below removes only this compose project's volumes.
# C11/B4: the workflow's ports may be taken on this machine (the dev stack owns
# :9000). ``CI_LOCAL_COMPOSE_ARGS`` lets a run point at an override file and a
# separate project without editing docker-compose.yml.
compose() {
  local -a extra=()
  if [ -n "${CI_LOCAL_COMPOSE_ARGS:-}" ]; then
    read -r -a extra <<<"${CI_LOCAL_COMPOSE_ARGS}"
  fi
  docker compose "${extra[@]}" "$@"
}

run_fullstack() {
  cd "$ROOT" || return 1
  export JWT_SECRET='ci-test-secret-that-is-at-least-32-chars!!'
  export POSTGRES_PASSWORD='ci-test-password'
  export MINIO_ROOT_USER='ci-test-minio-user'
  export MINIO_ROOT_PASSWORD='ci-test-minio-password'
  export MEDIAMTX_HOOK_SECRET='ci-test-hook-secret'
  local api_port="${CI_LOCAL_API_PORT:-8000}"

  compose up -d postgres redis minio || return 1
  local status=0
  for _ in $(seq 1 30); do
    status=$(compose ps --format '{{.Status}}' | grep -c 'healthy' || true)
    [ "$status" -ge 3 ] && break
    sleep 3
  done
  if [ "$status" -lt 3 ]; then
    echo "Infrastructure never became healthy ($status/3) — aborting"
    compose ps
    return 1
  fi

  compose build backend || return 1
  APP_ENV=production APP_URL='https://ci.torrentcdn.invalid' \
  TRUSTED_HOSTS='localhost,127.0.0.1,testserver,ci.torrentcdn.invalid' \
    compose up -d backend || return 1
  local code=000
  for _ in $(seq 1 30); do
    code=$(curl -so /dev/null -w '%{http_code}' "http://localhost:${api_port}/health" 2>/dev/null || echo 000)
    [ "$code" = "200" ] && break
    sleep 3
  done
  if [ "$code" != "200" ]; then
    echo "Backend never became healthy on :${api_port}"
    compose logs backend --tail 40 2>&1
    compose down -v >/dev/null 2>&1
    return 1
  fi

  local rc=0
  API_URL="http://localhost:${api_port}" bash backend/scripts/curl_audit.sh || rc=$?
  compose down -v >/dev/null 2>&1
  return $rc
}

if wants fullstack-audit; then
  job fullstack-audit .github/workflows/ci-fullstack.yml
  if have docker; then
    step "Bring up the stack, start the backend and run the curl audit" run_fullstack
  else
    skip "Bring up the stack and run the curl audit" "docker not available"
  fi
fi

# The workflow boots scripts/gateway_harness.py in the background, waits for its
# info file, then drives it with the official Node client.
run_js_client() {
  cd "$BACKEND" || return 1
  npm install --no-save --no-package-lock --no-audit --no-fund openai@6.49.0 || return 1
  rm -f /tmp/gateway-harness.json
  ENABLE_TCDN_AI=true APP_ENV=development TCDN_AI_ENVIRONMENT=development \
  TCDN_AI_API_KEY_PEPPER='ci-test-ai-pepper-32-chars-ok!!!' \
  JWT_SECRET='ci-test-secret-that-is-at-least-32-chars!!' \
    "$PY" scripts/gateway_harness.py --port 8099 --info /tmp/gateway-harness.json &
  local harness=$!
  local ok=1
  for _ in $(seq 1 60); do
    [ -f /tmp/gateway-harness.json ] && break
    sleep 0.5
  done
  if [ -f /tmp/gateway-harness.json ]; then
    node scripts/js_client_check.mjs /tmp/gateway-harness.json || ok=0
  else
    echo "gateway harness did not become ready"
    ok=0
  fi
  kill "$harness" 2>/dev/null || true
  return $((1 - ok))
}

# ── ci-fullstack.yml :: ai-store ─────────────────────────────────────────────
# Needs live Postgres + Redis. It exports DATABASE_URL from POSTGRES_USER, so
# the DSN points at the compose cluster the workflow starts.
if wants ai-store; then
  job ai-store .github/workflows/ci-fullstack.yml
  # The workflow starts its own `docker compose up -d postgres redis` with
  # POSTGRES_USER=user / POSTGRES_PASSWORD=ci-test-password and builds the DSN
  # from them. Locally the dev cluster may already own :5432, so the same
  # variables are overridable — CI_LOCAL_PG_USER / _PASSWORD / _DB — and the
  # commands below are unchanged. A mismatch here shows up as
  # InvalidPasswordError for role "user", never as a green run.
  PG_USER="${CI_LOCAL_PG_USER:-user}"
  PG_PASSWORD="${CI_LOCAL_PG_PASSWORD:-ci-test-password}"
  PG_DB="${CI_LOCAL_PG_DB:-torrentcdn}"
  PG_DSN="postgresql://${PG_USER}:${PG_PASSWORD}@127.0.0.1:5432/${PG_DB}"
  AI_ENV=(JWT_SECRET=ci-test-secret-that-is-at-least-32-chars!!
          POSTGRES_USER="$PG_USER"
          POSTGRES_PASSWORD="$PG_PASSWORD"
          REDIS_URL="${CI_LOCAL_REDIS_URL:-redis://127.0.0.1:6379/0}"
          TCDN_AI_ENVIRONMENT=development
          TCDN_AI_API_KEY_PEPPER=ci-test-ai-pepper-32-chars-ok!!!
          ENABLE_TCDN_AI=true
          DATABASE_URL="$PG_DSN"
          TEST_POSTGRES_URL="$PG_DSN")
  step "Run Postgres + Redis-backed AI tests" \
    bash -c "cd '$BACKEND' && env $(printf '%q ' "${AI_ENV[@]}") \
      '$PY' -m pytest tests/test_ai_core.py tests/test_ai_redis.py -q --tb=short --no-header && \
      env $(printf '%q ' "${AI_ENV[@]}") '$PY' -m pytest tests/test_ai_postgres.py \
      tests/test_ai_migrations.py tests/test_ai_schema_contract.py -q --tb=short --no-header -rs"
  step "Run the AI suite with the flag on" \
    bash -c "cd '$BACKEND' && env $(printf '%q ' "${AI_ENV[@]}") \
      '$PY' -m pytest tests/test_ai_*.py tests/test_part3_coverage.py \
      tests/test_authorization_matrix.py -q --tb=short --no-header"
  if have node && have npm; then
    step "Official JavaScript client against a live gateway (row 2.1)" run_js_client
  else
    skip "Official JavaScript client against a live gateway (row 2.1)" "node/npm not available"
  fi
fi

# ── dast-zap.yml :: zap (opt-in) ─────────────────────────────────────────────
if [ "$WITH_ZAP" = "1" ]; then
  job zap .github/workflows/dast-zap.yml
  if docker image inspect zaproxy/zap-stable >/dev/null 2>&1; then
    skip "ZAP pass" "run the workflow's own steps; the scan needs the full proxy harness"
  else
    skip "ZAP pass" "zaproxy/zap-stable not pulled (18+ minutes; use the workflow)"
  fi
elif requested zap; then
  job zap .github/workflows/dast-zap.yml
  skip "ZAP pass" "--with-zap not set"
fi

# ── production write probes (opt-in) ─────────────────────────────────────────
if [ "$WITH_LIVE" = "1" ]; then
  job live-probes .github/workflows/security.yml
  for probe in api_key_audit_prod dedup_audit_prod import_audit_prod upload_audit_prod; do
    step "Run $probe against production" \
      bash -c "cd '$ROOT' && bash backend/scripts/$probe.sh"
  done
fi

# ── summary ──────────────────────────────────────────────────────────────────
echo
echo "════════════════════════════════════════════════════════════════════"
echo "  summary: $PASSED passed, $FAILED failed, $SKIPPED skipped"
echo "════════════════════════════════════════════════════════════════════"
for row in "${RESULTS[@]}"; do
  status="${row%%|*}"; rest="${row#*|}"
  printf '  %-4s %-22s %s\n' "$status" "${rest%%|*}" "${rest#*|}"
done

[ "$FAILED" -eq 0 ]
