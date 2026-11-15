"""
Two-factor authentication (TOTP, RFC 6238) — stdlib only.

Deliberately no third-party dependency (pyotp): HMAC-SHA1 TOTP is a few dozen
lines of stdlib (hmac/base64/struct/secrets), and this project's posture is
dependency-minimal (see requirements.txt). Standard 30-second window, 6 digits,
SHA-1 — interoperable with Google Authenticator, Authy, 1Password, etc.

Backup codes are single-use recovery credentials (10 × 10 chars, unambiguous
alphabet). Only HMAC-SHA256 hashes are stored, keyed with a pepper derived from
the app secret, so a database leak exposes neither usable codes nor anything
that can be cracked offline (V-07).
"""
import base64
import hashlib
import hmac
import secrets
import struct
import time
import urllib.parse
from datetime import UTC, datetime, timedelta

import jwt
from jwt.exceptions import InvalidTokenError

from .config import get_settings
from .keyderivation import derive_purpose_key

# 10-char codes, alphabet without 0/O/1/I (no ambiguous characters when typed
# by hand or read aloud).
BACKUP_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
BACKUP_CODE_LENGTH = 10
BACKUP_CODE_COUNT = 10


def generate_totp_secret() -> str:
    """20 random bytes, base32-encoded (the standard authenticator-app format)."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")


def totp_code(secret: str, at_epoch: float | None = None) -> str:
    """RFC 6238 TOTP code (6 digits) for `secret` at `at_epoch` (default: now)."""
    key = base64.b32decode(secret, casefold=True)
    counter = struct.pack(
        ">Q",
        int(at_epoch if at_epoch is not None else time.time()) // 30,
    )
    digest = hmac.new(key, counter, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % 1_000_000:06d}"


def totp_step(
    secret: str, code: str, window: int = 1, at_epoch: float | None = None
) -> int | None:
    """The 30-second step boundary `code` matched, or None.

    Returning the step rather than a bare bool is what makes replay refusal
    possible: a code stays valid for its whole step plus ±`window` of drift, so
    "the code is still correct" is not the same as "this code has not been used"
    (V-07). The caller claims the step and refuses anything not newer.
    """
    if not code or len(code) != 6 or not code.isdigit():
        return None
    now = int(at_epoch if at_epoch is not None else time.time())
    for step in range(-window, window + 1):
        boundary = (now + step * 30) // 30 * 30
        if hmac.compare_digest(totp_code(secret, now + step * 30), code):
            return boundary
    return None


def verify_totp(secret: str, code: str, window: int = 1) -> bool:
    """Verify a 6-digit code with ±`window` steps (30s each) of clock drift."""
    return totp_step(secret, code, window=window) is not None


def generate_backup_codes(count: int = BACKUP_CODE_COUNT) -> list[str]:
    """Generate `count` single-use backup codes (secrets.choice — CSPRNG)."""
    return [
        "".join(secrets.choice(BACKUP_CODE_ALPHABET) for _ in range(BACKUP_CODE_LENGTH))
        for _ in range(count)
    ]


#: Prefix on the stored form, so a legacy bare-SHA-256 entry (written before
#: V-07 was fixed) is distinguishable from a keyed one and can still verify.
BACKUP_CODE_HASH_PREFIX = "hmac-sha256$"


def _backup_code_key() -> bytes:
    """Pepper for backup-code hashes.

    Derived from `JWT_SECRET` with a purpose label instead of being the secret
    itself: rotating the JWT secret invalidates outstanding backup codes (they
    are re-issuable from the console, and they were going to be invalidated by
    the session rotation that comes with the change anyway), and no other use of
    the secret can produce this key. Read on every call, not cached, so a
    rotation takes effect without a restart.
    """
    return derive_purpose_key(
        get_settings().jwt_secret, "mfa-backup-codes"  # type: ignore[arg-type]
    )


def hash_backup_code(code: str) -> str:
    """HMAC-SHA256 of `code` under the app pepper — not a bare hash.

    A leaked `users` table used to hand an attacker `sha256(10-char code)`: a
    32-symbol alphabet and ~2^50 space is crackable with a GPU rig, and every
    hash was independent evidence. Keyed, the same table is useless without the
    app secret, which is not in the database (V-07).
    """
    digest = hmac.new(
        _backup_code_key(), code.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return BACKUP_CODE_HASH_PREFIX + digest


def hash_backup_codes(codes: list[str]) -> list[str]:
    return [hash_backup_code(c) for c in codes]


def backup_code_matches(stored_hashes: list[str], code: str) -> bool:
    """Constant-time-ish membership check against keyed (or legacy) hashes."""
    if not code:
        return False
    keyed = hash_backup_code(code)
    legacy = hashlib.sha256(code.encode("utf-8")).hexdigest()
    for stored in stored_hashes:
        if not isinstance(stored, str):
            continue
        if stored.startswith(BACKUP_CODE_HASH_PREFIX):
            if hmac.compare_digest(keyed, stored):
                return True
        elif hmac.compare_digest(legacy, stored):
            # Pre-V-07 row: the only way it can still match. Accepted so no
            # user loses the recovery path on deploy; removed on first use.
            return True
    return False


def consume_backup_code(stored_hashes: list[str], code: str) -> list[str] | None:
    """Remaining hashes with the matching one removed, or None if no match.

    Single place that decides which stored entry a submitted code consumed, so
    the two verification paths (login confirm and the MFA-disable flow) cannot
    drift — one of them used to do its own bare `sha256` comparison.
    """
    if not code:
        return None
    keyed = hash_backup_code(code)
    legacy = hashlib.sha256(code.encode("utf-8")).hexdigest()
    for index, stored in enumerate(stored_hashes):
        if not isinstance(stored, str):
            continue
        if stored.startswith(BACKUP_CODE_HASH_PREFIX):
            if hmac.compare_digest(keyed, stored):
                return stored_hashes[:index] + stored_hashes[index + 1 :]
        elif hmac.compare_digest(legacy, stored):
            return stored_hashes[:index] + stored_hashes[index + 1 :]
    return None


def otpauth_uri(secret: str, email: str) -> str:
    """otpauth:// URI for authenticator-app QR scanning / manual entry.

    The label renders as ``TorrentCDN:account@example.com`` (colon and @ are
    URI sub-delims — kept literal so authenticator apps parse the issuer
    prefix; everything else is percent-encoded)."""
    label = urllib.parse.quote(f"TorrentCDN:{email}", safe=":@")
    return (
        f"otpauth://totp/{label}?secret={secret}"
        "&issuer=TorrentCDN&algorithm=SHA1&digits=6&period=30"
    )


def create_mfa_token(user_id: str) -> str:
    """Short-lived JWT proving the password half of a login succeeded.

    Carries an explicit ``mfa_pending`` claim so a regular session token can
    never be mistaken for (or replayed as) an MFA step. Lifetime is
    ``mfa_expire_minutes`` (default 5 min) — the user must present their code
    before it expires, otherwise they restart with the password.
    """
    settings = get_settings()
    now = datetime.now(UTC)
    payload = {
        "sub": user_id,
        "mfa_pending": True,
        "iat": now,
        "exp": now + timedelta(minutes=settings.mfa_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_mfa_token(token: str) -> str | None:
    """Return the user_id if `token` is a valid, unexpired MFA-pending JWT."""
    settings = get_settings()
    try:
        payload = jwt.decode(
            token, settings.jwt_secret, algorithms=[settings.jwt_algorithm]
        )
    except InvalidTokenError:
        return None
    if not payload.get("mfa_pending") or "sub" not in payload:
        return None
    return payload["sub"]
