#!/usr/bin/env python3
"""Pre-merge / post-deploy smoke test with an EXPECTED result per check.

Every check states what it expects, prints expected-vs-actual, and fails the run
when they disagree. That is the difference between this and a curl list: a smoke
test whose expectations live only in a human's head silently passes a broken
deploy.

Checks, in the order the deploy log asks for them:

  1  health                     GET  /health                     200 healthy
  2  docs closed in prod        GET  /api/openapi.json           404
  3  login refuses bad creds    POST /auth/login                 401
  4  login                      POST /auth/login                 200 (or mfa_required)
  5  MFA confirm                POST /auth/mfa/confirm           200 + access_token
  6  presign                    POST /upload/presign             200 url + upload_id
  7  presign signed length      PUT  <presigned url>             storage refuses a
                                body that disagrees with the declared file_size
  8  finalize + playback        POST /upload/presign/finalize/…  200; GET /files/public/<id> 200
  9  API key use                GET  /files                     200 with a tcdn_ key
 10  admin rejects API key      GET  /admin/stats                403 with a tcdn_ key
 11  hook without the secret    POST /api/internal/mediamtx/auth  401/403 (secret gate)
                                 or 404 (source allow-list refused)
 12  hook with the secret       POST /api/internal/mediamtx/auth  not 401/403/404
 13  hook from a foreign IP     —                                SKIP: run it from outside
                                MEDIAMTX_HOOK_ALLOWED_IPS and expect 404

Credentials come from the environment and are never printed:
  SMOKE_BASE_URL      target (default https://www.torrentcdn.store)
  SMOKE_EMAIL / SMOKE_PASSWORD
  SMOKE_MFA_SECRET    base32 TOTP secret, only for an MFA-enrolled account
  SMOKE_API_KEY       a tcdn_ key (used for checks 9 and 10)
  SMOKE_HOOK_SECRET   MEDIAMTX_HOOK_SECRET, for check 12

Missing credentials SKIP the check they belong to; they never fail the run, so a
partial run is visibly partial rather than falsely green.

Usage:
    SMOKE_BASE_URL=https://torrentcdn-staging-ai.onrender.com \\
    SMOKE_EMAIL=… SMOKE_PASSWORD=… SMOKE_API_KEY=… \\
    python scripts/predeploy_smoke.py [--skip-write]

--skip-write omits checks 6–8 (they create an object and a row).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import os
import struct
import sys
import time
from dataclasses import dataclass, field

import httpx

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


@dataclass
class Result:
    name: str
    expected: str
    actual: str
    state: str


@dataclass
class Smoke:
    base_url: str
    client: httpx.Client = field(init=False)
    results: list[Result] = field(default_factory=list)
    token: str = ""

    health_path: str = ""

    def __post_init__(self) -> None:
        if not self.health_path:
            direct = "onrender.com" in self.base_url
            self.health_path = "/health" if direct else "/api/health"
        self.client = httpx.Client(
            base_url=self.base_url.rstrip("/"),
            timeout=40.0,
            follow_redirects=False,
            headers={"user-agent": "tcdn-predeploy-smoke/1.0"},
        )

    # ── helpers ────────────────────────────────────────────────────────────

    def record(self, name: str, expected: str, actual: str, state: str) -> None:
        self.results.append(Result(name, expected, actual, state))
        print(f"[{state:<4}] {name}")
        print(f"         expected: {expected}")
        if state != PASS:
            print(f"         actual:   {actual}")

    def check(
        self, name: str, response: httpx.Response, ok: tuple[int, ...], expected: str
    ) -> bool:
        actual = f"{response.status_code} {_snippet(response)}"
        if response.status_code in ok:
            self.record(name, expected, actual, PASS)
            return True
        self.record(name, expected, actual, FAIL)
        return False

    def skip(self, name: str, expected: str, why: str) -> None:
        # Recorded, not just printed: a skip that is only in the scrollback is a
        # skip the summary cannot report, which is how "4 checks, 0 skipped"
        # gets printed for a run with eight.
        self.results.append(Result(name, expected, why, SKIP))
        print(f"[{SKIP:<4}] {name}")
        print(f"         expected: {expected}")
        print(f"         skipped:  {why}")

    # ── checks ─────────────────────────────────────────────────────────────

    def health(self) -> None:
        # The Vercel rewrite only proxies the API path prefixes, so through the
        # frontend the health check is /api/health. Direct-to-Render it is
        # /health. Verified against production on 2026-11-15:
        #   https://www.torrentcdn.store/health      -> 404
        #   https://www.torrentcdn.store/api/health  -> 200
        #   https://torrent-cdn.onrender.com/health  -> 200
        response = self.client.get(self.health_path)
        if self.check(
            "health",
            response,
            (200,),
            f"200 from {self.health_path} with status healthy",
        ):
            body = _json(response)
            if body.get("status") != "healthy":
                self.results[-1].state = FAIL
                self.results[-1].actual = f"200 but status={body.get('status')!r}"
                print(f"         actual:   200 but status={body.get('status')!r}")

    def docs_closed(self) -> None:
        # Production hardening: the OpenAPI schema is not served. A 200 here is
        # a deploy of the wrong build, which is exactly what a smoke test is for.
        self.check(
            "docs closed",
            self.client.get("/api/openapi.json"),
            (404,),
            "404 in production",
        )

    def login_refuses(self) -> None:
        response = self.client.post(
            "/auth/login",
            json={"email": "smoke-does-not-exist@example.invalid", "password": "wrong"},
        )
        self.check("login refuses bad creds", response, (401,), "401")

    def login(self) -> bool:
        email, password = (
            os.environ.get("SMOKE_EMAIL"),
            os.environ.get("SMOKE_PASSWORD"),
        )
        if not (email and password):
            self.skip(
                "login",
                "200 with access_token or mfa_required",
                "SMOKE_EMAIL/PASSWORD unset",
            )
            return False
        response = self.client.post(
            "/auth/login", json={"email": email, "password": password}
        )
        ok = self.check(
            "login", response, (200,), "200 with a token or an MFA challenge"
        )
        if not ok:
            return False
        body = _json(response)
        if body.get("mfa_required"):
            print("         note:     MFA required — check 5 needs SMOKE_MFA_SECRET")
            return True
        self.token = body.get("access_token") or ""
        return bool(self.token)

    def mfa(self) -> None:
        secret = os.environ.get("SMOKE_MFA_SECRET", "").strip()
        email = os.environ.get("SMOKE_EMAIL", "")
        password = os.environ.get("SMOKE_PASSWORD", "")
        if not (secret and email and password):
            self.skip(
                "MFA confirm",
                "200 with access_token",
                "SMOKE_MFA_SECRET/SMOKE_EMAIL/SMOKE_PASSWORD unset",
            )
            return
        first = self.client.post(
            "/auth/login", json={"email": email, "password": password}
        )
        body = _json(first)
        if not body.get("mfa_required"):
            self.record(
                "MFA confirm",
                "200 with access_token",
                "login did not ask for MFA",
                SKIP,
            )
            return
        response = self.client.post(
            "/auth/mfa/confirm",
            json={"mfa_token": body.get("mfa_token"), "code": _totp(secret)},
        )
        if self.check("MFA confirm", response, (200,), "200 with access_token"):
            self.token = _json(response).get("access_token") or self.token

    def presign(self, *, do_write: bool) -> dict:
        if not do_write:
            self.skip("presign", "200 with url and upload_id", "--skip-write")
            return {}
        if not self.token:
            self.skip("presign", "200 with url and upload_id", "no session token")
            return {}
        size = 1024
        response = self.client.post(
            "/upload/presign",
            json={
                "filename": "smoke-check.mp4",
                "file_size": size,
                "content_type": "video/mp4",
                "idempotency_key": f"smoke-{int(time.time())}",
            },
            headers={"Authorization": f"Bearer {self.token}"},
        )
        if not self.check("presign", response, (200,), "200 with url and upload_id"):
            return {}
        body = _json(response)
        body["_declared_size"] = size
        return body

    def presign_signed_length(self, presigned: dict, *, do_write: bool) -> bool:
        """The specific thing #71 changes: the declared length must be signed.

        A PUT whose body disagrees with the declared ``file_size`` has to be
        refused by storage. If it succeeds, the presign declared one size and
        the object can be another — the over-quota upload path the fix closes.
        """
        if not do_write or not presigned.get("url"):
            self.skip(
                "presign signed length",
                "storage refuses a body larger than the declared size",
                "--skip-write or no presigned URL",
            )
            return False
        url = presigned["url"]
        declared = presigned["_declared_size"]
        try:
            response = self.client.put(
                url,
                content=b"x" * (declared + 1),
                headers={"content-type": "video/mp4"},
            )
        except httpx.HTTPError as exc:
            self.record(
                "presign signed length",
                "storage refuses a body larger than the declared size",
                f"transport error: {type(exc).__name__}",
                FAIL,
            )
            return False
        if response.status_code in (400, 403):
            self.record(
                "presign signed length",
                "storage refuses a body larger than the declared size",
                f"{response.status_code}",
                PASS,
            )
            return False
        if response.status_code in (200, 201, 204):
            self.record(
                "presign signed length",
                "storage refuses a body larger than the declared size",
                f"{response.status_code} — the declared length is NOT enforced",
                FAIL,
            )
            return False
        self.record(
            "presign signed length",
            "storage refuses a body larger than the declared size",
            f"{response.status_code} (unexpected)",
            FAIL,
        )
        return False

    def upload_and_playback(self, presigned: dict, *, do_write: bool) -> None:
        if not do_write or not presigned.get("url"):
            self.skip(
                "finalize + playback",
                "finalize 200, then /files/public/<id> 200",
                "no presign",
            )
            return
        url = presigned["url"]
        put = self.client.put(
            url,
            content=b"\x00" * presigned["_declared_size"],
            headers={"content-type": "video/mp4"},
        )
        if put.status_code not in (200, 201, 204):
            self.record(
                "finalize + playback",
                "finalize 200, then /files/public/<id> 200",
                f"PUT to storage returned {put.status_code}",
                FAIL,
            )
            return
        finalized = self.client.post(
            f"/upload/presign/finalize/{presigned['upload_id']}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        if not self.check("finalize", finalized, (200,), "200 with the file id"):
            return
        file_id = _json(finalized).get("id") or _json(finalized).get("file_id")
        if not file_id:
            self.record(
                "playback", "200 from /files/public/<id>", "no id in finalize", FAIL
            )
            return
        self.check(
            "playback",
            self.client.get(f"/files/public/{file_id}"),
            (200,),
            "200 from /files/public/<id>",
        )

    def api_key_use(self) -> None:
        key = os.environ.get("SMOKE_API_KEY", "").strip()
        if not key:
            self.skip("API key use", "200 from /files", "SMOKE_API_KEY unset")
        else:
            self.check(
                "API key use",
                self.client.get("/files", headers={"Authorization": f"Bearer {key}"}),
                (200,),
                "200 from /files",
            )

    def admin_rejects_api_key(self) -> None:
        """#71 makes admin authority JWT-only: a tcdn_ key must get 403."""
        key = os.environ.get("SMOKE_API_KEY", "").strip()
        if not key:
            self.skip(
                "admin rejects API key", "403 from /admin/stats", "SMOKE_API_KEY unset"
            )
            return
        self.check(
            "admin rejects API key",
            self.client.get("/admin/stats", headers={"Authorization": f"Bearer {key}"}),
            (403,),
            "403 from /admin/stats",
        )

    def hook(self) -> None:
        """The hook must be closed without the secret and open with it.

        Two gates answer, in this order: the source allow-list (404, so an
        unlisted caller learns nothing) and the shared secret (401/403). Running
        from a host outside MEDIAMTX_HOOK_ALLOWED_IPS therefore yields 404 —
        which is a correct refusal, not a failure, and the check says so.
        """
        payload = {"action": "read", "path": "smoke-check", "protocol": "hls"}
        response = self.client.post("/api/internal/mediamtx/auth", json=payload)
        code = response.status_code
        if code in (401, 403):
            self.record(
                "hook without secret",
                "401/403 without the secret (or 404 when this IP is not allow-listed)",
                f"{code} — the secret gate refused",
                PASS,
            )
        elif code == 404:
            self.record(
                "hook without secret",
                "401/403 without the secret (or 404 when this IP is not allow-listed)",
                "404 — the source gate refused (this runner is not allow-listed)",
                PASS,
            )
        elif code == 503:
            self.record(
                "hook without secret",
                "401/403 without the secret (or 404 when this IP is not allow-listed)",
                "503 — the hook has no secret configured in production",
                FAIL,
            )
        else:
            self.record(
                "hook without secret",
                "401/403 without the secret (or 404 when this IP is not allow-listed)",
                f"{code} — the hook answered without a secret",
                FAIL,
            )

        secret = os.environ.get("SMOKE_HOOK_SECRET", "").strip()
        if not secret:
            self.skip(
                "hook with secret",
                "not 401/403/404",
                "SMOKE_HOOK_SECRET unset (or the deployment has no hook secret)",
            )
            return
        response = self.client.post(
            "/api/internal/mediamtx/auth",
            json=payload,
            headers={"x-hook-secret": secret},
        )
        code = response.status_code
        if code == 404:
            self.skip(
                "hook with secret",
                "not 401/403/404",
                "404: this runner's IP is not in MEDIAMTX_HOOK_ALLOWED_IPS — "
                "re-run from the MediaMTX host",
            )
        elif code in (401, 403):
            self.record("hook with secret", "not 401/403/404", f"{code}", FAIL)
        else:
            self.record("hook with secret", "not 401/403/404", f"{code}", PASS)

    def hook_foreign_ip(self) -> None:
        self.skip(
            "hook from a foreign IP",
            "404 from /api/internal/mediamtx/auth",
            "must be run from a host OUTSIDE MEDIAMTX_HOOK_ALLOWED_IPS; "
            "this runner's own address is inside the allow-list by construction",
        )

    # ── driver ─────────────────────────────────────────────────────────────

    def _attempt(self, label: str, fn, *args, **kwargs):
        """Run one check; a transport failure is a FAIL, never a traceback.

        A smoke test that crashes on the first timeout tells the operator less
        than one that reports "unreachable" and keeps going, because the next
        check is often the one that explains the first — a cold start, a 502, a
        deploy that is still rolling.
        """
        try:
            return fn(*args, **kwargs)
        except httpx.HTTPError as exc:
            self.record(
                f"{label} (transport)",
                "an HTTP response",
                f"{type(exc).__name__}: {exc}",
                FAIL,
            )
            return None

    def run_all(self, *, do_write: bool) -> int:
        print(f"Pre-deploy smoke → {self.base_url}\n")
        self._attempt("health", self.health)
        self._attempt("docs closed", self.docs_closed)
        self._attempt("login refuses bad creds", self.login_refuses)
        self._attempt("login", self.login)
        self._attempt("MFA confirm", self.mfa)
        presigned = self._attempt("presign", self.presign, do_write=do_write) or {}
        self._attempt(
            "presign signed length",
            self.presign_signed_length,
            presigned,
            do_write=do_write,
        )
        self._attempt(
            "finalize + playback",
            self.upload_and_playback,
            presigned,
            do_write=do_write,
        )
        self._attempt("API key use", self.api_key_use)
        self._attempt("admin rejects API key", self.admin_rejects_api_key)
        self._attempt("hook", self.hook)
        self._attempt("hook from a foreign IP", self.hook_foreign_ip)
        self.client.close()

        failed = [r.name for r in self.results if r.state == FAIL]
        skipped = [r.name for r in self.results if r.state == SKIP]
        print()
        print(
            f"{len(self.results)} checks run, {len(failed)} failed, {len(skipped)} skipped"
        )
        if failed:
            print("RESULT: FAIL — " + ", ".join(failed))
            return 1
        if skipped:
            print("RESULT: PASS (partial) — skipped: " + ", ".join(skipped))
            return 0
        print("RESULT: PASS")
        return 0


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _snippet(response: httpx.Response) -> str:
    text = response.text.replace("\n", " ")[:120]
    return text


def _totp(secret_b32: str, *, digits: int = 6, period: int = 30) -> str:
    """RFC 6238 TOTP (SHA-1) — one code, no dependency."""
    key = base64.b32decode(secret_b32.strip().replace(" ", "").upper(), casefold=True)
    counter = int(time.time()) // period
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10**digits)).zfill(digits)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--base-url",
        default=os.environ.get("SMOKE_BASE_URL", "https://www.torrentcdn.store"),
    )
    parser.add_argument(
        "--skip-write",
        action="store_true",
        help="skip the presign/upload/playback checks (they create data)",
    )
    args = parser.parse_args(argv)
    return Smoke(args.base_url).run_all(do_write=not args.skip_write)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
