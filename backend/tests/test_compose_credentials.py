"""The dev stack must not ship a well-known account name or password default.

V-14 in `docs/security/ASSESSMENT.md`: "`docker-compose.yml` defaults the MinIO
*user* while still requiring the password via `:?` ... it advertises a
well-known account name." Every credential in the compose file is a
`${VAR:?message}` (fail closed) or an explicit test value, so a missing variable
is an error rather than `minioadmin`.

These tests read the committed compose file, so a future `:-<default>` on a
credential fails here rather than on the next deployment.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"

#: Credential-shaped environment keys. A `:-` default on any of these is the
#: finding: the value is what an attacker tries first. `POSTGRES_USER` is not in
#: the list on purpose — a database *name* is not a secret, its password is (and
#: that one is required), so defaulting it costs nothing and keeps the stack
#: usable. `MINIO_ROOT_USER` is different because V-14 is specifically about
#: advertising a well-known account name for the object store.
CREDENTIAL_KEYS = (
    "MINIO_ROOT_USER",
    "MINIO_ROOT_PASSWORD",
    "MINIO_ACCESS_KEY",
    "MINIO_SECRET_KEY",
    "POSTGRES_PASSWORD",
    "JWT_SECRET",
    "MEDIAMTX_HOOK_SECRET",
)

#: Dev-only values that may carry a default because they are visibly invalid and
#: the code that consumes them fails closed: a checkout with this key gets a 502,
#: it cannot take money. Anything that *could* be a live key must not default.
PLACEHOLDER_DEFAULTS = {"PAYSTACK_SECRET_KEY": "sk_test_xxx"}


def _compose_text() -> str:
    assert COMPOSE.is_file(), COMPOSE
    return COMPOSE.read_text()


def test_no_credential_has_a_default_value():
    text = _compose_text()
    offenders = []
    for key in CREDENTIAL_KEYS:
        for match in re.finditer(rf"\b{key}:\s*\$\{{[^}}]*\}}", text):
            expression = match.group(0)
            # `:?` = required, `:-` = default, no operator = empty fallback.
            if ":-" in expression:
                offenders.append(expression.strip())
    assert not offenders, (
        "compose gives these credentials a default value: " + ", ".join(offenders)
    )


def test_a_payment_key_default_is_an_obvious_placeholder():
    """`sk_test_xxx` is fine (checkout 502s); a default that looks like a real
    key would take real card payments in whatever environment loaded it."""
    text = _compose_text()
    for key, placeholder in PLACEHOLDER_DEFAULTS.items():
        match = re.search(rf"\b{key}:\s*\$\{{{key}:-([^}}]*)\}}", text)
        if match is None:
            continue
        assert match.group(1) == placeholder, f"{key} defaults to {match.group(1)!r}"


def test_the_minio_user_is_required_not_defaulted():
    text = _compose_text()
    assert "minioadmin" not in text
    # Both the store's own credential and the backend's view of it.
    assert text.count("MINIO_ROOT_USER: ${MINIO_ROOT_USER:?") == 1
    assert text.count("MINIO_ACCESS_KEY: ${MINIO_ROOT_USER:?") == 1


def test_every_workflow_that_starts_the_stack_provides_the_minio_user():
    """The compose file now requires MINIO_ROOT_USER, so every CI job that runs
    `docker compose up` has to supply it or the stack fails to start."""
    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    assert workflows
    for path in workflows:
        text = path.read_text()
        if "MINIO_ROOT_PASSWORD" not in text:
            continue
        assert "MINIO_ROOT_USER" in text, path.name
