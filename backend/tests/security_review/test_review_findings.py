"""Proof tests for the adversarial review in docs/security/review/.

Every test here is a *demonstration of existing behaviour* against the local
app (ASGI/TestClient with the suite's mocked DB/Redis). Nothing in application
code is modified: these tests exist so a reviewer can re-run the claim instead
of taking the report's word for it.

Finding ids refer to docs/security/review/SECURITY_REVIEW_2.md:

    R-01  test_public_file_lookup_has_no_visibility_predicate
    R-04  test_analytics_view_inflation_needs_no_account
    R-05  test_health_live_leaks_monitor_error_text
    R-09  test_optional_auth_ignores_password_change_revocation
    R-14  test_simulate_checkout_credits_a_reference_the_server_never_minted
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.auth import (
    create_access_token,
    get_current_user_id,
    get_optional_user_id,
)


def _creds(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


# ── R-01: the public file endpoint has no visibility predicate ───────────────


def test_public_file_lookup_has_no_visibility_predicate(client, mock_conn):
    """``GET /files/public/{file_id}`` resolves a file by id and nothing else.

    The structurally interesting part is not that it 200s — the embed player
    needs that — but that the SQL it issues contains no predicate a revoked or
    expired share could influence. ``share_links.revoked_at`` / ``expires_at``
    / ``max_downloads`` / ``password_hash`` are enforced on
    ``POST /files/share/{token}`` only, so revoking a link leaves this door
    open for anyone who kept the file id.
    """
    file_id = uuid.UUID("66666666-6666-4666-8666-666666666666")
    mock_conn.fetchrow.return_value = {
        "id": file_id,
        "filename": "private.mp4",
        "minio_url": "https://cdn.example/u/11111111-1111-4111-8111-111111111111/private.mp4",
        "torrent_magnet": "magnet:?xt=urn:btih:" + "a" * 40,
        "file_size_mb": 12.0,
    }

    response = client.get(f"/files/public/{file_id}")
    assert response.status_code == 200, response.text

    sql = str(mock_conn.fetchrow.call_args_list[-1].args[0]).lower()
    # The control that should exist, and does not:
    assert "share_state" not in sql
    assert "revoked_at" not in sql
    assert "expires_at" not in sql
    # ...and the response hands back the owner UUID inside the object URL.
    assert "11111111-1111-4111-8111-111111111111" in response.text


# ── R-04: the public analytics beacon is an unauthenticated write ────────────


def test_analytics_view_inflation_needs_no_account(client, mock_conn):
    """Any anonymous caller can increment a file's view counter.

    ``POST /analytics/event`` has no auth dependency by design (the embed
    player posts it). The consequence is that ``views`` — shown to the owner
    and on the public stats endpoint — is attacker-writable for any known file
    id. The per-IP budget (600/min) and the 30/min per-IP-per-file cap only
    bound the rate, not the direction.
    """
    file_id = uuid.UUID("44444444-4444-4444-8444-444444444444")
    # The route reads the file's size to bound the byte counters; give it a row
    # so the event reaches the counter path instead of 404-ing.
    mock_conn.fetchrow.return_value = {"id": file_id, "file_size_mb": 100.0}

    response = client.post(
        "/analytics/event",
        json={
            "file_id": str(file_id),
            "event_type": "peer_joined",
            "bytes_p2p": 0,
            "bytes_origin": 0,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["detail"] == "Event tracked"


# ── R-05: unauthenticated health surface returns raw error text ──────────────


def test_health_live_leaks_monitor_error_text(client, monkeypatch):
    """``GET /api/health/live`` promises "never internal topology" but ships
    ``last_error`` verbatim, which is the monitor's exception string."""
    from app import live_state

    leaking = (
        "TimeoutError: mediamtx http://10.0.3.17:9997/v3/paths/list "
        "unreachable (runOnReady hook -> http://backend:8000/api/internal/...)"
    )
    monkeypatch.setattr(
        live_state,
        "get_live_monitor_health",
        lambda: {
            "monitor_running": True,
            "mediamtx_reachable": False,
            "mediamtx_configured": True,
            "active_channels": 0,
            "last_error": leaking,
        },
    )

    response = client.get("/api/health/live")
    assert response.status_code == 200
    body = response.json()
    assert body["last_error"] == leaking
    # The whole point: an anonymous caller now knows an internal host and port.
    assert "10.0.3.17:9997" in response.text


# ── R-09: get_optional_user_id skips two of the session checks ───────────────


@pytest.mark.asyncio
async def test_optional_auth_ignores_password_change_revocation(monkeypatch):
    """A token revoked by a password change still yields an identity here.

    ``get_current_user_id`` rejects a token minted before the last password /
    privilege change (DB ``security_stamp`` + Redis ``pw_change`` marker).
    ``get_optional_user_id`` performs neither that check nor the logout
    ``jti`` blocklist check. No route currently depends on it (it is dead
    code), so this is a latent hazard rather than a live bypass: the first
    route that uses it inherits a revoked-token hole.
    """
    import datetime as _dt

    import app.auth as auth_mod

    user_id = uuid.UUID("55555555-5555-4555-8555-555555555555")
    token = create_access_token({"sub": str(user_id)})

    # Simulate "the owner changed their password AFTER this token was minted".
    future = _dt.datetime.now(_dt.UTC) + _dt.timedelta(minutes=10)
    monkeypatch.setattr(
        auth_mod, "get_user_security_stamp", _async_return(future)
    )

    # The session dependency refuses it...
    with pytest.raises(HTTPException) as excinfo:
        await get_current_user_id(request=None, credentials=_creds(token))
    assert excinfo.value.status_code == 401

    # ...but the optional dependency happily returns the identity.
    assert await get_optional_user_id(credentials=_creds(token)) == user_id


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner


# ── R-14: the "triple gated" checkout simulator's third gate is missing ──────


@pytest.mark.asyncio
async def test_simulate_checkout_credits_a_reference_the_server_never_minted(
    ai_env, monkeypatch
):
    """The simulate endpoint only needs a *string that looks like* its own
    output.

    routes_console.simulate_checkout() is documented (module docstring) as
    triple-gated, the third gate being "a reference this server minted in
    simulated mode". It actually checks ``reference.startswith("tcdnai-sim-")``
    and parses the pack out of the string, so any authenticated console user
    can mint unlimited credits on a non-production deployment that sets
    TCDN_AI_FAKE_CHECKOUT=1 (the deployment shape the e2e journey needs).
    """
    # The /api/ai/v1 routes are only mounted when ENABLE_TCDN_AI is on at import
    # time (main.py), which this suite does not set — so the handler is invoked
    # directly. That is the same code path the router calls; the auth dependency
    # (get_current_user_id) is exercised separately by the authorization matrix.
    from app.ai.routes_console import simulate_checkout

    monkeypatch.setenv("TCDN_AI_FAKE_CHECKOUT", "1")
    assert ai_env.coordinator.settings.is_production is False

    before = await ai_env.coordinator.store.balance_micro(ai_env.account_id)

    # A reference the server NEVER handed this caller (it never called
    # /billing/checkout at all). Only the string shape is checked.
    invented = f"tcdnai-sim-scale-{uuid.uuid4().hex[:16]}"

    result = await simulate_checkout(
        reference=invented,
        user_id=ai_env.account_id,
        coordinator=ai_env.coordinator,
    )

    assert result["status"] == "paid"
    after = await ai_env.coordinator.store.balance_micro(ai_env.account_id)
    assert after > before, "expected the invented reference to be credited"
