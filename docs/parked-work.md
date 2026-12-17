# Parked work

Work that is paused but not finished belongs in one of these places — never on
a branch of this repository.

- A **private branch on a private fork**, or
- a **patch file outside the repository** (`git format-patch`, then move it to
  `~/patches/`), or
- a **local commit you do not push**, with the worktree files ignored by name.

## Why

On 2026-11-28 an audit found `deploy/mailflare/.credentials` reachable from the
pushed branch `paused/mail-compose`. The branch was a **pushed stash commit**:
`git stash create`-style commits carry three parents (base, index, untracked
files), and pushing one publishes the untracked-files parent too. Nobody
looking at the branch page saw the file, because no tree in the branch tip
mentions it — but `git rev-list --objects` walks parents, and a cloner got it.

The gate did not catch it either: `secret_scan.sh` compared the file list of
`tip` against the base, and the file was not in `tip` at all. That gate now
reads the object graph (`git rev-list --objects <merge-base>..HEAD`), which
follows every parent, and the nightly CI run scans every blob reachable from
every remote branch.

## If you must stash

`git stash push` into the local stash stack is fine — stashes are local refs
and are not pushed. Pushing a stash *as a branch* is what leaked. If you need a
remote copy of paused work, push a normal commit that contains only the files
you intend to publish, on a private branch, and check
`git rev-list --objects <branch> | grep -i credential` before you push.

## Before any push

`scripts/prepush_secret_scan.sh` scans the objects a push would transmit and
refuses on a finding. Install it once:

```bash
cp scripts/prepush_secret_scan.sh .git/hooks/pre-push
chmod +x .git/hooks/pre-push
```
