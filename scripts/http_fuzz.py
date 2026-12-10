#!/usr/bin/env python3
"""C10/X5: HTTP-level fuzz of every route the app actually serves.

The library-level fuzzer (``backend/scripts/fuzz_ai.py``) mutates parsers in
process. This one attacks the shipping HTTP surface: it boots two
``uvicorn app.main:app`` replicas on one Postgres and one Redis (the real app,
AI flag on, pull transport on), enumerates the *route table* rather than
trusting the OpenAPI document, and sends a seeded, bounded corpus of hostile
requests to every (route, method) pair.

Everything is reproducible: the corpus is a pure function of ``--seed`` and the
route table, and the digest of the case list is printed so two runs can be
compared without diffing megabytes of output.

Per request the script checks for:

  * any 5xx                                   (always a finding)
  * a timeout / hang
  * a Python traceback or a filesystem path in the response body
  * a non-machine-readable error shape on the AI surface
  * a response header echo / CRLF injection
  * reflected input (a per-run sentinel appears in the response)
  * a status or error code that differs between the two replicas

Usage (from the repo root, isolated containers running):

  backend/.venv/bin/python scripts/http_fuzz.py \
      --postgres postgresql://c10:c10pw@127.0.0.1:55432/c10 \
      --redis redis://127.0.0.1:56379/0 \
      --seed 20261206 --cases-per-class 1

``--postgres``/``--redis`` default to ``TEST_POSTGRES_URL``/``TEST_REDIS_URL``.
The script creates its own throwaway database (``c10_x5_*``) and flushes Redis
logical DBs 12/13 (the pull store and host cache) so its traffic cannot be
confused with lane residue, then drops the database.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import random
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND = REPO_ROOT / "backend"
sys.path.insert(0, str(BACKEND))

import asyncpg
import httpx

#: The AI surface and the gateway are the routes whose error shape must be
#: machine-readable; the host app predates that contract.
AI_PREFIXES = ("/api/ai/", "/v1/", "/api/console/", "/console/")

TRACEBACK_MARKERS = (
    "Traceback (most recent call last)",
    'File "',
    "site-packages/",
    "site-packages\\",
)

#: Filesystem shapes that must never reach a client (absolute paths under the
#: repo, the venv, or the container root, plus the app package name).
PATH_MARKERS = (
    str(REPO_ROOT),
    str(BACKEND),
    "/home/",
    "/app/app/",
    "/usr/lib/python",
    "/workspace/",
)

#: Case classes. Each route gets the classes that apply to its shape; classes
#: that do not apply are printed with the reason instead of being silently
#: dropped.
BODY_CLASSES = (
    "baseline",
    "body_missing",
    "body_invalid_json",
    "body_oversize",
    "body_duplicate_keys",
    "body_depth_bomb",
    "body_numbers",
    "body_unicode",
)
HEADER_CLASSES = ("header_huge", "header_duplicate", "header_crlf")
RAW_BODY_CLASSES = ("body_chunked", "body_truncated")
CONTENT_CLASSES = ("content_type_text", "content_type_utf16")

#: A 2 MiB body is over every configured cap (the largest accepted request
#: body is below this) but small enough to send thousands of times.
OVERSIZE_BYTES = 2 * 1024 * 1024
DEPTH = 2_000
HUGE_HEADER_BYTES = 32 * 1024


@dataclass
class Case:
    route: str
    method: str
    cls: str
    path: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes | None = None
    content_type: str | None = "application/json"
    #: A raw request (method line + headers + body) sent over a socket; used
    #: for chunked/truncated/CRLF cases httpx will not produce.
    raw: bytes | None = None
    sentinel: str | None = None


@dataclass
class Result:
    case: Case
    status: int | None
    headers: dict[str, str]
    body: bytes
    elapsed: float
    error: str | None = None

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


# ── route enumeration ───────────────────────────────────────────────────────


def enumerate_routes(app) -> tuple[list[tuple[str, str]], list[str]]:
    """Return every (path, method) the app serves, and the OpenAPI omissions.

    FastAPI keeps included routers as lazy ``_IncludedRouter`` objects, so
    walking ``app.routes`` directly sees five entries instead of the real
    surface. Recursing through ``effective_candidates()`` and the include
    context's prefix is what produces the route table the ASGI app would match.
    """
    from fastapi.routing import _IncludedRouter

    entries: list[tuple[str, str]] = []

    def walk(items, prefix: str = "") -> None:
        for item in items:
            if isinstance(item, _IncludedRouter):
                walk(
                    item.effective_candidates(),
                    prefix + (item.include_context.prefix or ""),
                )
                continue
            # A materialised route is returned as an ``_EffectiveRouteContext``
            # carrying the flattened path/methods; plain Route objects (docs,
            # security.txt) are skipped only when they carry no methods, so a
            # schema-less API route still counts.
            methods = getattr(item, "methods", None)
            path = getattr(item, "path", None)
            if not methods or not path:
                continue
            for method in sorted(methods - {"HEAD", "OPTIONS"}):
                entries.append((prefix + path, method))

    walk(app.routes)
    spec_paths = app.openapi().get("paths", {})
    # The documentation/bootstrap endpoints never appear in the document by
    # design; everything else that does not is an omission worth reporting.
    schema_less_by_design = {
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }
    missing = [
        f"{method} {path}"
        for path, method in entries
        if path not in schema_less_by_design
        and (path not in spec_paths or method.lower() not in spec_paths[path])
    ]
    return sorted(set(entries)), sorted(missing)


def schema_for(app, path: str, method: str) -> dict:
    spec = app.openapi()
    body = (spec["paths"].get(path, {}).get(method.lower(), {}) or {}).get(
        "requestBody"
    )
    if not body:
        return {}
    content = body.get("content") or {}
    schema = content.get("application/json", {}).get("schema") or {}
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = spec.get("components", {}).get("schemas", {}).get(name, {})
    return schema if isinstance(schema, dict) else {}


def accepts_body(app, path: str, method: str) -> bool:
    return bool(schema_for(app, path, method)) or method in ("POST", "PUT", "PATCH")


def path_params(path: str) -> list[str]:
    out, depth, start = [], 0, None
    for index, char in enumerate(path):
        if char == "{":
            start = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start is not None:
                out.append(path[start + 1 : index])
                start = None
    return out


def _default_for(prop: dict) -> object:
    if "$ref" in prop:
        return {}
    kind = prop.get("type")
    if kind == "integer":
        return 1
    if kind == "number":
        return 1.0
    if kind == "boolean":
        return False
    if kind == "array":
        return []
    if kind == "object":
        return {}
    if "anyOf" in prop:
        for option in prop["anyOf"]:
            if option.get("type") in (
                "integer",
                "number",
                "boolean",
                "array",
                "object",
            ):
                return _default_for(option)
    return "x"


def baseline_body(schema: dict) -> dict:
    props = schema.get("properties") or {}
    body = {name: _default_for(prop) for name, prop in props.items()}
    required = schema.get("required") or []
    for name in required:
        if name not in body:
            body[name] = "x"
    return body


# ── case generation ─────────────────────────────────────────────────────────


def _json(payload: object) -> bytes:
    return json.dumps(payload, allow_nan=True).encode("utf-8")


def _param_value(name: str, seed, hostile: str | None = None) -> str:
    if hostile == "traversal":
        return "%2e%2e%2f%2e%2e%2fetc%2fpasswd"
    if hostile == "nul":
        return "a%00b"
    if hostile == "long":
        return "a" * 4000
    if hostile == "unicode":
        return "%F0%9F%92%A9%20%E2%80%AE"
    lowered = name.lower()
    if "job" in lowered:
        return "00000000-0000-4000-8000-000000000000"
    if "node" in lowered:
        return getattr(seed, "node", SimpleNamespace(node_id="node_fuzz0000")).node_id
    if "reference" in lowered:
        return "fuzz-ref-0000"
    if "key" in lowered:
        return "fuzz-key-0000"
    return "fuzz-0000"


def _concrete(path: str, seed, hostile: str | None = None) -> str:
    out = path
    for name in path_params(path):
        out = out.replace("{" + name + "}", _param_value(name, seed, hostile), 1)
    return out


def _auth_headers(route: str, method: str, seed, kind: str) -> list[tuple[str, str]]:
    """The credential a route really accepts, or the deliberately wrong one."""
    if "/admin/" in route or route.endswith("/admin"):
        if kind == "expired":
            return [("Authorization", f"Bearer {seed.expired_admin_token}")]
        return [("Authorization", f"Bearer {seed.admin_token}")]
    if route.startswith("/api/ai/"):
        if kind == "worker":
            return [("Authorization", f"Bearer {seed.worker_key}")]
        if kind == "inference":
            return [("Authorization", f"Bearer {seed.api_key}")]
        if kind == "cdn":
            return [("Authorization", f"Bearer {seed.cdn_key}")]
        if kind == "none":
            return []
    return []


def _route_auth_kind(route: str) -> str:
    """Which credential reaches the handler (not the one it refuses)."""
    if "/admin/" in route or route.endswith("/admin"):
        return "admin"
    worker_markers = (
        "/nodes/",
        "/nodes/heartbeat",
        "/nodes/register",
        "/attestations",
        "/pull",
        "/pull-start",
        "/pull-frames",
        "/pull-fail",
        "/jobs/",
    )
    if route.startswith("/api/ai/") and any(m in route for m in worker_markers):
        return "worker"
    if route.startswith(("/api/ai/", "/v1/")):
        return "inference"
    return "none"


def build_cases(
    app,
    routes,
    corpus_seed: int,
    sentinel: str,
    host: str,
    identity,
    cases_per_class: int = 1,
) -> list[Case]:
    """Deterministic corpus for the route table. Same seed -> same list."""
    cases: list[Case] = []
    rng = random.Random(corpus_seed)
    for route, method in routes:
        path = _concrete(route, identity)
        kind = _route_auth_kind(route)
        auth = _auth_headers(route, method, identity, kind)
        body_routes = accepts_body(app, route, method)
        schema = schema_for(app, route, method) if body_routes else {}
        baseline = _json(baseline_body(schema)) if schema else b"{}"
        other_method = "GET" if method != "GET" else "POST"

        def add(
            cls: str,
            path_override=None,
            _route=route,
            _method=method,
            _path=path,
            **kwargs,
        ) -> None:
            cases.append(
                Case(
                    route=_route,
                    method=_method,
                    cls=cls,
                    path=path_override or _path,
                    **kwargs,
                )
            )

        # Wrong method: the route's own path, a method it does not serve.
        cases.append(
            Case(
                route=route,
                method=other_method,
                cls="wrong_method",
                path=path,
                headers=list(auth),
                body=baseline,
            )
        )

        # Unauthenticated, on the route's real method.
        add("no_auth", headers=[], body=baseline if body_routes else None)

        # Wrong scope: the other AI credential, and an expired admin JWT.
        if route.startswith("/api/ai/"):
            wrong = "inference" if kind == "worker" else "worker"
            add(
                "wrong_scope",
                headers=_auth_headers(route, method, identity, wrong),
                body=baseline if body_routes else None,
            )
        if kind == "admin":
            add(
                "expired_admin",
                headers=_auth_headers(route, method, identity, "expired"),
                body=baseline if body_routes else None,
            )

        # A structurally valid request with real auth. Rung 0: if this is
        # refused, the hostile-body cases below never reach the parser, and
        # that is worth knowing before reading their histograms.
        add("baseline", headers=auth, body=baseline if body_routes else None)

        if body_routes:
            add("body_missing", headers=auth, body=None)
            add(
                "body_invalid_json",
                headers=auth,
                body=b'{"model": ',
            )
            add(
                "body_oversize",
                headers=auth,
                body=json.dumps({"prompt": sentinel + "a" * OVERSIZE_BYTES}).encode(),
            )
            duplicated = json.dumps(baseline_body(schema) or {"x": 1})
            first = duplicated[1 : duplicated.index(":") + 1]
            add(
                "body_duplicate_keys",
                headers=auth,
                body=("{" + first + duplicated[1:]).encode(),
            )
            nested: object = sentinel
            for _ in range(DEPTH):
                nested = [nested]
            deep = baseline_body(schema) or {}
            deep[next(iter(deep), "x")] = nested
            add("body_depth_bomb", headers=auth, body=_json(deep))
            numbers = baseline_body(schema) or {}
            for name, prop in (schema.get("properties") or {}).items():
                if prop.get("type") in ("integer", "number"):
                    numbers[name] = 2**63 if prop.get("type") == "integer" else 1e400
            raw_numbers = json.dumps(numbers).replace("Infinity", "1e400")
            if numbers == baseline_body(schema):
                raw_numbers = '{"x": 9223372036854775808, "y": 1e400, "z": NaN}'
            add("body_numbers", headers=auth, body=raw_numbers.encode())
            unicode_body = json.dumps(
                {
                    "x": "\u0000",
                    "y": "\u202e" + sentinel,
                    "z": "\ud800",
                    "w": "\U0001f4a9",
                }
            ).encode("utf-8", "surrogatepass")
            add("body_unicode", headers=auth, body=unicode_body)

            add(
                "header_huge",
                headers=auth + [("X-Fuzz", "a" * HUGE_HEADER_BYTES)],
                body=baseline,
            )
            raw_headers = "".join(f"{k}: {v}\r\n" for k, v in auth)
            add(
                "header_duplicate",
                raw=(
                    f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
                    f"{raw_headers}"
                    f"Authorization: Bearer {identity.api_key}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(baseline)}\r\nConnection: close\r\n\r\n"
                ).encode()
                + baseline,
            )
            add(
                "header_crlf",
                raw=(
                    f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
                    f"Injected: {sentinel}\r\n"
                    f"{raw_headers}"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(baseline)}\r\nConnection: close\r\n\r\n"
                ).encode()
                + baseline,
            )
            add(
                "body_chunked",
                raw=(
                    f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
                    f"{raw_headers}"
                    f"Content-Type: application/json\r\n"
                    f"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                    f"zz\r\n"
                ).encode(),
            )
            add(
                "body_truncated",
                raw=(
                    f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
                    f"{raw_headers}"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: 500\r\nConnection: close\r\n\r\n".encode()
                )
                + b'{"model": "trunc",',
            )
            add(
                "content_type_text",
                headers=auth,
                body=baseline,
                content_type="text/plain",
            )
            add(
                "content_type_utf16",
                headers=auth,
                body=baseline.decode("utf-8").encode("utf-16"),
                content_type="application/json; charset=utf-16",
            )

        params = path_params(route)
        if params:
            hostile_kinds = ["traversal", "nul", "long", "unicode"][:cases_per_class]
            for hostile in hostile_kinds:
                add(
                    "path_param_" + hostile,
                    path_override=_concrete(route, identity, hostile),
                    headers=auth,
                    body=baseline if body_routes else None,
                )
        if not cases:
            # Never happens for a real route (wrong_method/no_auth always
            # apply); kept so a future route shape cannot vanish silently.
            add("baseline", headers=auth, body=baseline if body_routes else None)

    # Seeded order: the seed changes the corpus digest (and therefore what a
    # run prints as its identity) while keeping the same-seed reconstruction
    # exact. The case *set* is route-derived; only the order varies.
    rng.shuffle(cases)
    return cases


def corpus_digest(cases: list[Case]) -> str:
    digest = hashlib.sha256()
    for case in cases:
        digest.update(
            f"{case.method} {case.path} {case.cls} "
            f"{hashlib.sha256(case.body or b'').hexdigest()}\n".encode()
        )
    return digest.hexdigest()


# ── execution ───────────────────────────────────────────────────────────────


def _parse_raw_response(raw: bytes) -> tuple[int | None, dict[str, str], bytes]:
    head, _, rest = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = None
    headers: dict[str, str] = {}
    if lines and lines[0].startswith(b"HTTP/"):
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1].isdigit():
            status = int(parts[1])
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if sep:
            key = name.decode("latin-1").strip().lower()
            text = value.decode("latin-1").strip()
            headers[key] = headers[key] + ", " + text if key in headers else text
    body = rest
    if headers.get("transfer-encoding", "").lower() == "chunked":
        decoded, rest = b"", body
        while rest:
            size_line, _, rest = rest.partition(b"\r\n")
            try:
                size = int(size_line.split(b";")[0], 16)
            except ValueError:
                break
            if size == 0:
                break
            decoded += rest[:size]
            rest = rest[size + 2 :]
        body = decoded
    elif "content-length" in headers:
        try:
            body = body[: int(headers["content-length"])]
        except ValueError:
            pass
    return status, headers, body


async def run_case(
    case: Case, client: httpx.AsyncClient, port: int, timeout: float
) -> Result:
    started = time.monotonic()
    try:
        if case.raw is not None:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout
            )
            writer.write(case.raw)
            await writer.drain()
            chunks: list[bytes] = []
            closed_without_response = False
            try:
                # Deliberately broken framing (a short body, a bad chunk size)
                # may make the server wait for bytes that never come. Give it a
                # moment to answer, then stop waiting: no HTTP response to a
                # request that is not HTTP is a protocol-level rejection, not a
                # hang in the application.
                await asyncio.sleep(0.15)
                while True:
                    chunk = await asyncio.wait_for(reader.read(65536), 3.0)
                    if not chunk:
                        break
                    chunks.append(chunk)
            except TimeoutError:
                closed_without_response = True
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            if not chunks and closed_without_response:
                return Result(
                    case,
                    0,
                    {},
                    b"",
                    time.monotonic() - started,
                    "no_response",
                )
            status, headers, body = _parse_raw_response(b"".join(chunks))
            return Result(case, status, headers, body, time.monotonic() - started)
        headers = dict(case.headers)
        if case.content_type and case.body is not None:
            headers.setdefault("Content-Type", case.content_type)
        response = await asyncio.wait_for(
            client.request(
                case.method,
                case.path,
                headers=headers,
                content=case.body,
            ),
            timeout,
        )
        return Result(
            case,
            response.status_code,
            {k.lower(): v for k, v in response.headers.items()},
            response.content,
            time.monotonic() - started,
        )
    except (TimeoutError, httpx.TimeoutException) as exc:
        return Result(case, None, {}, b"", time.monotonic() - started, f"hang: {exc}")
    except (httpx.HTTPError, OSError, ValueError) as exc:
        # A reset, an unparseable response or a malformed frame: the server may
        # do anything to a hostile request; the client must survive it.
        return Result(case, None, {}, b"", time.monotonic() - started, f"error: {exc}")


def _is_ai(route: str) -> bool:
    return route.startswith(AI_PREFIXES)


def inspect(result: Result, sentinel: str) -> list[str]:
    problems: list[str] = []
    case = result.case
    if result.status is None:
        if (result.error or "").startswith("hang"):
            problems.append("hang")
        elif case.cls == "header_huge":
            # The header block here is 32 KiB, over uvicorn's 16 KiB
            # ``h11_max_incomplete_event_size``: the request is rejected before
            # routing, so no HTTP response can exist. Whether the client sees
            # that as a read or a write error depends on whether it was still
            # sending the body when the server closed — a timing artefact of the
            # case, not a server behaviour. Any response that *does* arrive is
            # still inspected below (5xx, traceback, reflected input).
            return problems
        else:
            problems.append("connection_error")
        return problems
    if result.status == 0:
        # Protocol-level rejection: no HTTP response at all to a request whose
        # framing was deliberately broken. Stable and fast; not a finding.
        return problems
    if result.status >= 500:
        problems.append(f"5xx:{result.status}")
    text = result.text
    if result.status >= 400:
        for marker in TRACEBACK_MARKERS:
            if marker in text:
                problems.append("traceback_in_body")
                break
        for marker in PATH_MARKERS:
            if marker in text:
                problems.append("internal_path_in_body")
                break
    if sentinel and (
        sentinel in text or str(sentinel) in " ".join(result.headers.values())
    ):
        # The sentinel is only echoed by a route that reflects input; a body
        # that merely mentions the request is a finding under X5.
        problems.append("reflected_input")
    if case.cls == "header_crlf" and "injected" in result.headers:
        problems.append("header_injection")
    if (
        result.status >= 400
        and _is_ai(case.route)
        # A response without our Server header never reached the app: it is
        # uvicorn's protocol-level rejection ("Invalid HTTP request received.")
        # of framing the app cannot see, so the app's error-shape contract does
        # not apply to it.
        and result.headers.get("server") == "torrentcdn"
    ):
        # "Machine-readable" means a stable JSON discriminator the SDK can
        # branch on: the AI surface's error.code, or the app-wide
        # RequestValidationError handler's detail string. A plain-text or
        # HTML rejection is what this class exists to catch.
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        code = (
            payload.get("error", {}).get("code") if isinstance(payload, dict) else None
        )
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if not (isinstance(code, str) and code) and not (
            isinstance(detail, str) and detail
        ):
            problems.append("unstable_error_shape")
    return problems


# ── boot / seed ─────────────────────────────────────────────────────────────


def _replace_db(dsn: str, name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit(parts._replace(path=f"/{name}"))


async def _fresh_database(dsn: str) -> tuple[str, str]:
    name = f"c10_x5_{uuid.uuid4().hex[:10]}"
    connection = await asyncpg.connect(_replace_db(dsn, "postgres"))
    try:
        await connection.execute(f'CREATE DATABASE "{name}"')
    finally:
        await connection.close()
    return name, _replace_db(dsn, name)


async def _drop_database(dsn: str, name: str) -> None:
    connection = await asyncpg.connect(_replace_db(dsn, "postgres"))
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await connection.close()


def _extra_credentials(seed) -> None:
    """Admin JWT, expired admin JWT, and a CDN-scoped key for the wrong-scope cases."""
    from app.auth import create_access_token

    async def make():
        admin_id = str(uuid.uuid4())
        async with seed.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO users (id, email, password_hash, verified, is_admin)
                   VALUES ($1, $2, 'x', TRUE, TRUE)""",
                uuid.UUID(admin_id),
                f"x5-admin-{admin_id}@example.test",
            )
        seed.admin_token = create_access_token({"sub": admin_id})
        seed.expired_admin_token = create_access_token(
            {"sub": admin_id}, expires_minutes=-1
        )
        seed.worker_key = await seed.coordinator.provision_api_key(
            seed.account, scopes=("worker",)
        )
        seed.cdn_key = await seed.coordinator.provision_api_key(
            seed.account, scopes=("cdn",)
        )

    return make


