"""Key-shaped-string scanner for the tree and for `git log --all -p`.

gitleaks / trufflehog are not installed in this environment, so this is a
purpose-written substitute: fixed high-signal prefixes plus a Shannon-entropy
check on quoted values. It prints the file, line and *type* only — never the
matched value.

    python3 docs/security/review/tool-output/scan_secrets.py tree
    python3 docs/security/review/tool-output/scan_secrets.py history
"""

from __future__ import annotations

import math
import re
import subprocess
import sys
from collections import Counter

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("aws_access_key_id", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("aws_secret", re.compile(r"(?i)aws_secret_access_key\s*[=:]\s*\S{20,}")),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("github_oauth", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("slack", re.compile(r"\bxox[abpsr]-[A-Za-z0-9-]{10,}\b")),
    ("openai", re.compile(r"\bsk-(proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("paystack_live", re.compile(r"\bsk_live_[A-Za-z0-9]{20,}\b")),
    ("resend", re.compile(r"\bre_[A-Za-z0-9]{20,}\b")),
    ("private_key", re.compile(r"-----BEGIN (RSA |EC |OPENSSH |PGP )?PRIVATE KEY")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("tcdn_api_key", re.compile(r"\btcdn_[A-Za-z0-9]{20,}\b")),
    ("tcdn_ai_key", re.compile(r"\btcdn_ai_[A-Za-z0-9]{20,}\b")),
    ("supabase_jwt_secret", re.compile(r"(?i)supabase.*(jwt|secret).*[=:]\s*\S{20,}")),
    ("generic_assignment", re.compile(
        r"(?i)(api[_-]?key|secret|token|password|passwd)\s*[=:]\s*[\"']([^\"'\s]{16,})[\"']"
    )),
]

ALLOW = re.compile(
    r"(?i)(example|placeholder|dummy|fake|test|sample|change[-_]?me|"
    r"your[-_]?|xxx+|<[a-z_]+>|\.\.\.|redacted|minioadmin|\$\{)"
)

SECRETISH = re.compile(r"(?i)(secret|token|key|password|passwd|credential)")


def entropy(s: str) -> float:
    if not s:
        return 0.0
    counts = Counter(s)
    return -sum((c / len(s)) * math.log2(c / len(s)) for c in counts.values())


def scan_line(line: str) -> list[str]:
    hits = []
    for name, pattern in PATTERNS:
        for match in pattern.finditer(line):
            value = match.group(0)
            if name == "generic_assignment":
                value = match.group(2)
                # Only interesting when the variable name is secret-ish and the
                # value does not look like a path, env reference or prose.
                if not SECRETISH.search(match.group(1)):
                    continue
                if "/" in value or "." in value or value.islower():
                    continue
            if ALLOW.search(value) or ALLOW.search(line):
                continue
            if name in ("generic_assignment", "jwt") and entropy(value) < 3.4:
                continue
            hits.append(name)
    return hits


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "tree"
    totals: Counter[str] = Counter()
    if mode == "tree":
        files = subprocess.run(
            ["git", "ls-files"], capture_output=True, text=True, check=True
        ).stdout.split()
        for path in files:
            try:
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    for lineno, line in enumerate(fh, 1):
                        for hit in scan_line(line):
                            totals[hit] += 1
                            print(f"{path}:{lineno}: {hit}")
            except (OSError, UnicodeError):
                continue
    else:
        diff = subprocess.run(
            ["git", "log", "--all", "-p", "--no-color"],
            capture_output=True,
            text=True,
            check=True,
            errors="ignore",
        ).stdout
        path = "?"
        lineno = 0
        for line in diff.splitlines():
            m = re.match(r"^\+\+\+ b/(.*)$", line)
            if m:
                path, lineno = m.group(1), 0
                continue
            if line.startswith("+"):
                lineno += 1
                for hit in scan_line(line[1:]):
                    totals[hit] += 1
                    print(f"{path}:~{lineno}: {hit}")
    print(f"\n{mode} scan: {sum(totals.values())} hits across {len(totals)} types")
    for name, count in sorted(totals.items()):
        print(f"  {name}: {count}")


if __name__ == "__main__":
    main()
