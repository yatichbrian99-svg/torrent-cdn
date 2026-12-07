"""C10/X5: the HTTP-level fuzzer, and the defects it found.

Two kinds of assertion live here:

* the fuzzer's own contracts — the route set it enumerates is the app's real
  route table (not just the OpenAPI document), the corpus is a pure function of
  the seed, and every route gets at least one case;
* the response contract the corpus checks — no 5xx, no traceback, no internal
  path, and a stable error shape. The full corpus runs against two real uvicorn
  processes in the lane-gated test at the bottom; the path-parameter cases are
  pinned here with the in-process client so the NUL regression cannot come back
  without a lane.

The first finding the corpus produced was a 500: a NUL byte in a path
parameter (`/api/ai/v1/nodes/a%00b/attestation-nonce`, `/api/live/play/a%00b`)
reached asyncpg, whose text codec raises ``ValueError`` on NUL. The fix rejects
such a path with a stable 400 before any handler or store is reached, and this
file is the failing test that came first.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND.parent
SCRIPT = REPO_ROOT / "scripts" / "http_fuzz.py"


def _load_fuzzer():
    spec = importlib.util.spec_from_file_location("http_fuzz", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["http_fuzz"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def fuzzer():
    return _load_fuzzer()


@pytest.fixture(scope="module")
def app_routes(fuzzer):
    from app.main import app

    routes, missing = fuzzer.enumerate_routes(app)
    return app, routes, missing


class TestTheRouteTableIsTheSurface:
    def test_the_route_set_is_the_app_table_not_only_openapi(self, fuzzer, app_routes):
        _app, routes, missing = app_routes
        paths = {path for path, _method in routes}
        assert len(routes) >= 130, len(routes)
        # AI, gateway, console, admin and pull routes must all be present.
        for required in (
            "/api/ai/v1/placements",
            "/api/ai/v1/admin/canaries/load",
            "/api/ai/v1/admin/kill-switch",
            "/api/ai/v1/console/status",
            "/api/ai/v1/billing/webhook",
            "/v1/chat/completions",
            "/v1/models",
        ):
            assert required in paths, required
        # The pull routes are mounted only with the pull flag on; the corpus
        # test below runs the script with that flag, which is where their
        # coverage is proven. Here we only require them when they are mounted.
        if os.environ.get("TCDN_AI_PULL_TRANSPORT", "").lower() in ("1", "true", "yes"):
            for required in (
                "/api/ai/v1/nodes/{node_id}/pull",
                "/api/ai/v1/jobs/{job_id}/pull-start",
                "/api/ai/v1/jobs/{job_id}/pull-frames",
                "/api/ai/v1/jobs/{job_id}/pull-fail",
            ):
                assert required in paths, required
        # A route with no OpenAPI entry is still fuzzed, and the omission is
        # reported rather than silently trusted.
        assert "GET /.well-known/security.txt" in missing
        # Every AI/gateway route is in the schema; if one is not, the omission
        # must be named here, not discovered in production.
        ai_missing = [m for m in missing if "/api/ai/" in m or " /v1/" in m]
        assert ai_missing == [], ai_missing
        print(f"routes enumerated: {len(routes)}; OpenAPI omissions: {missing}")


class TestTheCorpusIsReproducible:
    def test_the_same_seed_builds_the_same_corpus(self, fuzzer, app_routes):
        app, routes, _missing = app_routes
        identity = SimpleNamespace(
            api_key="k",
            worker_key="w",
            cdn_key="c",
            admin_token="a",
            expired_admin_token="e",
            node=SimpleNamespace(node_id="node_x"),
        )
        first = fuzzer.build_cases(app, routes, 4242, "S", "127.0.0.1:1", identity)
        second = fuzzer.build_cases(app, routes, 4242, "S", "127.0.0.1:1", identity)
        third = fuzzer.build_cases(app, routes, 4243, "S", "127.0.0.1:1", identity)
        assert fuzzer.corpus_digest(first) == fuzzer.corpus_digest(second)
        assert fuzzer.corpus_digest(first) != fuzzer.corpus_digest(third)

    def test_every_route_gets_a_case_and_the_classes_are_broad(
        self, fuzzer, app_routes
    ):
        app, routes, _missing = app_routes
        identity = SimpleNamespace(
            api_key="k",
            worker_key="w",
            cdn_key="c",
            admin_token="a",
            expired_admin_token="e",
            node=SimpleNamespace(node_id="node_x"),
        )
        cases = fuzzer.build_cases(app, routes, 7, "S", "127.0.0.1:1", identity)
        covered = {
            (case.route, case.method) for case in cases if case.cls != "wrong_method"
        }
        assert covered == set(routes), set(routes) - covered
        classes = {case.cls for case in cases}
        for required in (
            "wrong_method",
            "no_auth",
            "wrong_scope",
            "expired_admin",
            "baseline",
            "body_missing",
            "body_invalid_json",
            "body_oversize",
            "body_duplicate_keys",
            "body_depth_bomb",
            "body_numbers",
            "body_unicode",
            "header_huge",
            "header_duplicate",
            "header_crlf",
            "body_chunked",
            "body_truncated",
            "content_type_text",
            "content_type_utf16",
        ):
            assert required in classes, required
        assert any(cls.startswith("path_param_") for cls in classes)


class TestANulPathIsRefusedBeforeTheStore:
    """The X5 finding: asyncpg raises ValueError on a NUL in a bound text value,
    which surfaced as a 500 from any route that passed its path parameter to
    SQL. A NUL cannot be a node id or a channel slug, so the request is
    rejected at the edge with a stable 400."""

    @pytest.mark.parametrize(
        "path",
        [
            "/api/ai/v1/nodes/a%00b/attestation-nonce",
            "/api/live/play/a%00b",
        ],
    )
    def test_nul_in_path_is_a_400(self, client, path):
        response = (
            client.post(path, headers={"Authorization": "Bearer x"})
            if ("/api/ai/" in path)
            else client.get(path)
        )
        assert response.status_code == 400, (path, response.status_code, response.text)
        body = response.json()
        assert "error" in body or "detail" in body


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL") or not os.environ.get("TEST_REDIS_URL"),
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
)
def test_the_fuzz_corpus_has_no_5xx_and_no_traceback_in_any_body():
    """The item's own proof: run the corpus against the two-process app and
    assert the report has zero 5xx, hangs, tracebacks and internal paths."""
    seed = 20261206
    with tempfile.TemporaryDirectory(prefix="x5-") as directory:
        report = Path(directory) / "report.json"
        completed = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--seed",
                str(seed),
                "--json-out",
                str(report),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        assert completed.returncode == 0, (
            completed.stdout[-3000:] + completed.stderr[-3000:]
        )
        payload = json.loads(report.read_text())
        findings = payload["findings"]
        assert findings.get("5xx", 0) == 0
        assert findings.get("hang", 0) == 0
        assert findings.get("traceback_in_body", 0) == 0
        assert findings.get("internal_path_in_body", 0) == 0
        assert findings.get("connection_error", 0) == 0
        print(
            f"seed {payload['seed']}: {payload['cases']} cases, "
            f"{payload['requests']} requests, findings {findings}"
        )
