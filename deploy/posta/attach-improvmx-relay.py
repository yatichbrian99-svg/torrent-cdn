#!/usr/bin/env python3
"""Attach the ImprovMX relay to Posta workspace 1 and validate it.

Run after deploy/posta/setup-improvmx-credential.py has stored the credential:

    python3 deploy/posta/attach-improvmx-relay.py                 # attach + validate
    python3 deploy/posta/attach-improvmx-relay.py --send-to you@example.com

The SMTP password is read from deploy/posta/.env inside this process, sent to
Posta over the loopback API in a request body (never argv, never a URL), and
redacted from every line this script prints.

Steps, each skipped if already true:
  1. recreate only `posta`, `posta-worker` and `mailflare` so they read the new env
  2. wait for Posta /healthz
  3. create the workspace-1 SMTP server for smtp.improvmx.com (Posta validates
     the connection as it stores the row) and delete it again if validation
     failed — no dead row is left behind
  4. POST /smtp-servers/{id}/test
  5. optional: one controlled send through the API + status polling

Exit codes: 0 ok, 1 validation/send failure, 2 missing credential or config.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
POSTA_ENV = REPO / "deploy" / "posta" / ".env"
ROOT_ENV = REPO / ".env"
POSTA_COMPOSE = REPO / "deploy" / "posta" / "docker-compose.yml"
MAILFLARE_COMPOSE = REPO / "deploy" / "mailflare" / "docker-compose.yml"

MAILFLARE_ENV = REPO / "deploy" / "mailflare" / ".env.docker"

RELAY_HOST = "smtp.improvmx.com"
RELAY_PORT = 587
RELAY_USER = "support@torrentcdn.store"
RELAY_NAME = "ImprovMX SMTP"

SECRETS: set[str] = set()


def redact(text: str) -> str:
    out = str(text)
    for secret in sorted(SECRETS, key=len, reverse=True):
        if secret:
            out = out.replace(secret, "<redacted>")
    out = re.sub(r"smtps?://[^\s\"']+@", "smtp://<redacted>@", out)
    return out


def say(message: str = "") -> None:
    print(redact(message), flush=True)


def fail(message: str, code: int = 1) -> "NoReturn":
    print(f"\n  FAIL: {redact(message)}\n", file=sys.stderr)
    raise SystemExit(code)


def read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        fail(f"{path.relative_to(REPO)} missing", 2)
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def api(
    base: str,
    method: str,
    path: str,
    token: str,
    workspace: str,
    body: dict | None = None,
    timeout: float = 45.0,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"{base}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "X-Posta-Workspace-Id": workspace,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8", "replace")
        status = exc.code
    try:
        return status, json.loads(payload) if payload.strip() else {}
    except json.JSONDecodeError:
        return status, {"raw": payload}


def compose(project_file: Path, services: list[str]) -> None:
    command = [
        "docker",
        "compose",
        "-f",
        str(project_file),
        "up",
        "-d",
        "--no-deps",
        "--force-recreate",
        *services,
    ]
    say(f"  $ docker compose -f {project_file.relative_to(REPO)} "
        f"up -d --no-deps --force-recreate {' '.join(services)}")
    result = subprocess.run(command, cwd=str(project_file.parent),
                            capture_output=True, text=True, check=False)
    for line in (result.stdout + result.stderr).splitlines():
        if line.strip():
            say(f"    {line}")
    if result.returncode != 0:
        fail("compose recreate failed", 1)


def probe_relay(host: str, port: int) -> dict:
    """Read the greeting and EHLO features. No AUTH, no message, nothing stored."""
    import socket

    result = {"greeting": "", "features": "", "starttls": False, "blocked": False}
    try:
        sock = socket.create_connection((host, port), timeout=20)
    except OSError as exc:
        result["greeting"] = f"connect failed: {type(exc).__name__}: {exc}"
        return result
    try:
        sock.settimeout(20)
        result["greeting"] = sock.recv(2048).decode("utf-8", "replace").strip()
        if result["greeting"].startswith(("5", "4")):
            result["blocked"] = True
            return result
        sock.sendall(b"EHLO torrentcdn.local\r\n")
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n250 " in chunk or chunk.rstrip().endswith(b"250"):
                break
        features = b"".join(chunks).decode("utf-8", "replace")
        result["features"] = " ".join(features.split())
        # Refusals can arrive at the greeting or at EHLO (e.g. 551 blacklist).
        if features.strip()[:1] in ("4", "5"):
            result["blocked"] = True
            return result
        result["starttls"] = "STARTTLS" in features.upper()
        sock.sendall(b"QUIT\r\n")
    except OSError as exc:
        result["features"] = f"probe error: {type(exc).__name__}"
    finally:
        sock.close()
    return result


def wait_health(base: str, deadline_seconds: float = 90.0) -> bool:
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as response:
                if response.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


def run_check(base: str, token: str, workspace: str, posta: dict[str, str]) -> int:
    """Report readiness without changing anything: no restart, no row, no send."""
    host = posta.get("POSTA_SYSTEM_SMTP_HOST", "") or RELAY_HOST
    port = int(posta.get("POSTA_SYSTEM_SMTP_PORT", RELAY_PORT) or RELAY_PORT)
    configured = bool(posta.get("POSTA_SYSTEM_SMTP_PASSWORD"))
    mailflare = read_env(MAILFLARE_ENV) if MAILFLARE_ENV.exists() else {}

    say(f"Relay: {host}:{port}")
    say(f"Encryption: {(posta.get('POSTA_SYSTEM_SMTP_ENCRYPTION') or 'starttls').upper()}")
    say(f"Username: {posta.get('POSTA_SYSTEM_SMTP_USERNAME') or RELAY_USER}")
    say()
    say(f"Credential: {'CONFIGURED' if configured else 'NOT CONFIGURED'}")

    probe = probe_relay(host, port)
    if probe["blocked"]:
        reason = " ".join((probe["greeting"] if probe["greeting"].startswith(("4", "5"))
                           else probe["features"]).split())
        summary = "Spamhaus / current egress IP" if "spamhaus" in reason.lower() \
            else "relay refused the connection"
        say("SMTP preflight: BLOCKED")
        say(f"Reason: {summary}")
        say(f"Relay said: {reason[:220]}")
    elif probe["starttls"]:
        say("SMTP preflight: PASSED (STARTTLS advertised)")
    else:
        say("SMTP preflight: FAILED (relay reachable, STARTTLS not advertised)")
    say()

    row_status = "NOT CREATED"
    if token:
        status, listing = api(base, "GET", "/api/v1/workspaces/current/smtp-servers",
                              token, workspace)
        if status == 200:
            rows = listing.get("data") or []
            mine = next((r for r in rows if r.get("host") == host), None)
            if mine:
                row_status = f"id={mine.get('id')} status={mine.get('status')}"
            else:
                row_status = f"NOT CREATED ({len(rows)} row(s) in workspace {workspace})"
        else:
            row_status = f"unknown (HTTP {status} listing servers)"
    else:
        row_status = "unknown (POSTA_API_KEY missing)"
    say(f"Posta SMTP row: {row_status}")

    smtp_url = mailflare.get("SMTP_URL", "")
    say(f"Mailflare SMTP_URL: {'CONFIGURED (redacted)' if smtp_url else 'NOT CONFIGURED'}")
    say()
    if not configured:
        say("State: READY FOR CREDENTIAL ENTRY / BLOCKED BY EGRESS IP REPUTATION")
        say("Next: python3 deploy/posta/setup-improvmx-credential.py")
    elif probe["blocked"]:
        say("State: CREDENTIAL STORED / BLOCKED BY EGRESS IP REPUTATION")
        say("No Posta row is created while the relay refuses this host.")
    elif probe["starttls"]:
        say("State: READY — run without --check to attach, validate and test")
    else:
        say("State: BLOCKED — relay does not offer STARTTLS")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:9000")
    parser.add_argument("--send-to", default="",
                        help="controlled test recipient; omit to skip the send")
    parser.add_argument("--no-restart", action="store_true")
    parser.add_argument("--check", action="store_true",
                        help="report readiness only: no restart, no row, no send")
    args = parser.parse_args()

    posta = read_env(POSTA_ENV)
    root = read_env(ROOT_ENV)

    host = posta.get("POSTA_SYSTEM_SMTP_HOST", "")
    username = posta.get("POSTA_SYSTEM_SMTP_USERNAME", "")
    password = posta.get("POSTA_SYSTEM_SMTP_PASSWORD", "")
    encryption = posta.get("POSTA_SYSTEM_SMTP_ENCRYPTION", "")
    sender = posta.get("POSTA_SYSTEM_SMTP_FROM", "")

    if password:
        SECRETS.add(password)
        SECRETS.add(urllib.parse.quote(password, safe=""))

    token = root.get("POSTA_API_KEY", "")
    workspace = root.get("POSTA_WORKSPACE_ID", "1")
    base = args.base_url.rstrip("/")

    if args.check:
        return run_check(base, token, workspace, posta)

    if not token:
        fail("POSTA_API_KEY missing from the git-ignored root .env", 2)

    missing = [name for name, value in (
        ("POSTA_SYSTEM_SMTP_HOST", host),
        ("POSTA_SYSTEM_SMTP_USERNAME", username),
        ("POSTA_SYSTEM_SMTP_PASSWORD", password),
        ("POSTA_SYSTEM_SMTP_FROM", sender),
        ("POSTA_SYSTEM_SMTP_ENCRYPTION", encryption),
    ) if not value]
    if missing:
        fail(
            "STOP — no credential stored yet; nothing was restarted, created or "
            "sent. Missing in deploy/posta/.env: "
            + ", ".join(missing)
            + ". Run `python3 deploy/posta/setup-improvmx-credential.py` when you "
              "are ready to store the credential.",
            2,
        )

    say("ImprovMX relay attachment — workspace " + workspace)
    say(f"  relay    : {host}:{posta.get('POSTA_SYSTEM_SMTP_PORT', RELAY_PORT)} "
        f"{encryption.upper()}")
    say(f"  username : {username}")
    say(f"  sender   : {sender}")
    say()

    say("1. pre-flight probe (greeting + EHLO; no AUTH, no message)")
    probe = probe_relay(host, int(posta.get("POSTA_SYSTEM_SMTP_PORT", RELAY_PORT)))
    say(f"   greeting : {probe['greeting'][:200]}")
    if probe["features"]:
        say(f"   ehlo     : {probe['features'][:300]}")
    if probe["blocked"]:
        fail(
            "the relay refused this host at the greeting (see above). This machine's "
            "egress IP is blacklisted, so no credential can get past it — nothing was "
            "configured and no row was created. Re-run once the egress IP changes, or "
            "run this flow from the mailable host.",
            1,
        )
    if not probe["starttls"]:
        fail("relay did not advertise STARTTLS; refusing to configure a non-TLS path", 1)
    say("   STARTTLS advertised")
    say()

    if not args.no_restart:
        say("2. recreate services so the new env is read")
        compose(POSTA_COMPOSE, ["posta", "posta-worker"])
        compose(MAILFLARE_COMPOSE, ["mailflare"])
        if not wait_health(base):
            fail("Posta /healthz did not return 200 within 90s", 1)
        say("   posta healthy")
        say()

    say("3. workspace SMTP servers")
    status, listing = api(base, "GET", "/api/v1/workspaces/current/smtp-servers",
                          token, workspace)
    if status != 200:
        fail(f"could not list SMTP servers (HTTP {status}): "
             f"{listing.get('error') or listing.get('raw') or listing}", 1)

    servers = listing.get("data") or []
    match = next(
        (s for s in servers
         if s.get("host") == host and s.get("username") == username), None
    )
    if match:
        server_id = match["id"]
        say(f"   reusing existing row id={server_id} "
            f"status={match.get('status')} validated_at={match.get('validated_at')}")
    else:
        body = {
            "name": RELAY_NAME,
            "host": host,
            "port": int(posta.get("POSTA_SYSTEM_SMTP_PORT", RELAY_PORT) or RELAY_PORT),
            "username": username,
            "password": password,
            "encryption": encryption or "starttls",
        }
        # Sent in the request body only — never in argv, a URL or a log line.
        status, created = api(base, "POST", "/api/v1/workspaces/current/smtp-servers",
                              token, workspace, body)
        if status not in (200, 201):
            message = created.get("error") or created.get("message") \
                or created.get("raw") or created
            fail(f"create rejected (HTTP {status}): {message}", 1)
        data = created.get("data") or created
        server_id = data.get("id")
        if not server_id:
            fail(f"create returned no id: {data}", 1)
        say(f"   created row id={server_id} status={data.get('status')} "
            f"validated_at={data.get('validated_at')}")
        if data.get("validation_error"):
            say(f"   validation_error: {data.get('validation_error')}")

    status, detail = api(base, "GET",
                         f"/api/v1/workspaces/current/smtp-servers/{server_id}",
                         token, workspace)
    row = (detail.get("data") or detail) if status == 200 else {}
    row_status = row.get("status", "")
    say(f"   id={server_id} status={row_status} encryption={row.get('encryption')} "
        f"validated_at={row.get('validated_at')} "
        f"validation_error={row.get('validation_error') or 'none'}")
    if row_status != "enabled":
        say("   deleting the row: Posta stores invalid relays as dead rows")
        api(base, "DELETE",
            f"/api/v1/workspaces/current/smtp-servers/{server_id}", token, workspace)
        fail("relay validation failed — row removed, no mail will be attempted", 1)
    say()

    say("4. connection test endpoint")
    status, tested = api(base, "POST",
                         f"/api/v1/workspaces/current/smtp-servers/{server_id}/test",
                         token, workspace, {})
    message = tested.get("message") or tested.get("error") \
        or tested.get("raw") or tested
    say(f"   HTTP {status}: {message}")
    if status != 200:
        fail("smtp test endpoint rejected the relay", 1)
    say()

    if not args.send_to:
        say("5. controlled send skipped (no --send-to given)")
        return 0

    say(f"5. one controlled send -> {args.send_to}")
    body = {
        "body": {
            "from": sender,
            "to": [args.send_to],
            "subject": "TorrentCDN Mail Infrastructure Test",
            "text": (
                "Controlled test from the local Posta + ImprovMX relay setup.\n"
                f"Sender: {sender}\nRelay: {host}:{posta.get('POSTA_SYSTEM_SMTP_PORT')} "
                f"{encryption}\n"
            ),
        }
    }
    status, sent = api(base, "POST", "/api/v1/workspaces/current/emails",
                       token, workspace, body)
    if status not in (200, 201):
        message = sent.get("error") or sent.get("message") or sent.get("raw") or sent
        fail(f"send rejected (HTTP {status}): {message}", 1)
    payload = sent.get("data") or sent
    email_id = payload.get("id")
    say(f"   email id={email_id} status={payload.get('status')}")

    terminal = {"sent", "failed", "suppressed"}
    seen: list[str] = []
    deadline = time.monotonic() + 120
    last = ""
    while time.monotonic() < deadline and email_id:
        status, current = api(base, "GET",
                              f"/api/v1/workspaces/current/emails/{email_id}/status",
                              token, workspace)
        state = (current.get("data") or current) if status == 200 else {}
        name = state.get("status", "")
        if name and name != last:
            seen.append(name)
            say(f"   {name}" + (
                f"  (sent_at={state.get('sent_at')})" if state.get("sent_at") else ""))
            last = name
        if state.get("error_message"):
            say(f"   provider error: {state.get('error_message')}")
        if name in terminal:
            break
        time.sleep(3)

    say()
    say("   observed sequence: " + (" -> ".join(seen) if seen else "none"))
    if seen and seen[-1] == "sent":
        say("   Posta reports sent: the relay accepted the SMTP conversation "
            "(2xx after DATA). Mailbox arrival is not proven from here.")
        return 0
    fail("message did not reach `sent` — see the provider error above", 1)


if __name__ == "__main__":
    sys.exit(main())
