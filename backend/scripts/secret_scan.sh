#!/usr/bin/env bash
# =============================================================================
# secret_scan.sh — fail CI if a GitHub token or other high-signal secret is
# introduced to the repo.
#
# Complements the Gitleaks full-history scan (the static-audit job): this gate
# is diff-scoped, so a secret that lands in the current changeset is caught
# here in seconds with a readable message. Gitleaks remains the backstop for
# secrets already buried in history.
#
# The scan reads git OBJECTS, not the checked-out tree. That distinction is the
# point: a stash-shaped commit carries extra parents (index + untracked files),
# so a file can be reachable from a branch without appearing in the branch tip's
# tree — and a tree scan never sees it. `git rev-list --objects <range>` walks
# every parent, so those blobs are scanned like any other.
#
# Usage:
#   bash backend/scripts/secret_scan.sh            # objects added since origin/main (fallback HEAD^)
#   bash backend/scripts/secret_scan.sh <base>     # objects added since <base>
#   bash backend/scripts/secret_scan.sh --full     # whole working tree (tracked + untracked, non-ignored)
#   bash backend/scripts/secret_scan.sh --all-refs # every blob reachable from any remote-tracking ref
#   bash backend/scripts/secret_scan.sh --pr-refs  # ...plus refs/pull/* and refs/pr/* (audits)
#   bash backend/scripts/secret_scan.sh --revs "<args>" # scan `git rev-list --objects <args>` (pre-push)
#   bash backend/scripts/secret_scan.sh --help
#
# Exit codes: 0 = clean, 1 = secrets found, 2 = usage error
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Every blob is read once; larger blobs are skipped (a secret in a >2 MiB
# binary artefact is not a shape this gate is built to catch — gitleaks'
# full-history scan still covers it).
MAX_BLOB_BYTES=$((2 * 1024 * 1024))

# name|flags|extended-regexp    (flags: i = case-insensitive)
# High-signal patterns only — realistic token shapes/lengths, so placeholder
# values like sk_test_xxx / whsec_xxx / changeme / minioadmin never trip.
# (JWT patterns are deliberately absent: JWT-shaped placeholders in docs are a
# documented false-positive source; gitleaks covers real JWTs.)
PATTERNS=(
  "GitHub PAT (classic)|i|ghp_[A-Za-z0-9]{36}"
  "GitHub PAT (fine-grained)|i|github_pat_[A-Za-z0-9_]{22,}"
  "GitHub OAuth / server token|i|gh[ousr]_[A-Za-z0-9]{36}"
  "AWS access key ID||AKIA[0-9A-Z]{16}"
  "AWS secret access key|i|aws_secret_access_key[[:space:]]*[=:][[:space:]]*['\"]?[A-Za-z0-9/+=]{40}"
  "Stripe/Paystack live secret key||sk_live_[0-9a-zA-Z]{16,}"
  "Stripe restricted key||rk_live_[0-9a-zA-Z]{16,}"
  "Stripe webhook secret||whsec_[0-9a-zA-Z]{16,}"
  "SendGrid API key||SG\\.[A-Za-z0-9_-]{16,}"
  "Slack token||xox[baprs]-[0-9A-Za-z-]{10,}"
  "Slack webhook||https://hooks\\.slack\\.com/services/[A-Za-z0-9/]{40,}"
  "npm access token||npm_[A-Za-z0-9]{36}"
  "PyPI upload token||pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{30,}"
  "Google API key||AIza[0-9A-Za-z_-]{35}"
  "Twilio API key||SK[0-9a-fA-F]{32}"
  "Resend API key||re_[a-z0-9]{23,}"  # Resend's documented format: 're_' + 23 lowercase alnum (tightened to avoid matching generated 're_' identifiers)
  "Discord webhook||https://discord(app)?\\.com/api/webhooks/[0-9]{17,19}/[A-Za-z0-9_-]{60,}"
  "Private key (RSA/EC/OpenSSH/DSA/PGP)||-----BEGIN (RSA|EC|OPENSSH|DSA|PGP) PRIVATE KEY-----"
)

# A file whose NAME says it holds credentials is scanned for credential SHAPE
# too, not just token shape. deploy/mailflare/.credentials was exactly this: a
# four-line `identifier:password` file that matches no token pattern, so the
# token rules alone would call it clean even once it was found. Templates are
# excluded by name, because a placeholder in .env.example/.sample/.template is
# documentation, not a secret.
CRED_NAME_RE='(\.credentials$|(^|/)credentials\.(json|ya?ml|txt)$|\.env$|\.env\.(local|production|prod|staging|docker)$|\.pem$|(^|/)id_rsa$|\.p12$)'
CRED_NAME_SKIP_RE='\.(example|sample|template)$'

# C10/C-PRIV: the private canary bank lives OUTSIDE the repository. Any file at
# that path (or any file named canary_bank.json) is refused on sight: the bank
# is the ground truth a cheater must never read, so the content does not need to
# look secret for the commit to be wrong.
PRIVATE_CANARY_PATH_RE='(^|/)\.tcdn-canary/|(^|/)canary_bank\.json$'
CRED_PATTERNS=(
  "Basic-auth credential pair||^[^[:space:]:=]{2,64}:[^[:space:]:=]{6,}$"
  "Assigned password / secret / key|i|(password|passwd|secret|api[_-]?key|token)[[:space:]]*[:=][[:space:]]*['\"]?[A-Za-z0-9_./+-]{12,}"
)

usage() { sed -n '2,28p' "$0"; }

MODE="range"
BASE=""
case "${1:-}" in
  --help|-h) usage; exit 0 ;;
  --full)    MODE="full" ;;
  --all-refs) MODE="all-refs" ;;
  --pr-refs)  MODE="pr-refs" ;;
  --revs)     MODE="revs"; REVSET="${2:?--revs needs a rev-list argument}" ;;
  "")        BASE="origin/main" ;;
  --*)       echo "Unknown argument: $1 (try --full, --all-refs, --help, or a base ref)" >&2; exit 2 ;;
  *)         BASE="$1" ;;
