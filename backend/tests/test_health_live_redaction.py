"""`/api/health/live` must never carry the monitor's raw error text (R-05).

The route is unauthenticated. It used to publish `last_error`, which is whatever
the last failed monitor tick raised — in practice a MediaMTX URL, a driver string
or a host name. It now publishes a stable code and a timestamp, and the message
stays server-side.

These tests set a deliberately hostile last-error value and assert it cannot be
read from the public body, in the shape it is stored *and* in the shapes a naive
`str()` would produce.
"""

from __future__ import annotations

import json

from app import live_state

SECRET_URL = "http://mediamtx-internal:9997/v3/paths/list?token=hunter2"


def _set_error(message: str = SECRET_URL) -> None:
    live_state._monitor_last_error = message
    live_state._monitor_last_error_code = "monitor_tick_failed:ConnectError"
    live_state._monitor_last_error_at = 1_764_000_000.0


def test_public_health_live_does_not_leak_the_monitor_message(client):
    _set_error()
    try:
        response = client.get("/api/health/live")
    finally:
        live_state._monitor_last_error = None
        live_state._monitor_last_error_code = None
        live_state._monitor_last_error_at = None

    assert response.status_code == 200
    body = response.text
    assert SECRET_URL not in body
    assert "hunter2" not in body
    assert "mediamtx-internal" not in body
    # Nor a substring of it: a truncated form is still a disclosure.
    assert "9997" not in body


def test_public_health_live_reports_a_stable_code_instead(client):
    _set_error()
    try:
        payload = client.get("/api/health/live").json()
    finally:
        live_state._monitor_last_error = None
        live_state._monitor_last_error_code = None
        live_state._monitor_last_error_at = None

    assert payload["last_error_code"] == "monitor_tick_failed:ConnectError"
    assert payload["last_error_at"] == 1_764_000_000.0
    assert "last_error" not in payload


def test_the_monitor_health_dict_has_no_raw_message_field():
    health = live_state.get_live_monitor_health()
    assert "last_error" not in health
    assert set(health) >= {"last_error_code", "last_error_at"}


def test_the_detail_is_still_available_server_side():
    """The fix removes the disclosure, not the diagnostic."""
    _set_error()
    try:
        assert live_state.get_live_monitor_error_detail() == SECRET_URL
    finally:
        live_state._monitor_last_error = None


def test_a_monitor_tick_error_never_reaches_the_public_body(client, monkeypatch):
    """End to end through the real tick body: raise inside `_monitor_tick`."""
    import asyncio

    async def boom() -> None:
        raise ConnectionError(SECRET_URL)

    monkeypatch.setattr(live_state, "_monitor_tick", boom)

    class _Settings:
        monitor_interval = 2
        mediamtx_api_url = None
        hls_segment_duration = 4

    monkeypatch.setattr("app.live_settings.get_live_settings", lambda: _Settings())
    asyncio.run(live_state._monitor_tick_guarded())

    try:
        body = client.get("/api/health/live").text
    finally:
        live_state._monitor_last_error = None
        live_state._monitor_last_error_code = None
        live_state._monitor_last_error_at = None

    assert SECRET_URL not in body
    assert "hunter2" not in body
    assert json.loads(body)["last_error_code"] == "monitor_tick_failed:ConnectionError"
