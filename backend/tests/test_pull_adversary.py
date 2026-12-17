"""C7 / Part 3: every attack in scripts/pull_adversary.py is refused (real app).

The table is written next to the run so the report can paste it; the assertion
here is the part that can fail CI: a response that is accepted, or accepted with
a 5xx (which means the request reached code it should never reach), fails.
"""

from __future__ import annotations

import json
import os

import pytest
import pytest_asyncio

from scripts.pull_adversary import run_all
from tests.test_ai_pull_real_app import real_app  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL") or not os.environ.get("TEST_REDIS_URL"),
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
)


@pytest_asyncio.fixture
async def adversary_rows(real_app):  # noqa: F811
    rows = await run_all(real_app)
    path = os.environ.get("TCDN_ADVERSARY_OUT")
    if path:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(rows, handle, indent=2, default=str)
    return rows


@pytest.mark.asyncio
async def test_every_attack_is_refused_without_side_effects(adversary_rows):
    bypasses = [row for row in adversary_rows if not row["blocked"]]
    changed = [row for row in adversary_rows if row["state_changed"]]
    assert not bypasses, bypasses
    assert not changed, changed


@pytest.mark.asyncio
async def test_no_attack_reaches_an_unhandled_error(adversary_rows):
    # 503 is the capacity answer (this fixture parks no worker for gateway
    # requests); anything else >= 500 means the request reached code that should
    # have refused it before doing work.
    server_errors = [
        row
        for row in adversary_rows
        if row["status"] is not None and row["status"] >= 500 and row["status"] != 503
    ]
    assert not server_errors, server_errors
