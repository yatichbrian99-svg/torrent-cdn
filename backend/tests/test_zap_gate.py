"""Tests for the ZAP gate (`.github/zap/summarise.py`).

The gate is the thing that decides whether a scanner finding fails the build, so
its acceptance conditions are tested here rather than trusted. Alert 40018 is
accepted only when **every** condition holds for an instance: the path is one of
the five reviewed ones, that path's instance count is within its recorded
ceiling, scanner `evidence` is empty, there is no 5xx on the path, and no database
error text on it. The exception as a whole also expires on a date and is pinned to
the digest of `app/ai/store.py`.

Every test below breaks exactly one condition and requires the gate to fail, so
none of them can pass vacuously.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
GATE = REPO / ".github" / "zap" / "summarise.py"
STORE = REPO / "backend" / "app" / "ai" / "store.py"
#: A date inside the exception's 60-day window. Pinned so the suite does not start
#: failing on its own the day the exception expires — that check is tested
#: explicitly, with a date of its own, below.
TODAY = "2026-11-16"


def _alert(plugin: str, risk: int, instances: list[dict], alert: str = "SQL Injection") -> dict:
    return {
        "site": [
            {
                "alerts": [
                    {
                        "pluginid": plugin,
                        "alert": alert,
                        "riskcode": str(risk),
                        "confidence": "2",
                        "instances": [
                            {
                                "uri": i["uri"],
                                "param": i.get("param", "x"),
                                "attack": i.get("attack", "1'--"),
                                "evidence": i.get("evidence", ""),
                            }
                            for i in instances
                        ],
                    }
                ]
            }
        ]
    }


def _run(
    tmp_path: pathlib.Path,
    alerts_by_pass: dict[str, dict],
    proxy_lines: list[str],
    today: str = TODAY,
    store: pathlib.Path | None = None,
):
    reports = tmp_path / "reports"
    reports.mkdir()
    for mode in ("unauth", "auth", "auth-ai"):
        payload = alerts_by_pass.get(mode, {"site": []})
        (reports / f"{mode}.json").write_text(json.dumps(payload))
    log = tmp_path / "proxy.log"
    log.write_text("\n".join(proxy_lines) + "\n")
    return subprocess.run(
        [
            sys.executable,
            str(GATE),
            "--reports",
            str(reports),
            "--out",
            str(tmp_path / "summary.md"),
            "--proxy-log",
            str(log),
            "--store-path",
            str(store or STORE),
            "--today",
            today,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


BASE_LOG = [
    "auth-proxy POST /api/ai/v1/attestations -> 401",
    "auth-proxy POST /api/ai/v1/placements -> 429",
    "auth-proxy GET /api/ai/v1/models -> 200",
]


def test_40018_with_empty_evidence_and_a_clean_path_is_accepted(tmp_path):
    result = _run(
        tmp_path,
        {"auth-ai": _alert("40018", 3, [{"uri": "http://h/api/ai/v1/attestations"}])},
        BASE_LOG,
    )
    assert result.returncode == 0, result.stderr
    assert "HIGH (accepted)" in result.stdout
    assert "accepted for **1 instance(s)**" in result.stdout


def test_40018_with_scanner_evidence_fails(tmp_path):
    result = _run(
        tmp_path,
        {
            "auth-ai": _alert(
                "40018",
                3,
                [
                    {
                        "uri": "http://h/api/ai/v1/attestations",
                        "evidence": "syntax error at or near",
                    }
                ],
            )
        },
        BASE_LOG,
    )
    assert result.returncode == 1
    assert "scanner captured evidence" in result.stderr


def test_40018_with_a_5xx_on_its_path_fails(tmp_path):
    result = _run(
        tmp_path,
        {"auth-ai": _alert("40018", 3, [{"uri": "http://h/api/ai/v1/attestations"}])},
        BASE_LOG + ["auth-proxy POST /api/ai/v1/attestations -> 500"],
    )
    assert result.returncode == 1
    assert "5xx response(s) on this path" in result.stderr


def test_40018_with_database_error_text_on_its_path_fails(tmp_path):
    result = _run(
        tmp_path,
        {"auth-ai": _alert("40018", 3, [{"uri": "http://h/api/ai/v1/placements"}])},
        BASE_LOG + ["auth-proxy POST /api/ai/v1/placements -> 422 DBERR"],
    )
    assert result.returncode == 1
    assert "database error text" in result.stderr


def test_40018_on_a_path_the_pass_never_reached_fails(tmp_path):
    """No request on the path means no evidence; that is not a pass."""
    result = _run(
        tmp_path,
        {"auth-ai": _alert("40018", 3, [{"uri": "http://h/api/ai/v1/nodes/register"}])},
        BASE_LOG,
    )
    assert result.returncode == 1
    assert "unobserved, not clean" in result.stderr


def test_another_high_alert_is_never_accepted(tmp_path):
    result = _run(
        tmp_path,
        {
            "auth": _alert(
                "89", 3, [{"uri": "http://h/api/live/heartbeat"}], alert="Something Else"
            )
        },
        BASE_LOG,
    )
    assert result.returncode == 1
    assert "not covered by the documented exception" in result.stderr


def test_40018_on_a_path_outside_the_reviewed_five_fails(tmp_path):
    """A path the review never covered is a new observation, not an extension.

    The instance here is otherwise perfect — empty evidence, exercised, 4xx on
    the path — so the only thing that can fail it is the path scope.
    """
    result = _run(
        tmp_path,
        {
            "auth-ai": _alert(
                "40018", 3, [{"uri": "http://h/api/ai/v1/nodes/heartbeat"}]
            )
        },
        BASE_LOG + ["auth-proxy POST /api/ai/v1/nodes/heartbeat -> 400"],
    )
    assert result.returncode == 1
    assert "outside the five reviewed paths" in result.stderr


def test_more_instances_than_the_recorded_ceiling_fails(tmp_path):
    instances = [{"uri": "http://h/api/ai/v1/placements"} for _ in range(6)]
    result = _run(tmp_path, {"auth-ai": _alert("40018", 3, instances)}, BASE_LOG)
    assert result.returncode == 1
    assert "over ceiling" in result.stderr
    assert "ceiling 5" in result.stderr


def test_the_exception_expires_on_its_date(tmp_path):
    result = _run(
        tmp_path,
        {"auth-ai": _alert("40018", 3, [{"uri": "http://h/api/ai/v1/attestations"}])},
        BASE_LOG,
        today="2027-01-15",
    )
    assert result.returncode == 1
    assert "expired on 2027-01-15" in result.stderr


def test_a_changed_store_file_forces_a_re_review(tmp_path):
    store = tmp_path / "store.py"
    store.write_text("# the queries this exception rests on were edited\n")
    result = _run(
        tmp_path,
        {"auth-ai": _alert("40018", 3, [{"uri": "http://h/api/ai/v1/attestations"}])},
        BASE_LOG,
        store=store,
    )
    assert result.returncode == 1
    assert "changed since the review" in result.stderr


def test_a_missing_store_file_is_an_error_not_a_pass(tmp_path):
    result = _run(
        tmp_path,
        {"auth-ai": _alert("40018", 3, [{"uri": "http://h/api/ai/v1/attestations"}])},
        BASE_LOG,
        store=tmp_path / "not-there.py",
    )
    assert result.returncode == 2
    assert "tripwire" in result.stderr


def test_the_summary_records_the_scope_and_the_expiry(tmp_path):
    result = _run(
        tmp_path,
        {"auth-ai": _alert("40018", 3, [{"uri": "http://h/api/ai/v1/attestations"}])},
        BASE_LOG,
    )
    assert result.returncode == 0, result.stderr
    summary = (tmp_path / "summary.md").read_text()
    assert "## Exception scope" in summary
    assert "2027-01-15" in summary
    assert "/api/ai/v1/placements" in summary


def test_a_missing_proxy_log_is_not_a_pass(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    for mode in ("unauth", "auth", "auth-ai"):
        (reports / f"{mode}.json").write_text(json.dumps({"site": []}))
    result = subprocess.run(
        [
            sys.executable,
            str(GATE),
            "--reports",
            str(reports),
            "--out",
            str(tmp_path / "summary.md"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "cannot be\nchecked" in result.stderr or "cannot be" in result.stderr


@pytest.mark.parametrize("mode", ["unauth", "auth", "auth-ai"])
def test_a_missing_report_is_an_error_not_a_pass(tmp_path, mode):
    reports = tmp_path / "reports"
    reports.mkdir()
    for other in ("unauth", "auth", "auth-ai"):
        if other != mode:
            (reports / f"{other}.json").write_text(json.dumps({"site": []}))
    log = tmp_path / "proxy.log"
    log.write_text("\n".join(BASE_LOG) + "\n")
    result = subprocess.run(
        [
            sys.executable,
            str(GATE),
            "--reports",
            str(reports),
            "--out",
            str(tmp_path / "summary.md"),
            "--proxy-log",
            str(log),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
