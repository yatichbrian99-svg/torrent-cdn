#!/usr/bin/env bash
# =============================================================================
# prepush_secret_scan.sh — refuse a push that would add a secret.
#
# Reads the pre-push protocol from stdin (one line per ref):
#   <local ref> <local sha> <remote ref> <remote sha>
#
# and scans the objects that push would actually transmit:
#   - branch update:  <remote sha>..<local sha>
#   - new branch:     <local sha> and its ancestry, minus every remote-tracking ref
#   - deletion:       nothing to scan
#
# This is the local twin of backend/scripts/secret_scan.sh. It scans BLOBS in the
# object graph, so a file that is reachable only through a stash-shaped commit's
# extra parent is caught even though no tree in the branch tip mentions it.
#
# Enable it (pick one):
#   cp scripts/prepush_secret_scan.sh .git/hooks/pre-push && chmod +x .git/hooks/pre-push
#   git config core.hooksPath scripts/hooks   # once the hook lives there
#
# Bypass for one push (do this only when you know what is being sent):
#   git push --no-verify
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SCANNER="$REPO_ROOT/backend/scripts/secret_scan.sh"

if [ ! -f "$SCANNER" ]; then
  echo "pre-push: $SCANNER is missing — refusing the push (fail closed)." >&2
  exit 1
fi

# A remote that is not this repository (a fork, a mirror) is still scanned the
# same way; only the objects being sent matter.
ZERO="0000000000000000000000000000000000000000"
FAILED=0
CHECKED=0

while read -r local_ref local_sha remote_ref remote_sha; do
  [ -n "${local_ref:-}" ] || continue
  case "$local_sha" in "$ZERO"|"") continue ;; esac  # deletion

  if [ "${remote_sha:-$ZERO}" = "$ZERO" ]; then
    REVS="$local_sha --not --remotes"
    LABEL="new ref $remote_ref"
  else
    REVS="$remote_sha..$local_sha"
    LABEL="update $remote_ref"
  fi

  CHECKED=$((CHECKED + 1))
  if ! bash "$SCANNER" --revs "$REVS" > /tmp/prepush_scan.$$ 2>&1; then
    cat /tmp/prepush_scan.$$ >&2
    echo "pre-push: secret-shaped content found in $LABEL — push refused." >&2
    FAILED=1
  fi
  rm -f /tmp/prepush_scan.$$
done

if [ "$FAILED" -ne 0 ]; then
  echo "" >&2
  echo "Rotate the credential, remove it from the commit, and re-push." >&2
  echo "Emergency bypass: git push --no-verify (leaves the secret on the remote)." >&2
  exit 1
fi

[ "$CHECKED" -gt 0 ] && echo "pre-push: secret scan clean ($CHECKED ref(s))."
exit 0
