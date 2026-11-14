"""Every action a workflow runs must be pinned to a commit SHA.

A tag (``actions/checkout@v7``) is a mutable ref: whoever controls the action's
repository can move it to different code, and every workflow using it runs that
code with this repository's token. A SHA cannot be moved.

These tests read the committed workflow files, so an action added later with a
tag fails here rather than in a later supply-chain incident. Dependabot-style
bumps are fine — they change the SHA and its trailing version comment.
"""

from __future__ import annotations

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

#: `uses: owner/repo@ref` or `uses: owner/repo/path@ref`, optionally prefixed
#: with `- ` for list items. Local actions (`./…`) and docker images have no
#: remote ref to pin.
_USES = re.compile(r"^\s*-?\s*uses:\s*(?P<ref>\S+)", re.MULTILINE)


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    assert files, f"no workflow files found under {WORKFLOWS}"
    return files


def test_workflow_directory_is_where_we_expect():
    assert WORKFLOWS.is_dir(), WORKFLOWS


def test_every_action_is_pinned_to_a_commit_sha():
    mutable: list[str] = []
    pinned = 0
    for path in _workflow_files():
        for match in _USES.finditer(path.read_text()):
            ref = match.group("ref")
            if ref.startswith("./") or ref.startswith("docker://"):
                continue
            _, _, version = ref.partition("@")
            if re.fullmatch(r"[0-9a-f]{40}", version):
                pinned += 1
            else:
                mutable.append(f"{path.name}: {ref}")
    assert not mutable, "unpinned action refs (move tags to a commit SHA):\n" + "\n".join(
        mutable
    )
    assert pinned >= 30, f"only {pinned} pinned action references found"


def test_the_version_is_still_recorded_next_to_the_sha():
    """A SHA alone is unreadable; each pin keeps ``# vN`` so bumps are reviewable."""
    missing: list[str] = []
    for path in _workflow_files():
        for line in path.read_text().splitlines():
            match = re.match(r"^\s*-?\s*uses:\s*(\S+)@([0-9a-f]{40})\s*(#.*)?$", line)
            if match and not match.group(3):
                missing.append(f"{path.name}: {line.strip()}")
    assert not missing, "pinned refs without a version comment:\n" + "\n".join(missing)
