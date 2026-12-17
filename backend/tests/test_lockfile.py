"""V-04: the image must install what was audited.

`requirements.lock` / `requirements-dev.lock` are pip-compile output with a hash
for every distribution, and the Dockerfile + CI install with `--require-hashes`.
Two things can silently break that:

* a requirement added to `requirements.txt` and never compiled into the lock
  (CI and the image keep installing the old set — a *missing* package fails the
  build, but a *widened range* does not);
* an entry losing its hashes, which turns `--require-hashes` into an error at
  build time rather than here.

`scripts/check_lockfile.py` is the gate; these tests pin its verdict on the real
files and on synthetic drift, because a checker that passes everything is worse
than no checker.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "scripts"))

import check_lockfile

RUNTIME_LOCK = BACKEND / "requirements.lock"
TOKENIZER_LOCK = BACKEND / "requirements-tokenizers.lock"
DEV_LOCK = BACKEND / "requirements-dev.lock"


class TestTheCommittedLockfiles:
    def test_the_runtime_lock_agrees_with_requirements(self):
        problems = check_lockfile.check(
            BACKEND / "requirements.txt", RUNTIME_LOCK, TOKENIZER_LOCK
        )
        assert problems == [], problems

    def test_the_dev_lock_agrees_with_requirements_dev(self):
        # The tokenizer extra belongs to requirements.txt; checking the dev
        # lock must not demand that openai/ruff/mypy lock it.
        problems = check_lockfile.check(
            BACKEND / "requirements-dev.txt",
            DEV_LOCK,
            TOKENIZER_LOCK,
            extra_requirements=BACKEND / "requirements.txt",
        )
        assert problems == [], problems

    def test_the_tokenizer_extra_is_checked_against_runtime_not_dev(self):
        problems = check_lockfile.check(
            BACKEND / "requirements-dev.txt", DEV_LOCK, TOKENIZER_LOCK
        )
        assert any("tokenizers" in p and "requirements-dev.txt" in p for p in problems)
        problems = check_lockfile.check(
            BACKEND / "requirements-dev.txt",
            DEV_LOCK,
            TOKENIZER_LOCK,
            extra_requirements=BACKEND / "requirements.txt",
        )
        assert problems == [], problems

    def test_the_tokenizer_lives_only_in_the_no_deps_lock(self):
        """K5b: the image installs tokenizers alone, not its unused Hub closure."""
        main, _ = check_lockfile.parse_lock(RUNTIME_LOCK)
        extra, extra_hashes = check_lockfile.parse_lock(TOKENIZER_LOCK)
        assert extra == {"tokenizers": "0.23.3"}
        assert "tokenizers" not in main
        assert all(count >= 1 for count in extra_hashes.values())
        # The closure tokenizers declares but does not import must not be left
        # in the main lock: --no-deps makes it unreachable, and keeping it would
        # ship nine packages no code path uses.
        for dropped in (
            "huggingface-hub",
            "httpx2",
            "httpcore2",
            "hf-xet",
            "fsspec",
            "filelock",
            "pyyaml",
            "tqdm",
            "truststore",
        ):
            assert dropped not in main, dropped

    def test_torrentool_stays_at_the_infohash_compatible_version(self):
        versions, _ = check_lockfile.parse_lock(RUNTIME_LOCK)
        # 1.3.0 changes the piece-length rule and therefore every infohash.
        assert versions["torrentool"] == "1.2.0"

    def test_every_locked_package_carries_a_hash(self):
        _, hashes = check_lockfile.parse_lock(RUNTIME_LOCK)
        assert hashes
        assert all(count >= 1 for count in hashes.values()), [
            name for name, count in hashes.items() if count < 1
        ]


class TestDriftIsCaught:
    """Negative cases: each of these is a real way the lock goes stale."""

    def _write(self, tmp_path: Path, name: str, body: str) -> Path:
        path = tmp_path / name
        path.write_text(body)
        return path

    def test_a_requirement_missing_from_the_lock_is_reported(self, tmp_path):
        reqs = self._write(
            tmp_path, "requirements.txt", "fastapi>=0.104.1\nhttpx>=0.25.2\n"
        )
        lock = self._write(
            tmp_path,
            "requirements.lock",
            "fastapi==0.115.0 \\\n    --hash=sha256:" + "a" * 64 + "\n",
        )
        problems = check_lockfile.check(reqs, lock)
        assert any("httpx" in p and "missing" in p for p in problems), problems

    def test_a_locked_version_outside_the_range_is_reported(self, tmp_path):
        reqs = self._write(tmp_path, "requirements.txt", "httpx>=0.26\n")
        lock = self._write(
            tmp_path,
            "requirements.lock",
            "httpx==0.25.2 \\\n    --hash=sha256:" + "b" * 64 + "\n",
        )
        problems = check_lockfile.check(reqs, lock)
        assert any("does not satisfy" in p for p in problems), problems

    def test_an_unhashed_entry_is_reported(self, tmp_path):
        reqs = self._write(tmp_path, "requirements.txt", "httpx>=0.25\n")
        lock = self._write(tmp_path, "requirements.lock", "httpx==0.27.0\n")
        problems = check_lockfile.check(reqs, lock)
        assert any("no --hash" in p for p in problems), problems

    def test_a_moved_torrentool_pin_is_reported(self, tmp_path):
        reqs = self._write(tmp_path, "requirements.txt", "torrentool==1.3.0\n")
        lock = self._write(
            tmp_path,
            "requirements.lock",
            "torrentool==1.3.0 \\\n    --hash=sha256:" + "c" * 64 + "\n",
        )
        problems = check_lockfile.check(reqs, lock)
        assert any("torrentool" in p for p in problems), problems

    def test_an_empty_lock_is_reported(self, tmp_path):
        reqs = self._write(tmp_path, "requirements.txt", "# nothing\n")
        lock = self._write(tmp_path, "requirements.lock", "")
        problems = check_lockfile.check(reqs, lock)
        assert problems

    def test_an_extra_lock_package_not_in_requirements_is_reported(self, tmp_path):
        """The no-deps lock may narrow the image, never add to it."""
        reqs = self._write(tmp_path, "requirements.txt", "httpx>=0.25\n")
        lock = self._write(
            tmp_path,
            "requirements.lock",
            "httpx==0.28.1 \\\n    --hash=sha256:" + "d" * 64 + "\n",
        )
        extra = self._write(
            tmp_path,
            "extra.lock",
            "left-pad==1.0.0 \\\n    --hash=sha256:" + "e" * 64 + "\n",
        )
        problems = check_lockfile.check(reqs, lock, extra)
        assert any("not in requirements.txt" in p for p in problems), problems

    def test_a_package_in_both_locks_is_reported(self, tmp_path):
        reqs = self._write(tmp_path, "requirements.txt", "httpx>=0.25\n")
        entry = "httpx==0.28.1 \\\n    --hash=sha256:" + "f" * 64 + "\n"
        lock = self._write(tmp_path, "requirements.lock", entry)
        extra = self._write(tmp_path, "extra.lock", entry)
        problems = check_lockfile.check(reqs, lock, extra)
        assert any("in both" in p for p in problems), problems

    def test_a_requirement_only_in_a_missing_extra_lock_is_reported(self, tmp_path):
        reqs = self._write(tmp_path, "requirements.txt", "tokenizers==0.23.3\n")
        lock = self._write(tmp_path, "requirements.lock", "")
        extra = self._write(tmp_path, "extra.lock", "")
        problems = check_lockfile.check(reqs, lock, extra)
        assert any("tokenizers" in p for p in problems), problems


class TestMarkerAndCommentHandling:
    def test_comments_and_environment_markers_are_ignored(self, tmp_path):
        reqs = tmp_path / "requirements.txt"
        reqs.write_text(
            "# a comment naming httpx>=99 should not count\n"
            "fastapi>=0.104.1  # trailing comment\n"
            'tomli>=2.0.0; python_version < "3.11"\n'
        )
        wanted = check_lockfile.parse_requirements(reqs)
        assert set(wanted) == {"fastapi", "tomli"}
        assert wanted["fastapi"] == ">=0.104.1"

    def test_pip_options_are_skipped(self, tmp_path):
        reqs = tmp_path / "requirements.txt"
        reqs.write_text(
            "-r other.txt\n--index-url https://example.invalid\nhttpx>=0.25\n"
        )
        assert set(check_lockfile.parse_requirements(reqs)) == {"httpx"}


@pytest.mark.parametrize("lock_path", [RUNTIME_LOCK, DEV_LOCK])
def test_lock_headers_name_the_compiled_python(lock_path):
    """The lock must record the interpreter it was compiled with: a lock built
    on 3.12 is not the artefact the 3.11.9 image installs."""
    text = lock_path.read_text()
    assert "pip-compile with Python 3.11" in text, lock_path.name
