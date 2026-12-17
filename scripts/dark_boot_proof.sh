#!/usr/bin/env bash
# =============================================================================
# dark_boot_proof.sh — prove production's default boot is CDN-only.
#
# Production deploys from main and render.yaml sets no ENABLE_TCDN_AI, so the
# shipping image must boot with the whole AI surface absent. This script builds
# the branch image AND the origin/main image, boots both against a fresh real
# Postgres with exactly the env KEYS render.yaml sets (dummy values), and
# asserts:
#
#   1. /health answers 200
#   2. every /api/ai/* and /v1/* path answers 404
#   3. no ai_* table exists after boot
#   4. Postgres logged no AI DDL (log_statement=all on the throwaway database)
#   5. importing the app does not import the tokenizer library
#   6. the container log carries no AI line above DEBUG
#   7. the route table is identical to origin/main's (empty diff)
#
# Then the same assertions with stray TCDN_AI_* variables set, and with
# TCDN_AI_PULL_TRANSPORT=true but no ENABLE_TCDN_AI: the pull flag alone must
# mount nothing.
#
# Usage:  bash scripts/dark_boot_proof.sh [--skip-main-image]
# Exit:   0 all assertions hold, 1 any assertion failed, 2 setup problem.
# =============================================================================
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NET="tcdn-dark-proof"
PG="tcdn-dark-pg"
APP_BRANCH="tcdn-dark:branch"
APP_MAIN="tcdn-dark:main"
PORT=18080
MAIN_PORT=18081
SKIP_MAIN=0
[ "${1:-}" = "--skip-main-image" ] && SKIP_MAIN=1

FAILED=0
pass() { echo "  [PASS] $*"; }
fail() { echo "  [FAIL] $*"; FAILED=1; }

cleanup() {
  docker rm -f "tcdn-dark-app-branch" "tcdn-dark-app-main" "$PG" >/dev/null 2>&1
  docker network rm "$NET" >/dev/null 2>&1
}
trap cleanup EXIT

need() { command -v "$1" >/dev/null 2>&1 || { echo "missing $1" >&2; exit 2; }; }
need docker
docker info >/dev/null 2>&1 || { echo "docker daemon not reachable" >&2; exit 2; }

# ── the env KEYS render.yaml sets, dummy values ───────────────────────────────
# Read the keys out of render.yaml rather than hardcoding them, so a new
# production variable cannot silently go untested here.
RENDER_KEYS="$(grep -oE '^\s+- key: [A-Z0-9_]+' "$ROOT/render.yaml" | awk '{print $3}')"
[ -n "$RENDER_KEYS" ] || { echo "could not read any env keys from render.yaml" >&2; exit 2; }
echo "render.yaml env keys: $(echo "$RENDER_KEYS" | wc -l)"
echo "$RENDER_KEYS" | grep -qx "ENABLE_TCDN_AI" && {
  echo "render.yaml sets ENABLE_TCDN_AI — this proof assumes it does not" >&2; exit 2;
}

# Literal `value:` entries in render.yaml are public configuration, so they are
# reused verbatim; generated/secret ones get a shaped dummy. Integer and boolean
# keys matter: gunicorn reads WEB_CONCURRENCY at import time, so a prose dummy
# would test a crash instead of the boot.
env_args=()
for key in $RENDER_KEYS; do
  value="$(KEY="$key" python3 - "$ROOT/render.yaml" <<'PY'
import os, re, sys
key = os.environ["KEY"]
text = open(sys.argv[1]).read().splitlines()
for i, line in enumerate(text):
    if line.strip() == f"- key: {key}":
        # Comments may sit between the key and its value line.
        for nxt in text[i + 1 :]:
            if re.match(r"\s+- key:", nxt):
                break
            m = re.match(r"\s+value:\s*(.+)$", nxt)
            if m:
                print(m.group(1).strip().strip('"'))
                raise SystemExit
        break
