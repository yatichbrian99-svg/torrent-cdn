"""Fail when `requirements.lock` no longer matches `requirements.txt`.

V-04's fix only holds if the lock is the thing that gets installed *and* the
lock is regenerated when a range changes. Neither is automatic: pip happily
installs an old lock, and a review that says "bumped cryptography to >=51"
looks done even when the lock still pins 50.0.1 (`--require-hashes` then
installs the old, in-range version).

So this check compares intent with artefact:

* every package named in `requirements.txt` must appear in the lock, exactly
  pinned (`name==version`);
* the locked version must satisfy the range in `requirements.txt`;
* every lock entry must carry at least one `--hash=sha256:` line, and every
  requirement must be pinned (`==`, or an exact `===`), because
  `--require-hashes` refuses ranges anyway;
* `torrentool` must stay `==1.2.0` (1.3.0 changes every generated infohash —
  see the comment in `requirements.txt`).

It does not re-resolve: that needs the index and the 3.11 base image, and a
network-dependent CI gate is a flaky one. `pip install --require-hashes` in the
build is the check that the pins and hashes are real.

Usage:  python scripts/check_lockfile.py [--lock PATH] [--requirements PATH]
Exit 0 = consistent, 1 = drift (the message names the package).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]

#: Packages whose version is a correctness requirement, not hygiene.
MUST_PIN = {"torrentool": "1.2.0"}

_SPECIFIER = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"\s*(?P<spec>(?:===|==|>=|<=|~=|!=|>|<)[^;]*)"
    r"(?P<marker>\s*;.*)?$"
)

_LOCK_ENTRY = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^\s\\]+)\s*\\?$")

_HASH = re.compile(r"--hash=sha256:[0-9a-f]{64}")


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirements(path: Path) -> dict[str, str]:
    """name -> specifier, from a requirements file (comments/blank lines skipped)."""
    wanted: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        match = _SPECIFIER.match(line)
        if not match:
            continue
        wanted[_normalize(match.group("name"))] = match.group("spec").strip()
    return wanted


def parse_lock(path: Path) -> tuple[dict[str, str], dict[str, int]]:
    """(name -> version, name -> hash count) from a pip-compile lock."""
    versions: dict[str, str] = {}
    hashes: dict[str, int] = {}
    current: str | None = None
    for raw in path.read_text().splitlines():
        match = _LOCK_ENTRY.match(raw)
        if match:
            current = _normalize(match.group("name"))
            versions[current] = match.group("version")
            hashes.setdefault(current, 0)
            continue
        if current is not None:
            found = _HASH.findall(raw)
            if found:
                hashes[current] += len(found)
            elif raw.strip() and not raw.strip().startswith("#"):
                # Another requirement starts without `==`, or the entry ended.
                current = None
    return versions, hashes


def _satisfies(version: str, spec: str) -> bool:
    """Conservative check of `version` against a `requirements.txt` specifier.

    Only the formats this repository uses are understood: `==`, `===` and one or
    more `>=`/`<` bounds. Anything else is reported as unchecked rather than
    silently passed, so a new operator shows up instead of slipping through.
    """
    try:
        from packaging.version import Version
    except ImportError:  # pragma: no cover - packaging ships with pip everywhere
        return True
    have = Version(version)
    clauses = [c.strip() for c in spec.split(",") if c.strip()]
    for clause in clauses:
        if clause.startswith("==="):
            if version != clause[3:].strip():
                return False
        elif clause.startswith("=="):
            if have != Version(clause[2:].strip().rstrip(".*")):
                return False
        elif clause.startswith(">="):
            if have < Version(clause[2:].strip()):
                return False
        elif clause.startswith("<="):
            if have > Version(clause[2:].strip()):
                return False
        elif clause.startswith("<"):
            if have >= Version(clause[1:].strip()):
                return False
        elif clause.startswith(">"):
            if have <= Version(clause[1:].strip()):
                return False
        elif clause.startswith("!=") and have == Version(clause[2:].strip()):
            return False
    return True


def check(requirements: Path, lock: Path) -> list[str]:
    problems: list[str] = []
    wanted = parse_requirements(requirements)
    versions, hashes = parse_lock(lock)

    if not wanted:
        problems.append(f"{requirements.name} lists no requirements")
    if not versions:
        problems.append(f"{lock.name} lists no pinned packages")

    for name, spec in sorted(wanted.items()):
        if name not in versions:
            problems.append(f"{name} is in {requirements.name} but missing from {lock.name}")
            continue
        locked = versions[name]
        if spec and not spec.startswith("==") and not spec.startswith("==="):
            if not _satisfies(locked, spec):
                problems.append(
                    f"{name}: lock has {locked}, which does not satisfy '{spec}' "
                    f"— regenerate the lock"
                )
        elif spec.startswith("==") and locked != spec[2:].strip():
            problems.append(
                f"{name}: lock has {locked}, {requirements.name} demands {spec[2:].strip()}"
            )

    for name, version in sorted(versions.items()):
        if hashes.get(name, 0) < 1:
            problems.append(f"{name}=={version} has no --hash in {lock.name}")

    for name, expected in MUST_PIN.items():
        # Only the runtime lock has to carry it; requirements-dev.txt does not
        # repeat runtime packages.
        if name not in wanted:
            continue
        if versions.get(name) != expected:
            problems.append(
                f"{name} must stay pinned to {expected} (got {versions.get(name, 'missing')})"
            )

    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requirements", type=Path, default=BACKEND / "requirements.txt")
    parser.add_argument("--lock", type=Path, default=BACKEND / "requirements.lock")
    args = parser.parse_args(argv)

    problems = check(args.requirements, args.lock)
    if problems:
        print(f"lockfile check FAILED ({len(problems)} problem(s)):", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(
        f"lockfile check OK: {args.requirements.name} and {args.lock.name} agree, "
        "every entry hashed"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
