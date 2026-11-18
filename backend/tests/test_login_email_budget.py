"""R-02 follow-up: a failed-login budget keyed on the ACCOUNT, not the address.

The shipped controls bound two things: an (IP, email) lockout of 5 that protects
one account from one address, and a per-IP ceiling of 100 failures. Neither bounds
the attack in between — rotate the address and every new IP gets five fresh
guesses at the same account, for ever. This counter is keyed on the email alone.

The tradeoff is deliberate and tested: a successful password check clears the
counter (so a real user is never locked out by their own typos piling up across
addresses), and hitting the ceiling is recorded as a security event (so a targeted
lockout is visible in the feed rather than silent).
"""

from __future__ import annotations

from uuid import UUID

import pytest

import app.routes.auth as auth_routes
from app.security_events import clear as clear_events
from app.security_events import recent

URL = "/auth/login"
EMAIL = "target@example.com"
USER_ID = UUID("22222222-2222-4222-8222-222222222222")


@pytest.fixture(autouse=True)
def _in_memory_limits(monkeypatch):
    """No Redis: the fallback path is the one that must be correct too."""

    async def _no_redis():
        return None

    monkeypatch.setattr(auth_routes, "get_redis", _no_redis)
    auth_routes._login_email_failures.clear()
    auth_routes._login_ip_failures.clear()
    auth_routes._login_attempts.clear()
    clear_events()
    yield
    auth_routes._login_email_failures.clear()
    auth_routes._login_ip_failures.clear()
    auth_routes._login_attempts.clear()
    clear_events()


@pytest.fixture()
def rotating_ip(monkeypatch):
    """Every request appears to come from a different address."""
    counter = {"n": 0}

    def _next_ip(_request=None):
        counter["n"] += 1
        return f"198.51.100.{counter['n']}"

    monkeypatch.setattr(auth_routes, "get_client_ip", _next_ip)
    return counter


@pytest.fixture()
def limit(monkeypatch):
    from app.config import get_settings

    def _set(value: int):
        monkeypatch.setattr(get_settings(), "rate_limit_login_failures_per_email", value)

    return _set


def _fail(client, email: str = EMAIL):
    return client.post(URL, json={"email": email, "password": "WrongPass123"})


class TestAccountBudget:
    def test_a_rotating_address_cannot_keep_guessing_one_account(
        self, client, mock_conn, rotating_ip, limit
    ):
        limit(3)
        mock_conn.fetchrow.return_value = None
        codes = [_fail(client).status_code for _ in range(4)]
        assert codes == [401, 401, 401, 429], codes
        assert rotating_ip["n"] == 4, "each attempt really did use a new address"

    def test_the_refusal_says_account_not_network(self, client, mock_conn, rotating_ip, limit):
        limit(1)
        mock_conn.fetchrow.return_value = None
        _fail(client)
        resp = _fail(client)
        assert resp.status_code == 429
        assert "for this account" in resp.json()["detail"]

    def test_another_account_is_unaffected(self, client, mock_conn, rotating_ip, limit):
        """Per account, not global: one targeted lockout must not spread."""
        limit(2)
        mock_conn.fetchrow.return_value = None
        _fail(client, EMAIL)
        _fail(client, EMAIL)
        assert _fail(client, EMAIL).status_code == 429
        assert _fail(client, "someone.else@example.com").status_code == 401

    def test_the_default_is_above_human_typos(self):
        from app.config import get_settings

        assert get_settings().rate_limit_login_failures_per_email == 20

    def test_hitting_it_is_visible_in_the_security_feed(
        self, client, mock_conn, rotating_ip, limit
    ):
        limit(2)
        mock_conn.fetchrow.return_value = None
        _fail(client)
        _fail(client)
        _fail(client)  # the refusal
        hits = [e for e in recent(50) if e["type"] == "login_email_budget_hit"]
        assert hits, recent(50)
        assert EMAIL in hits[0]["detail"]
        # The address is what makes a distributed guess legible: the same account
        # refused from a different IP each time is the attack this bounds.
        assert hits[0]["ip"].startswith("198.51.100.")


class TestSuccessClearsIt:
    def test_a_good_password_resets_the_account_counter(
        self, client, mock_conn, rotating_ip, limit, monkeypatch
    ):
        from app.auth import hash_password

        limit(3)
        mock_conn.fetchrow.return_value = None
        _fail(client)
        _fail(client)
        assert len(auth_routes._login_email_failures["target@example.com"]) == 2

        mock_conn.fetchrow.return_value = {
            "id": USER_ID,
            "email": EMAIL,
            "password_hash": hash_password("RightPass123"),
            "verified": True,
            "mfa_enabled": False,
            "is_admin": False,
        }
        monkeypatch.setattr(
            auth_routes,
            "get_settings",
            lambda: type(
                "S",
                (),
                {
                    "email_verification_required": False,
                    "mfa_required": False,
                    "rate_limit_login_failures_per_email": 3,
                    "rate_limit_login_failures_email_window": 900,
                    "rate_limit_login_failures_per_ip": 100,
                    "rate_limit_login_failures_window": 900,
                    "access_token_expire_minutes": 60,
                },
            )(),
        )
        # Two failures, one short of the ceiling: the real owner still gets in,
        # and that success wipes the counter instead of leaving the next typo to
        # trip it.
        resp = client.post(URL, json={"email": EMAIL, "password": "RightPass123"})
        assert resp.status_code == 200, resp.text
        assert EMAIL not in auth_routes._login_email_failures

    def test_a_tripped_budget_refuses_even_the_right_password(
        self, client, mock_conn, rotating_ip, limit, monkeypatch
    ):
        """The documented cost of keying on the account: a targeted lockout bites.

        Once the counter is at the ceiling the check happens BEFORE any password
        work, so the real owner is refused for the window too. That is the price
        of bounding a distributed guess, and it is why the ceiling is 20 and why
        the refusal is a recorded security event.
        """
        from app.auth import hash_password

        limit(2)
        mock_conn.fetchrow.return_value = {
            "id": USER_ID,
            "email": EMAIL,
            "password_hash": hash_password("RightPass123"),
            "verified": True,
            "mfa_enabled": False,
            "is_admin": False,
        }
        _fail(client)
        _fail(client)
        resp = client.post(URL, json={"email": EMAIL, "password": "RightPass123"})
        assert resp.status_code == 429
        assert "for this account" in resp.json()["detail"]
        assert [e for e in recent(50) if e["type"] == "login_email_budget_hit"]


class TestExistingControlsStillHold:
    def test_the_ip_email_lockout_still_trips_first(self, client, mock_conn, monkeypatch):
        """One address, one account: the 5/15 lockout answers before the budget."""
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "rate_limit_login_failures_per_email", 20)
        mock_conn.fetchrow.return_value = None
        codes = [_fail(client).status_code for _ in range(6)]
        assert codes[:5] == [401] * 5, codes
        assert codes[5] == 429
        resp = _fail(client)
        assert "Too many login attempts" in resp.json()["detail"]
