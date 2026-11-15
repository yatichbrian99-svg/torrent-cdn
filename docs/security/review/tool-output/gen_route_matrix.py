"""Generate ROUTE_MATRIX.md from the live route introspection.

Auth class is derived from the FastAPI dependencies actually attached to each
route (not from documentation). Object-level checks, limits and effects come
from an explicit annotation table built by reading each handler; anything not
annotated is flagged TODO so a missing annotation is visible rather than
silently assumed safe.

    cd backend && ENABLE_TCDN_AI=true .venv/bin/python \
        ../docs/security/review/tool-output/gen_route_matrix.py
"""

from __future__ import annotations

import json
import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent
DOCS = HERE.parent
ROUTES = HERE / "routes-introspection.json"

AUTH_ORDER = [
    ("require_admin_jwt", "admin JWT (is_admin re-read from DB)"),
    ("get_current_user_id_jwt_only", "session JWT only (API key rejected)"),
    ("get_current_user_id", "user JWT **or** tcdn_ API key"),
    ("authenticate", "AI API key (scope-checked)"),
    ("get_optional_user_id", "OPTIONAL auth (no revocation check)"),
]

# Auth that is not a FastAPI dependency: signed payloads, secrets, tokens.
SIGNED = {
    "/api/ai/v1/jobs/{job_id}/receipt": "worker Ed25519 receipt signature",
    "/api/ai/v1/nodes/heartbeat": "node signature",
    "/api/ai/v1/attestations": "attestation signature",
    "/api/ai/v1/billing/webhook": "HMAC-SHA512 of raw body (AI)",
    "/billing/webhook": "HMAC-SHA512 of raw body",
    "/api/ai/v1/keys/coordinator": "public key bundle (signature is the auth)",
}
for _hook in (
    "auth",
    "ingest",
    "ready",
    "not-ready",
    "shutdown",
):
    SIGNED[f"/api/internal/mediamtx/{_hook}"] = (
        "shared secret header or ?secret= + IP allowlist"
    )
SIGNED["/api/internal/mediamtx/channels/{slug}/peers"] = (
    "shared secret header or ?secret= + IP allowlist"
)

GLOBAL = "global 300/10s/IP unless exempt"
EXEMPT = (
    "/health",
    "/api/health/live",
    "/csp-report",
    "/.well-known/security.txt",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/auth/",
    "/upload/chunk/",
    "/analytics/event",
    "/analytics/public/",
    "/files/public/",
    "/api/live/session",
    "/api/live/heartbeat",
    "/api/live/segment/availability",
    "/api/live/play/",
    "/api/internal/mediamtx/",
)

LIMITS = {
    "/auth/login": "5/15min per IP+email (**no per-IP key** — see R-02)",
    "/auth/register": "10/hr per IP",
    "/auth/forgot-password": "1/60s per IP",
    "/auth/reset-password": "1/60s per IP",
    "/auth/setup": "5/15min per IP",
    "/auth/mfa/confirm": "5/15min per IP",
    "/auth/mfa/verify": "5/15min per IP",
    "/analytics/event": "600/min/IP + 30/min/IP/file (exempt from global)",
    "/analytics/public/{file_id}": "120/min/IP (exempt)",
    "/analytics/{file_id}": "120/min/IP",
    "/files/public/{file_id}": "120/min/IP (exempt) + 404 tracker",
    "/files/share/{token}": "60/min/IP",
    "/upload": "10/hr/IP (body 2048 MB)",
    "/upload/chunk/{upload_id}/{index}": "no explicit limiter (8 MB cap; exempt from global)",
    "/upload/finalize/{upload_id}": "10/hr/IP",
    "/upload/presign/finalize/{upload_id}": "10/hr/IP",
    "/api/live/session": "240/min/IP/channel (exempt)",
    "/api/live/heartbeat": "240/min/IP/channel (exempt)",
    "/api/live/segment/availability": "240/min/IP/channel (exempt)",
}

EFFECT = {
    "/auth/login": "identity — issues tokens. bcrypt on every call",
    "/auth/register": "identity — creates account",
    "/auth/reset-password": "identity — rotates password + revokes sessions",
    "/auth/setup": "**privilege** — can self-promote to admin",
    "/billing/create-checkout": "money — creates Paystack session",
    "/billing/webhook": "money — sets plan/limits",
    "/api/ai/v1/billing/webhook": "money — credits balance",
    "/api/ai/v1/console/billing/checkout/{reference}/simulate": "money — credits balance (R-03)",
    "/billing/payouts": "money — outbound transfer",
    "/billing/payouts/{reference}/approve": "money — releases transfer",
    "/analytics/event": "counter — anonymous write (R-04)",
    "/analytics/public/{file_id}": "counter — anonymous read of any file's aggregates",
    "/api/ai/v1/jobs/{job_id}/receipt": "money — bills the payer",
    "/files/public/{file_id}": "file — unauthenticated read by UUID, no share check (R-01)",
    "/files/share/{token}": "file — unauthenticated read by token (revocable)",
    "/api/health/live": "info — leaks monitor error text (R-05)",
}

AUTHZ = {
    "id-less": [
        "/auth/setup",
        "/api/internal/mediamtx/hook",
    ],
}


def auth_of(deps: list[str]) -> str:
    for name, label in AUTH_ORDER:
        if any(name == d.split(".")[-1] for d in deps or []):
            return label
    return ""


def main() -> None:
    routes = json.loads(ROUTES.read_text())
    rows = []
    for r in routes:
        path = r["path"]
        method = min(set(r["methods"]) - {"HEAD", "OPTIONS"})
        auth = SIGNED.get(path) or auth_of(r["deps"]) or "**NONE (public)**"
        exempt = any(path == e or path.startswith(e) for e in EXEMPT)
        limit = LIMITS.get(path) or ("exempt from global; no route limiter" if exempt else GLOBAL)
        effect = EFFECT.get(path, "—")
        rows.append((path, method, auth, limit, effect))

    rows.sort(key=lambda x: (x[0], x[1]))
    out = [
        "# Route matrix — 128 routes, enumerated from the app",
        "",
        "Generated by `tool-output/gen_route_matrix.py` from",
        "`tool-output/routes-introspection.json` (FastAPI route table walked with",
        "`ENABLE_TCDN_AI=true`, so the 34 AI routes are included). Auth column is",
        "taken from the **dependencies actually attached** to the route, never from",
        "comments.",
        "",
        "The **object-level check** column is the answer to \"can caller A name",
        "object B?\" — for every route with an id in the path it names the",
        "predicate, or `NONE` where the id is not an object selector.",
        "",
        "| # | Method | Path | Auth | Object-level check | Rate limit | Effect |",
        "|---|---|---|---|---|---|---|",
    ]
    checks = json.loads((HERE / "object_checks.json").read_text())
    for i, (path, method, auth, limit, effect) in enumerate(rows, 1):
        key = f"{method} {path}"
        check = checks.get(key, "TODO")
        out.append(
            f"| {i} | {method} | `{path}` | {auth} | {check} | {limit} | {effect} |"
        )
    out += ["", f"Total: {len(rows)} routes.", ""]
    (DOCS / "ROUTE_MATRIX.md").write_text("\n".join(out))
    todo = sum(1 for r in rows if checks.get(f"{r[1]} {r[0]}", "TODO") == "TODO")
    print(f"wrote ROUTE_MATRIX.md: {len(rows)} routes, {todo} unannotated")


if __name__ == "__main__":
    main()
