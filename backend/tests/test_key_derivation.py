"""V-11: verification and reset tokens must not be signed with the session key.

The finding: `sha256(JWT_SECRET + "__verify__")` style derivation is
cross-protocol key reuse with weak domain separation, and the `or jwt_secret`
fallbacks in `email_service.py` went further — an empty setting signed reset
links with the very key that mints sessions.

Both are gone: each purpose gets HKDF-SHA256 key material bound to a label, and
an explicitly configured secret still wins.
"""

from __future__ import annotations

import hashlib

import jwt
import pytest

from app.config import _derive_mail_secret, get_settings
from app.keyderivation import derive_purpose_key

SECRET = "a" * 40


class TestDerivePurposeKey:
    def test_it_is_deterministic(self):
        assert derive_purpose_key(SECRET, "x") == derive_purpose_key(SECRET, "x")

    def test_purposes_get_different_keys(self):
        verify = derive_purpose_key(SECRET, "email-verification")
        reset = derive_purpose_key(SECRET, "password-reset")
        assert verify != reset
        assert len(verify) == 32

    def test_a_different_secret_gives_a_different_key(self):
        assert derive_purpose_key(SECRET, "x") != derive_purpose_key("b" * 40, "x")

    def test_it_is_not_a_suffix_hash(self):
        """The pre-fix derivation, spelled out: if this ever matches, the fix
        has been reverted to `sha256(secret + label)`."""
        suffix = hashlib.sha256((SECRET + "__verify__").encode()).hexdigest()
        assert derive_purpose_key(SECRET, "email-verification").hex() != suffix

    def test_empty_inputs_are_refused(self):
        with pytest.raises(ValueError):
            derive_purpose_key("", "x")
        with pytest.raises(ValueError):
            derive_purpose_key(SECRET, "")


class TestMailSecretDerivation:
    def test_the_two_purposes_differ(self):
        assert _derive_mail_secret(SECRET, "email-verification") != _derive_mail_secret(
            SECRET, "password-reset"
        )

    def test_it_matches_the_shared_derivation(self):
        assert _derive_mail_secret(SECRET, "password-reset") == derive_purpose_key(
            SECRET, "password-reset"
        ).hex()

    def test_an_explicit_setting_wins(self):
        settings = get_settings()
        assert settings.jwt_verify_secret != settings.jwt_secret
        assert settings.jwt_reset_secret != settings.jwt_secret


class TestTokensDoNotCrossDecode:
    def test_a_verification_token_is_not_a_reset_token(self):
        from uuid import UUID

        from app.email_service import (
            create_verification_token,
            decode_password_reset_token,
            decode_verification_token,
        )

        uid = UUID("11111111-1111-4111-8111-111111111111")
        token = create_verification_token(uid)
        assert decode_verification_token(token) == str(uid)
        assert decode_password_reset_token(token) is None

    def test_a_reset_token_is_not_a_verification_token(self):
        from uuid import UUID

        from app.email_service import (
            create_password_reset_token,
            decode_password_reset_token,
            decode_verification_token,
        )

        uid = UUID("11111111-1111-4111-8111-111111111111")
        token = create_password_reset_token(uid)
        assert decode_password_reset_token(token) == str(uid)
        assert decode_verification_token(token) is None

    def test_a_session_signed_reset_token_is_refused(self):
        """The `or jwt_secret` fallback meant anyone who could mint a session
        token could mint a password-reset token. A token signed with the session
        key must not decode as a reset token."""
        from app.email_service import decode_password_reset_token

        forged = jwt.encode(
            {
                "sub": "11111111-1111-4111-8111-111111111111",
                "purpose": "reset_password",
                "exp": 2**31,
            },
            get_settings().jwt_secret,
            algorithm="HS256",
        )
        assert decode_password_reset_token(forged) is None
