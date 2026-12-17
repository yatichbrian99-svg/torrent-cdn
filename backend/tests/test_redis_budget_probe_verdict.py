"""C7/B2: the budget probe must be able to say no.

The C6b probe computed ``all(...)`` over its children, and ``all`` of nothing is
True. A child that produced no JSON, or a two-process run whose pools closed
before the first CLIENT LIST sample, therefore reported ``ok=True`` — with
``peak 1`` and no roles. These tests pin every clause of the verdict.
"""

from __future__ import annotations

import argparse

from scripts.redis_budget_probe import _verdict


def _args(**overrides) -> argparse.Namespace:
    base = {
        "processes": 1,
        "park_pool_size": 2,
        "maxclients": 50,
        "hold_seconds": 2.0,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _child(parks: int = 2, **steps) -> dict:
    merged = {"parks_held": parks, **steps}
    return {"label": "p0", "pid": 1, "steps": merged}


def _report(children, peak_total=20, rejected=0) -> dict:
    return {
        "children": children,
        "clients": {
            "peak_total": peak_total,
            "peak_roles": {"pull-park": 2},
            "rejected_connections": rejected,
        },
    }


def test_a_healthy_single_process_run_passes():
    ok, verdict = _verdict(_report([_child(park_above_capacity_refused=True)]), _args())
    assert ok, verdict
    assert verdict["reasons"] == []


def test_no_children_cannot_pass():
    ok, verdict = _verdict(_report([]), _args())
    assert not ok
    assert "expected 1 child result(s), got 0" in verdict["reasons"]


def test_a_child_error_cannot_pass():
    ok, verdict = _verdict(_report([{"error": "child exited 1"}]), _args())
    assert not ok
    assert any("child 0 error" in reason for reason in verdict["reasons"])


def test_a_child_with_no_steps_cannot_pass():
    ok, verdict = _verdict(_report([{"label": "p0", "steps": {}}]), _args())
    assert not ok
    assert "child 0 reported no steps" in verdict["reasons"]


def test_a_false_step_cannot_pass():
    ok, verdict = _verdict(_report([_child(claim_push=False)]), _args())
    assert not ok
    assert any("claim_push" in reason for reason in verdict["reasons"])


def test_the_sampler_never_seeing_the_children_cannot_pass():
    ok, verdict = _verdict(_report([_child()], peak_total=1), _args())
    assert not ok
    assert "the sampler never saw the children (peak <= 1)" in verdict["reasons"]


def test_a_rejected_connection_cannot_pass():
    ok, verdict = _verdict(_report([_child()], rejected=1), _args())
    assert not ok
    assert "the server rejected a connection" in verdict["reasons"]


def test_a_short_park_pool_cannot_pass():
    ok, verdict = _verdict(_report([_child(parks=1)]), _args())
    assert not ok
    assert any("held 1 park slots" in reason for reason in verdict["reasons"])


def test_two_processes_need_two_results():
    ok, verdict = _verdict(_report([_child()]), _args(processes=2))
    assert not ok
    assert "expected 2 child result(s), got 1" in verdict["reasons"]
