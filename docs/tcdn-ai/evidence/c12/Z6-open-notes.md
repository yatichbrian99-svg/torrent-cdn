# C12/Z6 — STATE update, open notes, gitleaks owner list, npm advisory

## gitleaks "unknown" finding — owner list (no secret content)

From the C11 `gitleaks --all-refs` scan: 4 findings on reachable refs + 1 in a
dangling/old commit; 3 are test fixtures, 1 duplicate, and **1 unknown** at
`deploy/mailflare/.credentials` (stash-only + untracked; value not reproduced
here, by rule). Owner list:

| item | owner (role) | action | done when |
| --- | --- | --- | --- |
| Rotate credentials that were ever stored in `deploy/mailflare/.credentials` (provider secret; do not paste it) | repo owner (`yatichbrian99-svg`) / provider account owner | confirm whether the credential is live; rotate at the provider; update deployed env only through the approved secret store | rotation confirmation recorded (no secret content) and old value revoked |
| Purge unreachable/dangling git objects containing the credential | repo owner (`yatichbrian99-svg`) | open a GitHub Support request (text below) for object purge; do not rewrite shared history without owner approval | GitHub Support confirms purge; `gitleaks --all-refs` / `git fsck` show no finding in unreachable objects |
| Confirm local untracked/stash copy | operator who created the stash | delete the stashed/untracked file copy after rotation; never copy it into chat/logs | local `git stash list` / worktree has no such file; new `gitleaks` scan clean |
| Verify repository and fork caches | security reviewer | re-run `gitleaks --all-refs` and confirm 0 findings for this path after purge | scan log attached (no secret content) |

### GitHub Support purge request text (no secret content)

> Repository: `yatichbrian99-svg/torrent-cdn`.
> Please purge unreachable/dangling git objects and cached copies containing a
> credential file that was committed only to an old/dangling revision (path:
> `deploy/mailflare/.credentials`; the affected commits are the unreachable
> ones identified by our `gitleaks --all-refs` report, SHAs available on
> request; no secret contents are included in this request). The credential has
> been/will be rotated by the owner. Please confirm when the unreachable objects
> have been removed from the repository object database, PR refs, and caches.

Do not include the secret value, file contents, or raw credential in the
support request.

## dependency-audit npm moderate advisory

* Package: `semver` **7.8.5** in `frontend/package-lock.json` (`node_modules/semver`).
* Advisory: **GHSA-rfgr-cjwv-66j6** (`semver` ReDoS in range parsing; affected
  `>=7.0.0 <7.8.6`; patched `7.8.6`). Reported by `dependency-audit` as the one
  new moderate advisory beyond the baseline.
* Reachability: transitive runtime dependency via `sharp`/`node-abi`, and dev
  via `patch-package`/`make-dir`; the ranges passed in these paths are internal
  constants/build inputs, not untrusted client input, so it is not reachable
  from an attacker-controlled range in this app; still fixed below.
* Lockfile-only fix applied: `npm update semver --package-lock-only --ignore-scripts`
  in `frontend/` changed only the three `semver` fields (`version` 7.8.5 -> 7.8.6,
  `resolved`, `integrity`); `npm audit` reported **0 vulnerabilities** (verified
  first in `/tmp/fe-lock-test` and re-applied in the worktree; log
  `/home/yatich/c12-evidence/npm-update.log`). No baseline regeneration.

## Open notes added to C10_FINAL.md

See the `C12 open notes` section in `docs/tcdn-ai/C10_FINAL.md`; `STATE.md`
updated with the C12 tip and the external CI blocker.