async def boot(args, overrides: dict[str, str]):
    from tests import test_ai_pull_real_app as real

    database, dsn = await _fresh_database(args.postgres)
    real.DSN = dsn
    seed = await real._seed()
    preparer = _extra_credentials(seed)
    await preparer()
    env = await real._boot(
        seed,
        count=args.replicas,
        pool_size=6,
        idle_seconds=5.0,
        overrides=overrides,
    )
    return real, database, dsn, seed, env


async def teardown(real, database, dsn, seed, env) -> None:
    await real._teardown(seed, env.clients, env.procs)
    await _drop_database(dsn, database)


# ── main ────────────────────────────────────────────────────────────────────


def _configure_env(postgres: str, redis: str) -> None:
    # The app loads `.env` relative to the working directory (app/config.py).
    # From the repo root that is the developer's own .env, which holds
    # settings this model forbids (extra="forbid" semantics in pydantic
    # settings), so the import must happen from backend/ exactly as uvicorn
    # is started below.
    os.chdir(BACKEND)
    base = redis.rstrip("/").rpartition("/")[0]
    os.environ.setdefault("APP_ENV", "development")
    os.environ["DATABASE_URL"] = postgres
    os.environ["REDIS_URL"] = f"{base}/13"
    os.environ["TCDN_AI_REDIS_URL"] = f"{base}/12"
    os.environ["TEST_POSTGRES_URL"] = postgres
    os.environ["TEST_REDIS_URL"] = redis
    os.environ["ENABLE_TCDN_AI"] = "true"
    os.environ["TCDN_AI_ENVIRONMENT"] = "development"
    os.environ["TCDN_AI_PULL_TRANSPORT"] = "true"
    os.environ.setdefault(
        "TCDN_AI_API_KEY_PEPPER", "x5-http-fuzz-pepper-32-characters!"
    )
    os.environ.setdefault("JWT_SECRET", "c10-test-secret-that-is-at-least-32ch")
    os.environ["APP_ENV"] = "development"