esac

# Combined alternation: one streamed pass per blob decides whether the slower
# per-pattern pass (which produces the named, redacted finding line) is needed.
COMBINED=""
for entry in "${PATTERNS[@]}"; do
  rest="${entry#*|}"
  re="${rest#*|}"
  if [ -n "$COMBINED" ]; then COMBINED="$COMBINED|($re)"; else COMBINED="($re)"; fi
done
CRED_COMBINED=""
for entry in "${CRED_PATTERNS[@]}"; do
  rest="${entry#*|}"
  re="${rest#*|}"
  if [ -n "$CRED_COMBINED" ]; then CRED_COMBINED="$CRED_COMBINED|($re)"; else CRED_COMBINED="($re)"; fi
done

FOUND=0
SCANNED=0
TMPFILE="$(mktemp "${TMPDIR:-/tmp}/secret_scan.XXXXXX")" || exit 2
trap 'rm -f "$TMPFILE"' EXIT

# scan_file <path-on-disk> <label> [<repo-relative path for the name check>]
scan_file() {
  local full="$1" label="$2" relpath="${3:-}"
  [ -f "$full" ] || return 0
  if [ -n "$relpath" ] && printf '%s' "$relpath" | grep -qE "$PRIVATE_CANARY_PATH_RE"; then
    echo "  [FAIL] Private canary bank path → ${label}: the bank must live outside the repository"
    FOUND=$((FOUND + 1))
    return 0
  fi
  SCANNED=$((SCANNED + 1))
  local -a RULES=("${PATTERNS[@]}")
  if [ -n "$relpath" ] && printf '%s' "$relpath" | grep -qE "$CRED_NAME_RE" \
    && ! printf '%s' "$relpath" | grep -qE "$CRED_NAME_SKIP_RE"; then
    RULES+=("${CRED_PATTERNS[@]}")
  fi
  # Binary blobs are skipped by grep itself (-I): a secret is text.
  if ! grep -qIiE -- "$COMBINED" "$full" 2>/dev/null; then
    # A credential-shaped file can miss every token pattern (no token, just a
    # user:pass pair) — only the name-scoped rules can match it.
    [ "${#RULES[@]}" -gt "${#PATTERNS[@]}" ] || return 0
    grep -qIiE -- "${CRED_COMBINED:-\$^}" "$full" 2>/dev/null || return 0
  fi
  for entry in "${RULES[@]}"; do
    name="${entry%%|*}"
    rest="${entry#*|}"
    flags="${rest%%|*}"
    re="${rest#*|}"
    if [ "$flags" = "i" ]; then GREP_ARGS=(-nIiE); else GREP_ARGS=(-nIE); fi
    while IFS= read -r line; do
      lineno="${line%%:*}"
      content="${line#*:}"
      # Redact every matched token in the echoed line (literal replace — no
      # regex/delimiter pitfalls), so the secret never lands in CI logs.
      while :; do
        m="$(printf '%s\n' "$content" | grep -oE -- "$re" | head -1 || true)"
        [ -n "$m" ] || break
        content="${content//"$m"/***REDACTED***}"
      done
      echo "  [FAIL] ${name} → ${label}:${lineno}: ${content}"
      FOUND=$((FOUND + 1))
    done < <(grep "${GREP_ARGS[@]}" -- "$re" "$full" 2>/dev/null || true)
  done
  return 0
}

