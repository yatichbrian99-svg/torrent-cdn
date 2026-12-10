"""The SDK retries a coordinator store outage, and only that (R2a).

A 503 carrying ``ticket_store_unavailable`` or ``rate_limit_unavailable`` means
the coordinator's Redis is briefly unreachable — the job was never judged, so a
retry is safe and the coordinator's ``Retry-After`` says how long to wait. Every
other 503 keeps its old meaning (``no_eligible_worker``) and is raised at once.
"""

from __future__ import annotations

import httpx
import pytest

from tcdn_ai_sdk.client import Client
from tcdn_ai_sdk.errors import (
    NoEligibleWorkerError,
    StoreUnavailableError,
    WorkerUnavailableError,
)


def _client(handler) -> Client:
    return Client(
        api_key="tcdn_ai_" + "x" * 40,
        base_url="http://127.0.0.1:9",
        max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _outage(code: str) -> httpx.Response:
    return httpx.Response(
        503,
        json={"error": {"code": code, "message": "store unavailable"}},
        headers={"Retry-After": "0"},
    )


@pytest.mark.parametrize("code", ["ticket_store_unavailable", "rate_limit_unavailable"])
def test_a_store_outage_is_retried_until_it_clears(code):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 3:
            return _outage(code)
        return httpx.Response(200, json={"ok": True})

    assert _client(handler)._request("GET", "/api/ai/v1/status") == {"ok": True}
    assert len(calls) == 3


def test_a_store_outage_that_persists_surfaces_after_the_budget():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return _outage("ticket_store_unavailable")

    with pytest.raises(StoreUnavailableError) as excinfo:
        _client(handler)._request("GET", "/api/ai/v1/status")
    assert excinfo.value.code == "ticket_store_unavailable"
    # max_retries=2 means three attempts, no more.
    assert len(calls) == 3


def test_a_generic_503_is_not_retried():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(
            503, json={"error": {"code": "no_eligible_worker", "message": "none"}}
        )

    with pytest.raises(NoEligibleWorkerError):
        _client(handler)._request("GET", "/api/ai/v1/status")
    assert len(calls) == 1


@pytest.mark.parametrize("code", ["worker_stream_incomplete", "worker_stream_failed"])
def test_a_broken_worker_stream_is_not_a_routing_answer(code):
    """F1-f: the worker's stream broke, so say that, not `no_eligible_worker`.

    The request was valid and routing did find a worker. The SDK raises
    ``WorkerUnavailableError``, which a caller can retry by re-issuing the same
    request (it lands on a different worker); it is not retried automatically —
    only the two store-outage codes are — so the failure surfaces immediately.
    """
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(
            503,
            json={
                "error": {
                    "code": code,
                    "message": "worker frame did not authenticate",
                }
            },
        )

    with pytest.raises(WorkerUnavailableError) as info:
        _client(handler)._request("GET", "/api/ai/v1/status")
    assert not isinstance(info.value, NoEligibleWorkerError)
    assert info.value.code == code
    assert info.value.status_code == 503
    assert len(calls) == 1


def test_retry_after_is_honoured_over_the_local_schedule():
    response = httpx.Response(
        503,
        json={"error": {"code": "rate_limit_unavailable"}},
        headers={"Retry-After": "7"},
    )
    assert Client._retry_delay(0, response) == 7.0
    # Absurd values are capped instead of sleeping for hours.
    capped = httpx.Response(
        503,
        json={"error": {"code": "rate_limit_unavailable"}},
        headers={"Retry-After": "9999"},
    )
    assert Client._retry_delay(0, capped) == 30.0
