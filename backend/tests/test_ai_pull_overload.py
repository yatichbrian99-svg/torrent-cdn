# ruff: noqa: F811 — fixtures are imported from test_ai_pull for reuse.
"""C6b/A5: overload is shed with a stable, retryable answer.

Fifty clients against twenty single-slot workers is expected to exceed
capacity. The question is what happens then: a fast 503 that names the code and
carries ``Retry-After`` (the default), or a bounded wait for a worker that
parks inside a configured deadline. Both end in the same code, so a client
cannot tell the difference except by latency.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from app.ai.errors import NoEligibleWorker
from app.ai.routes import _RETRY_AFTER_FOR_CODE
from tests.test_ai_pull import _place, _put_park, pull_env  # noqa: F401


def _with_wait(env, seconds: float):
    updated = env.ai.settings.model_copy(
        update={"pull_dispatch_wait_seconds": seconds}
    )
    env.ai.settings = updated
    env.ai.coordinator.settings = updated
    return env


@pytest.mark.asyncio
async def test_no_parked_worker_sheds_at_once_with_retry_after(pull_env):
    env = _with_wait(pull_env, 0.0)
    started = time.monotonic()
    with pytest.raises(NoEligibleWorker):
        await _place(env)
    # Fast: no wait loop ran. The exact bound is generous to stay unflaky.
    assert time.monotonic() - started < 0.5
    assert _RETRY_AFTER_FOR_CODE["no_eligible_worker"] == "1"


@pytest.mark.asyncio
async def test_a_bounded_wait_serves_a_worker_that_parks_inside_the_deadline(
    pull_env,
):
    env = _with_wait(pull_env, 2.0)

    async def park_soon():
        await asyncio.sleep(0.2)
        await _put_park(env)

    task = asyncio.create_task(park_soon())
    try:
        placement = await _place(env)
    finally:
        await task
    assert placement.job_id
    assert env.pull.metrics.snapshot()["dispatch_waits"] >= 1


@pytest.mark.asyncio
async def test_the_deadline_is_a_hard_ceiling(pull_env):
    env = _with_wait(pull_env, 0.3)
    started = time.monotonic()
    with pytest.raises(NoEligibleWorker):
        await _place(env)
    elapsed = time.monotonic() - started
    assert 0.25 <= elapsed < 2.0, elapsed
