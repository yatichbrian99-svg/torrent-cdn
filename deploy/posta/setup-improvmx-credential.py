#!/usr/bin/env python3
"""Capture the ImprovMX SMTP credential locally — no secret ever reaches chat,
argv, a log, or a git-tracked file.

Run this yourself, in your own terminal, from anywhere in this repo:

    python3 deploy/posta/setup-improvmx-credential.py

It will:
  1. print the relay it is about to configure (host/port/encryption/username),
  2. prompt for the password twice with hidden input (getpass, no echo),
  3. write POSTA_SYSTEM_SMTP_* into deploy/posta/.env,
  4. write Mailflare's outbound SMTP_URL (587 + STARTTLS) into
     deploy/mailflare/.env.docker, URL-encoding the credential,
  5. re-assert 0600 on both files and prove they are git-ignored.

Nothing is restarted and no API call is made here; run
deploy/posta/attach-improvmx-relay.py afterwards.

Exit codes: 0 written, 1 environment/guard failure, 2 bad input.
"""

from __future__ import annotations

import getpass
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
POSTA_ENV = REPO / "deploy" / "posta" / ".env"
MAILFLARE_ENV = REPO / "deploy" / "mailflare" / ".env.docker"

# Confirmed selected relay. 587 + STARTTLS is the preferred form: Mailflare's
# documented `smtp://` URL means STARTTLS, `smtps://` means implicit 465.
RELAY_HOST = "smtp.improvmx.com"
RELAY_PORT = "587"
RELAY_USER = "support@torrentcdn.store"
RELAY_FROM = "support@torrentcdn.store"
RELAY_ENCRYPTION = "starttls"

# The charset is deliberately conservative so the value survives docker compose
# env_file parsing, godotenv parsing and URL encoding unchanged: no whitespace,
# '#', '$', quotes or backslashes. ImprovMX lets you choose the password.
PW_RE = re.compile(r"^[A-Za-z0-9._~!@%^&*+=:/-]{8,128}$")

POSTA_KEYS = {
    "POSTA_SYSTEM_SMTP_HOST": RELAY_HOST,
    "POSTA_SYSTEM_SMTP_PORT": RELAY_PORT,
    "POSTA_SYSTEM_SMTP_USERNAME": RELAY_USER,
    "POSTA_SYSTEM_SMTP_FROM": RELAY_FROM,
    "POSTA_SYSTEM_SMTP_ENCRYPTION": RELAY_ENCRYPTION,
}

MAILFLARE_COMMENT = (
    "# Outbound: ImprovMX SMTP relay, 587 + STARTTLS (`smtp://` = STARTTLS,\n"
    "# `smtps://` = implicit TLS on 465). Written by\n"
    "# deploy/posta/setup-improvmx-credential.py; credential is URL-encoded.\n"
)


def fail(message: str, code: int = 1) -> "NoReturn":
    print(f"\n  STOP: {message}\n", file=sys.stderr)
    raise SystemExit(code)


def url_encode(value: str) -> str:
    out = []
    for byte in value.encode("utf-8"):
        char = chr(byte)
        if char.isalnum() and byte < 0x80 or char in "-._~":
            out.append(char)
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def read_lines(path: Path) -> list[str]:
    if not path.exists():
        fail(f"{path.relative_to(REPO)} does not exist — build the local stack first.")
    return path.read_text(encoding="utf-8").splitlines(keepends=True)


def get_value(lines: list[str], key: str) -> str:
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=(.*)$")
    for line in lines:
        match = pattern.match(line)
        if match:
            return match.group(1).strip().strip('"').strip("'")
    return ""


def set_value(lines: list[str], key: str, value: str) -> list[str]:
    pattern = re.compile(rf"^\s*(#\s*)?{re.escape(key)}\s*=")
    out: list[str] = []
    replaced = False
    for line in lines:
        if pattern.match(line):
            if not replaced:
                out.append(f"{key}={value}\n")
                replaced = True
            continue
        out.append(line)
    if not replaced:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append(f"{key}={value}\n")
    return out


def write_private(path: Path, lines: list[str]) -> None:
    """Atomic write, created 0600 before any content is written."""
    directory = path.parent
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=".tmp-env-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(lines)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
    os.chmod(path, 0o600)


def assert_ignored_and_untracked(path: Path) -> None:
    rel = str(path.relative_to(REPO))
    ignored = subprocess.run(
        ["git", "-C", str(REPO), "check-ignore", "-q", "--", rel], check=False
    )
    if ignored.returncode != 0:
        fail(f"{rel} is NOT git-ignored — refusing to write a credential there.")
    tracked = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "--error-unmatch", "--", rel],
        check=False,
        capture_output=True,
    )
    if tracked.returncode == 0:
        fail(f"{rel} is tracked by git — refusing to write a credential there.")