PY
)"
  if [ -z "$value" ]; then
    case "$key" in
      APP_ENV) value="production" ;;
      JWT_SECRET) value="proof-secret-that-is-at-least-32-chars-long!!" ;;
      CORS_ORIGINS) value="https://proof.invalid" ;;
      TRUSTED_HOSTS) value="localhost,127.0.0.1" ;;
      DATABASE_URL) value="placeholder-never-used" ;;
      WEB_CONCURRENCY|DB_POOL_MAX_SIZE|DB_POOL_ACQUIRE_TIMEOUT) value="1" ;;
      MINIO_SECURE) value="false" ;;
      REDIS_URL) value="redis://127.0.0.1:6379/0" ;;
      *) value="proof-value-not-a-secret" ;;
    esac
  fi
  env_args+=(-e "$key=$value")
done

build() {  # build <context> <tag>
  echo "building $2 from $1"
  docker build -q -t "$2" "$1" >/dev/null || { echo "build failed for $2" >&2; exit 2; }
}

# ── images ───────────────────────────────────────────────────────────────────
build "$ROOT/backend" "$APP_BRANCH"
if [ "$SKIP_MAIN" -eq 0 ]; then
  WT="$(mktemp -d)"
  git -C "$ROOT" worktree add -q --detach "$WT" origin/main >/dev/null 2>&1 || {
    echo "could not create a worktree at origin/main" >&2; exit 2; }
  build "$WT/backend" "$APP_MAIN"
  git -C "$ROOT" worktree remove --force "$WT" >/dev/null 2>&1
fi

# ── fresh Postgres, logging every statement ──────────────────────────────────
docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null 2>&1 || {
  echo "network create failed" >&2; exit 2; }
docker rm -f "$PG" >/dev/null 2>&1
docker run -d --name "$PG" --network "$NET" \
  -e POSTGRES_USER=tcdn -e POSTGRES_PASSWORD=tcdn -e POSTGRES_DB=tcdn \
  postgres:16-alpine -c log_statement=all >/dev/null || { echo "postgres failed" >&2; exit 2; }
for _ in $(seq 1 30); do
  docker exec "$PG" pg_isready -U tcdn >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$PG" pg_isready -U tcdn >/dev/null 2>&1 || { echo "postgres never ready" >&2; exit 2; }

DB_URL="postgresql://tcdn:tcdn@$PG:5432/tcdn"

# The resolved table, not `app.routes`: this app wraps `include_router` in a
# lazy _IncludedRouter, so app.routes shows placeholders and the OpenAPI paths
# are the honest list of what is reachable.
routes_snapshot() {  # routes_snapshot <image> <outfile>
  # Production boot refuses to start without these three, and a refused import
  # writes an empty file. That used to read as "route table identical (0
  # routes)" — a vacuous PASS — so the refusal is now a hard failure and the
  # caller also refuses an empty snapshot.
  docker run --rm \
    -e APP_ENV=production -e JWT_SECRET="proof-secret-that-is-at-least-32-chars-long!!" \
    -e MEDIAMTX_HOOK_SECRET="proof-mediamtx-secret" \
    -e TRUSTED_HOSTS="www.torrentcdn.store" \
    -e APP_URL="https://www.torrentcdn.store" \
    --workdir /app --entrypoint python -i "$1" - \
    <<'PY' > "$2" 2>/dev/null
from app.main import app

print(chr(10).join(sorted(app.openapi()["paths"])))
PY
  [ $? -eq 0 ] || { echo "could not read the route table of $1" >&2; return 1; }
  [ -s "$2" ] || { echo "empty route table from $1" >&2; return 1; }
}