if [ "$MODE" = "full" ]; then
  # The working tree: what git would actually track, plus local edits.
  FILES="$(cd "$REPO_ROOT" && git ls-files --cached --others --exclude-standard)"
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    scan_file "$REPO_ROOT/$f" "$f" "$f"
  done <<< "$FILES"
else
  if [ "$MODE" = "all-refs" ] || [ "$MODE" = "pr-refs" ]; then
    # --remotes covers what this repository controls. PR refs are included only
    # on request: refs/pull/N/head lives on GitHub's side, cannot be deleted,
    # and a finding there may be a permanent fixture nobody can purge — an
    # audit asks for it explicitly rather than reddening every scheduled run.
    REVS="--remotes"
    LABEL="all remote-tracking refs"
    if [ "$MODE" = "pr-refs" ]; then
      REVS="$REVS --glob=refs/pull/* --glob=refs/pr/*"
      LABEL="all remote-tracking and PR refs"
    fi
    if [ -z "$(cd "$REPO_ROOT" && git for-each-ref refs/remotes --format='%(refname)')" ]; then
      echo "No remote-tracking refs to scan — fetch first (git fetch --all)." >&2
      exit 2
    fi
  elif [ "$MODE" = "revs" ]; then
    REVS="$REVSET"
    BASE="$REVSET"
  else
    if ! (cd "$REPO_ROOT" && git rev-parse --verify -q "$BASE" >/dev/null 2>&1); then
      if (cd "$REPO_ROOT" && git rev-parse --verify -q "HEAD^" >/dev/null 2>&1); then
        BASE="HEAD^"
      else
        echo "Cannot resolve base ref '$BASE' (and no HEAD^ available). Use --full." >&2
        exit 2
      fi
    fi
    MERGE_BASE="$(cd "$REPO_ROOT" && git merge-base "$BASE" HEAD)" || {
      echo "No merge base between '$BASE' and HEAD — nothing to compare." >&2
      exit 2
    }
    REVS="$MERGE_BASE..HEAD"
    LABEL="objects added since $(git -C "$REPO_ROOT" rev-parse --short "$MERGE_BASE")"
  fi

  # Object listing for the range. `rev-list --objects` follows EVERY parent of
  # every commit, so a stash-shaped commit's untracked-files parent is included
  # even though nothing in the tip tree points at it.
  OBJECTS="$(cd "$REPO_ROOT" && git rev-list --objects $REVS)"
  if [ -z "$OBJECTS" ]; then
    SCANNED=0
  else
    # One batch-check for type + size, so trees/commits never get read as blobs.
    BLOBS="$(printf '%s\n' "$OBJECTS" | awk 'NF > 1 {print $1}' |
      (cd "$REPO_ROOT" && git cat-file --batch-check='%(objectname) %(objecttype) %(objectsize)'))"
    declare -A TYPE_OF=() SIZE_OF=()
    while read -r sha type size; do
      TYPE_OF["$sha"]="$type"
      SIZE_OF["$sha"]="${size:-0}"
    done <<< "$BLOBS"

    while IFS=$'\t' read -r sha path; do
      [ -n "$path" ] || continue
      [ "${TYPE_OF[$sha]:-}" = "blob" ] || continue
      [ "${SIZE_OF[$sha]:-0}" -le "$MAX_BLOB_BYTES" ] || continue
      if (cd "$REPO_ROOT" && git cat-file blob "$sha") > "$TMPFILE" 2>/dev/null; then
        scan_file "$TMPFILE" "$path (blob ${sha:0:8})" "$path"
      fi
    done < <(printf '%s\n' "$OBJECTS" | awk 'NF > 1 {print $1"\t"substr($0, length($1) + 2)}')
  fi
fi

# --- Report -------------------------------------------------------------------
if [ "$FOUND" -gt 0 ]; then
  echo ""
  echo "  $FOUND potential secret(s) across $SCANNED scanned blob(s)/file(s)."
  echo "     Remove or rotate them before merging — treat any leaked token as compromised."
  exit 1
fi

case "$MODE" in
  full)     echo "[OK]  Secret scan clean — no high-signal secrets in the working tree ($SCANNED files)." ;;
  all-refs|pr-refs) echo "[OK]  Secret scan clean — no high-signal secrets in any blob reachable from $LABEL ($SCANNED blobs)." ;;
  revs)     echo "[OK]  Secret scan clean — no high-signal secrets in objects matching ${BASE} ($SCANNED blobs)." ;;
  *)        echo "[OK]  Secret scan clean — no high-signal secrets in objects added since ${BASE} ($SCANNED blobs)." ;;
esac
exit 0