def main() -> int:
    if not (sys.stdin.isatty() and os.path.exists("/dev/tty")):
        fail(
            "no interactive terminal. The hidden prompt needs a real TTY; run this "
            "script yourself in your terminal, not through a pipe or CI.",
            1,
        )

    assert_ignored_and_untracked(POSTA_ENV)
    assert_ignored_and_untracked(MAILFLARE_ENV)

    posta_lines = read_lines(POSTA_ENV)
    mailflare_lines = read_lines(MAILFLARE_ENV)

    print("ImprovMX SMTP relay — local configuration")
    print("-----------------------------------------")
    print(f"  host        : {RELAY_HOST}:{RELAY_PORT}")
    print(f"  encryption  : {RELAY_ENCRYPTION.upper()} (STARTTLS upgrade before AUTH)")
    print(f"  username    : {RELAY_USER}")
    print(f"  from        : {RELAY_FROM}")
    print()
    print("  target files (both git-ignored, mode 0600):")
    print(f"    {POSTA_ENV.relative_to(REPO)}")
    print(f"    {MAILFLARE_ENV.relative_to(REPO)}")
    print()

    existing = get_value(posta_lines, "POSTA_SYSTEM_SMTP_PASSWORD")
    if existing:
        answer = input(
            "A password is already stored for this relay. Type 'replace' to overwrite it: "
        ).strip()
        if answer != "replace":
            fail("existing credential left untouched.")

    print("Create the credential in the ImprovMX dashboard first")
    print("(domain → settings → SMTP Credentials → alias "
          f"{RELAY_USER}).")
    print("Input is hidden: nothing you type is echoed.\n")

    password = getpass.getpass("ImprovMX SMTP password: ")
    if not password:
        fail("empty password — nothing written.", 2)
    if password != password.strip():
        fail("password starts or ends with whitespace — nothing written.", 2)
    if not PW_RE.match(password):
        fail(
            "password contains a character this flow cannot store unambiguously "
            "inside an env file (allowed: letters, digits, and . _ ~ ! @ % ^ & * + = : / -). "
            "Set an ImprovMX credential password using only those characters, then "
            "re-run. Nothing was written.",
            2,
        )
    confirm = getpass.getpass("Repeat the password: ")
    if confirm != password:
        fail("passwords did not match — nothing written.", 2)
    del confirm

    for key, value in POSTA_KEYS.items():
        posta_lines = set_value(posta_lines, key, value)
    posta_lines = set_value(posta_lines, "POSTA_SYSTEM_SMTP_PASSWORD", password)

    smtp_url = (
        f"smtp://{url_encode(RELAY_USER)}:{url_encode(password)}"
        f"@{RELAY_HOST}:{RELAY_PORT}"
    )

    # Replace the stale "intentionally unset" block with the real value.
    start = None
    end = None
    url_pattern = re.compile(r"^\s*#?\s*SMTP_URL\s*=")
    for index, line in enumerate(mailflare_lines):
        if start is None and line.startswith("# Outbound:"):
            start = index
        if url_pattern.match(line):
            end = index
    if end is not None:
        mailflare_lines = (
            mailflare_lines[: start if start is not None else end]
            + [MAILFLARE_COMMENT, f"SMTP_URL={smtp_url}\n"]
            + mailflare_lines[end + 1 :]
        )
    else:
        mailflare_lines = set_value(mailflare_lines, "SMTP_URL", smtp_url)

    write_private(POSTA_ENV, posta_lines)
    write_private(MAILFLARE_ENV, mailflare_lines)

    del password, smtp_url

    print("\n  Written (values below are the non-secret ones only):")
    for key, value in POSTA_KEYS.items():
        print(f"    {key}={value}")
    print("    POSTA_SYSTEM_SMTP_PASSWORD=<stored, hidden — even a hash of it is not printed>")
    print(f"    {MAILFLARE_ENV.relative_to(REPO)}: SMTP_URL=<stored, redacted>")
    for path in (POSTA_ENV, MAILFLARE_ENV):
        mode = oct(path.stat().st_mode & 0o777)
        print(f"    {path.relative_to(REPO)} mode={mode}")
    print("\n  Next: python3 deploy/posta/attach-improvmx-relay.py")
    print("  (restarts posta/post-worker/mailflare only, then validates via the API)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