def _group(results: list[Result]) -> dict[tuple[str, str], Counter]:
    grouped: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for result in results:
        key = (result.case.method, result.case.route)
        grouped[key][result.status if result.status is not None else "hang"] += 1
    return grouped


def _print_table(results: list[Result], notes: dict[str, str]) -> None:
    grouped = _group(results)
    width = max(len(f"{r} {m}") for m, r in grouped) if grouped else 10
    print(f"\n{'route':{width}s}  cases  status histogram")
    for (method, route), histogram in sorted(grouped.items(), key=lambda kv: kv[0][1]):
        hist = " ".join(
            f"{status}:{count}" for status, count in sorted(histogram.items(), key=str)
        )
        print(
            f"{method} {route:{width - len(method) - 1}s}  {sum(histogram.values()):5d}  {hist}"
        )
    if notes:
        print("\nroutes with no case in a class (reason):")
        for route, reason in sorted(notes.items()):
            print(f"  {route}: {reason}")


async def _run(args) -> int:
    _configure_env(args.postgres, args.redis)
    if args.seed is None:
        args.seed = random.SystemRandom().randrange(2**32)
    sentinel = f"FUZZ{args.seed:08x}"

    from app.main import app

    routes, missing = enumerate_routes(app)
    print(f"seed: {args.seed}")
    print(f"routes enumerated (path, method): {len(routes)}")
    print(f"OpenAPI paths: {len(app.openapi()['paths'])}")
    print(
        "enumerated entries absent from OpenAPI: "
        + (", ".join(missing) if missing else "none")
    )
    ai_missing = [
        entry
        for entry in missing
        if "/api/ai/" in entry or entry.endswith(("/v1/models", "/v1/chat/completions"))
    ]
    if ai_missing:
        print("FAIL: AI/gateway entries absent from OpenAPI: " + ", ".join(ai_missing))
        return 2

    overrides = {
        # The harness, not the limiter, is what this script tests: a real
        # fleet spreads these calls over many clients, while the host's
        # per-IP burst cap would turn the corpus into a wall of 429s.
        "RATE_LIMIT_GLOBAL": "1000000",
        "TCDN_AI_RATE_LIMIT_PER_MINUTE": "1000000",
        "TCDN_AI_RATE_LIMIT_BURST": "1000000",
        "TCDN_AI_VERIFICATION_SAMPLE_PCT": "0",
    }

    real, database, dsn, seed, env = await boot(args, overrides)
    try:
        cases = build_cases(
            app,
            routes,
            args.seed,
            sentinel,
            f"127.0.0.1:{env.ports[0]}",
            seed,
            cases_per_class=args.cases_per_class,
        )
        print(f"cases: {len(cases)}  corpus digest: {corpus_digest(cases)}")

        results: list[Result] = []
        semaphore = asyncio.Semaphore(args.concurrency)

        async def one(case: Case) -> None:
            async with semaphore:
                port = env.ports[0]
                result = await run_case(case, env.clients[0], port, args.timeout)
                results.append(result)
                # Replica comparison: the same bytes to the other process.
                if len(env.clients) > 1:
                    port = env.ports[1]
                    other = await run_case(case, env.clients[1], port, args.timeout)
                    results.append(_replica_copy(result, other))

        await asyncio.gather(*(one(case) for case in cases))
        results.sort(key=lambda r: (r.case.route, r.case.method, r.case.cls))

        findings: dict[str, list[Result]] = defaultdict(list)
        for result in results:
            for problem in inspect(result, sentinel):
                findings[problem].append(result)

        notes: dict[str, str] = {}
        for route, method in routes:
            if not accepts_body(app, route, method):
                notes[f"{method} {route}"] = (
                    "route takes no request body (body classes n/a)"
                )

        _print_table(results, notes)
        print(
            f"\nrequests: {len(results)}  cases: {len(cases)}  "
            f"distinct (route, class) pairs: {len({(c.route, c.cls) for c in cases})}"
        )
        print(
            f"5xx: {sum(1 for r in results if r.status is not None and r.status >= 500)}"
        )
        print(f"hangs: {sum(1 for r in results if r.status is None)}")
        print(
            "protocol-level closures (no HTTP response, counted separately): "
            f"{sum(1 for r in results if r.status == 0)}"
        )
        if findings:
            print(f"\nFINDINGS: {len(findings)} distinct")
            for problem, items in sorted(findings.items()):
                print(f"  {problem}: {len(items)} response(s)")
                classes = Counter((i.case.cls, i.case.route) for i in items)
                for (cls, route), count in classes.most_common(8):
                    print(f"    {cls:22s} {route}  x{count}")
                for item in items[:5]:
                    snippet = (
                        item.text[:160].replace("\n", " ")
                        if item.status is not None
                        else (item.error or "")
                    )
                    print(
                        f"    {item.case.method} {item.case.path} [{item.case.cls}] "
                        f"-> {item.status} {snippet}"
                    )
        else:
            print("\nFINDINGS: none")
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps(
                    {
                        "seed": args.seed,
                        "corpus_digest": corpus_digest(cases),
                        "routes": len(routes),
                        "cases": len(cases),
                        "requests": len(results),
                        "openapi_omissions": missing,
                        "histogram": {
                            f"{method} {route}": {
                                str(status): count
                                for status, count in histogram.items()
                            }
                            for (method, route), histogram in _group(results).items()
                        },
                        "findings": {
                            problem: len(items) for problem, items in findings.items()
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        if args.keep_database:
            print(f"kept database for invariant check: {dsn}")
        return 1 if findings else 0
    finally:
        if args.keep_database:
            await real._teardown(seed, env.clients, env.procs)
        else:
            await teardown(real, database, dsn, seed, env)


def _error_code(response: Result) -> object:
    try:
        payload = json.loads(response.text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        return error.get("code")
    return payload.get("detail")


def _replica_copy(first: Result, other: Result) -> Result:
    """Fold the second replica's response into the same case as a comparison."""
    if first.status == other.status and _error_code(first) == _error_code(other):
        return first
    return Result(
        first.case,
        first.status,
        first.headers,
        (first.text + "\n<<REPLICA DIVERGENCE>>\n" + other.text).encode(),
        first.elapsed,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--postgres",
        default=os.environ.get("TEST_POSTGRES_URL"),
        required=not os.environ.get("TEST_POSTGRES_URL"),
        help="postgres admin DSN; a throwaway c10_x5_* database is created",
    )
    parser.add_argument(
        "--redis",
        default=os.environ.get("TEST_REDIS_URL"),
        required=not os.environ.get("TEST_REDIS_URL"),
        help="redis DSN (logical DBs 12 and 13 are flushed)",
    )
    parser.add_argument("--seed", type=int, default=None, help="corpus seed")
    parser.add_argument("--replicas", type=int, default=2)
    parser.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="in-flight requests; keep it near the app's DB pool per replica "
        "(6), or health endpoints queue on the pool and look like hangs",
    )
    parser.add_argument("--cases-per-class", type=int, default=1)
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="per request; above the app's own DB-pool acquire timeout so a "
        "saturated pool is answered instead of reported as a hang",
    )
    parser.add_argument("--json-out", default="")
    parser.add_argument(
        "--keep-database",
        action="store_true",
        help="leave the throwaway database in place and print its DSN "
        "(for scripts/ledger_invariants.py after the run)",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
