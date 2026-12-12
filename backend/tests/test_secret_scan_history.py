"""The secret gate must scan the object graph, not the checked-out tree.

A stash-shaped commit carries extra parents (index + untracked files). A file
can therefore be reachable from a branch while being absent from that branch's
tip tree — `git diff --name-only` and any tree walk never see it. This was not
hypothetical: `paused/mail-compose` was a pushed stash commit whose
untracked-files parent held deploy/mailflare/.credentials, and the tree-scoped
scanner reported the branch clean.

These tests build that shape with plumbing commands and assert the scanner
fails on it.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNER = REPO_ROOT / "backend" / "scripts" / "secret_scan.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or not SCANNER.exists(),
    reason="git or backend/scripts/secret_scan.sh unavailable",
)


def _git(repo: Path, *args: str, input_text: str | None = None) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        input=input_text,
    ).stdout.strip()


def _init(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "backend" / "scripts").mkdir(parents=True)
    shutil.copy2(SCANNER, repo / "backend" / "scripts" / "secret_scan.sh")


def _commit(repo: Path, name: str, body: str, message: str) -> str:
    (repo / name).write_text(body)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _tree_with_secret(repo: Path, secret: str) -> str:
    """Build a tree holding deploy/mailflare/.credentials with `secret` in it."""
    blob = _git(repo, "hash-object", "-w", "--stdin", input_text=secret + "\n")
    leaf = _git(repo, "mktree", input_text=f"100644 blob {blob}\t.credentials\n")
    mailflare = _git(repo, "mktree", input_text=f"040000 tree {leaf}\tmailflare\n")
    return _git(repo, "mktree", input_text=f"040000 tree {mailflare}\tdeploy\n")


def _stash_shaped_commit(repo: Path, base: str, secret: str) -> str:
    """A commit whose third parent holds the secret, like a stash's untracked set."""
    tip_tree = _git(repo, "rev-parse", f"{base}^{{tree}}")
    index_parent = _git(
        repo, "commit-tree", tip_tree, "-p", base, "-m", "index on main"
    )
    secret_parent = _git(
        repo,
        "commit-tree",
        _tree_with_secret(repo, secret),
        "-m",
        "untracked files on main",
    )
    return _git(
        repo,
        "commit-tree",
        tip_tree,
        "-p",
        base,
        "-p",
        index_parent,
        "-p",
        secret_parent,
        "-m",
        "On main: work paused in a stash-shaped branch",
    )


def _scan(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "backend/scripts/secret_scan.sh", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_secret_only_in_a_stash_parent_is_caught(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    base = _commit(repo, "README.md", "base\n", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    tip = _stash_shaped_commit(repo, base, "ghp_" + "A" * 36)
    _git(repo, "update-ref", "refs/heads/main", tip)
    _git(repo, "checkout", "-q", "main")

    # The blind spot: the file is reachable but not in the tip tree, so a tree
    # walk (what the gate used to do) cannot see it.
    assert "deploy/mailflare/.credentials" not in _git(
        repo, "ls-tree", "-r", "--name-only", "HEAD"
    )

    result = _scan(repo, "origin/main")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "GitHub PAT (classic)" in result.stdout
    assert "deploy/mailflare/.credentials" in result.stdout
    # The finding is reported, the token is not.
    assert "ghp_" + "A" * 36 not in result.stdout


def test_plain_user_password_credential_is_caught_by_shape(tmp_path: Path) -> None:
    """The incident file held no token at all: four lines of identifier:password."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    base = _commit(repo, "README.md", "base\n", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    tip = _stash_shaped_commit(
        repo, base, "mailer@example.invalid:correct-horse-battery"
    )
    _git(repo, "update-ref", "refs/heads/main", tip)
    _git(repo, "checkout", "-q", "main")

    result = _scan(repo, "origin/main")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "credential" in result.stdout.lower()
    assert "correct-horse-battery" not in result.stdout


def test_env_template_placeholders_are_not_flagged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    base = _commit(repo, "README.md", "base\n", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    # The template lands INSIDE the range, so the name-scoped rules really see
    # it; the placeholder value must not be reported as a secret.
    head = _commit(
        repo, ".env.example", "PASSWORD=changeme-please-now\n", "add template"
    )
    _git(repo, "update-ref", "refs/heads/main", head)
    _git(repo, "checkout", "-q", "main")

    result = _scan(repo, "origin/main")
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_clean_range_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    base = _commit(repo, "README.md", "base\n", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    head = _commit(repo, "app.py", "print('hi')\n", "add app")
    _git(repo, "update-ref", "refs/heads/main", head)
    _git(repo, "checkout", "-q", "main")

    result = _scan(repo, "origin/main")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Secret scan clean" in result.stdout


def test_secret_in_a_normal_diff_is_still_caught(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    base = _commit(repo, "README.md", "base\n", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    head = _commit(repo, "leak.txt", "token = ghp_" + "B" * 36 + "\n", "leak")
    _git(repo, "update-ref", "refs/heads/main", head)
    _git(repo, "checkout", "-q", "main")

    result = _scan(repo, "origin/main")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "GitHub PAT (classic)" in result.stdout
    assert "ghp_" + "B" * 36 not in result.stdout