boot_and_check() {  # boot_and_check <image> <port> <label> [extra -e args...]
  local image="$1" port="$2" label="$3"; shift 3
  # Docker container names allow only [a-zA-Z0-9_.-]; the labels are prose.
  local cname="tcdn-dark-app-$(printf '%s' "$label" | tr -c 'a-zA-Z0-9_-' '-')"
  echo ""
  echo "── $label ─────────────────────────────────────────────"
  docker rm -f "$cname" >/dev/null 2>&1
  docker run -d --name "$cname" --network "$NET" -p "$port:8000" \
    -e DATABASE_URL="$DB_URL" -e PORT=8000 "${env_args[@]}" "$@" "$image" >/dev/null \
    || { fail "$label: container did not start"; return; }

  local base="http://127.0.0.1:$port"
  local ready=0
  for _ in $(seq 1 60); do
    if curl -fsS --max-time 2 "$base/health" >/dev/null 2>&1; then ready=1; break; fi
    sleep 1
  done
  if [ "$ready" -ne 1 ]; then
    fail "$label: /health never answered"
    docker logs "$cname" 2>&1 | tail -20
    return
  fi
  pass "$label: /health answered"

  local bad=0
  for path in /api/ai/v1/status /api/ai/v1/models /api/ai/v1/balance /v1/models /api/ai/admin/posture; do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$base$path")"
    [ "$code" = "404" ] || { fail "$label: $path answered $code (expected 404)"; bad=1; }
  done
  [ "$bad" -eq 0 ] && pass "$label: every AI path is 404"

  local tables
  tables="$(docker exec "$PG" psql -U tcdn -d tcdn -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_name LIKE 'ai\\_%'")"
  [ "$tables" = "0" ] && pass "$label: 0 ai_* tables" || fail "$label: $tables ai_* tables exist"

  local ddl
  ddl="$(docker logs "$PG" 2>&1 | grep -ciE 'CREATE TABLE (IF NOT EXISTS )?ai_')"
  [ "$ddl" = "0" ] && pass "$label: no AI DDL in the Postgres log" || fail "$label: $ddl AI DDL statement(s)"

  local noisy
  noisy="$(docker logs "$cname" 2>&1 | grep -E '^(INFO|WARNING|ERROR|CRITICAL).*app\.ai' | grep -v 'DEBUG' | wc -l)"
  [ "$noisy" = "0" ] && pass "$label: no AI log line above DEBUG" || fail "$label: $noisy AI log line(s) above DEBUG"
}

# tokenizers import check (independent of the running server)
echo ""
echo "── tokenizer import ────────────────────────────────────"
TOKENIZER_CHECK="$(docker run --rm \
  -e APP_ENV=development -e JWT_SECRET="proof-secret-that-is-at-least-32-chars-long!!" \
  --entrypoint sh "$APP_BRANCH" \
  -c 'python -c "import app.main, sys; print(1 if \"tokenizers\" in sys.modules else 0)"' 2>&1 | tail -1)"
if [ "$TOKENIZER_CHECK" = "0" ]; then
  pass "importing app.main does not import tokenizers"
else
  fail "app.main imported tokenizers without the AI flag (check output: ${TOKENIZER_CHECK:0:120})"
fi

boot_and_check "$APP_BRANCH" "$PORT" "branch, flag absent"
boot_and_check "$APP_BRANCH" "$((PORT + 2))" "branch, stray TCDN_AI vars" \
  -e TCDN_AI_REDIS_URL=redis://209.0.0.1:6379/0 \
  -e TCDN_AI_API_KEY_PEPPER=stray-pepper \
  -e TCDN_AI_PAYMENT_PROVIDER=paystack
boot_and_check "$APP_BRANCH" "$((PORT + 4))" "branch, pull flag without main flag" \
  -e TCDN_AI_PULL_TRANSPORT=true \
  -e TCDN_AI_REDIS_URL=redis://209.0.0.1:6379/0

if [ "$SKIP_MAIN" -eq 0 ]; then
  echo ""
  echo "── route table vs origin/main ──────────────────────────"
  if ! routes_snapshot "$APP_BRANCH" /tmp/routes-branch.txt \
    || ! routes_snapshot "$APP_MAIN" /tmp/routes-main.txt; then
    fail "route table could not be read from both images"
  elif diff -u /tmp/routes-main.txt /tmp/routes-branch.txt > /tmp/routes.diff; then
    pass "route table identical ($(wc -l < /tmp/routes-branch.txt) routes)"
  else
    fail "route tables differ:"; sed -n '1,20p' /tmp/routes.diff
  fi
  boot_and_check "$APP_MAIN" "$MAIN_PORT" "main, flag absent"
fi

echo ""
if [ "$FAILED" -eq 0 ]; then echo "RESULT: PASS — every assertion held"; exit 0; fi
echo "RESULT: FAIL — see the [FAIL] lines above"; exit 1
