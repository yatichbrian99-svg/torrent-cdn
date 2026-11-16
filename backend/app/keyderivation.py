"""Per-purpose key derivation.

`JWT_SECRET` is one value, but it is used for several unrelated things. Using it
directly for each (`sha256(JWT_SECRET + "__verify__")`, or as a backup-code
pepper) is cross-protocol key reuse with weak domain separation: V-11 in
`docs/security/ASSESSMENT.md` — rotating the secret silently invalidates live
reset links, and two purposes that ever collide look the same.

HKDF-SHA256 (RFC 5869) with a distinct `info` label per purpose gives each
purpose its own key material, so a key recovered from one use says nothing about
another. The AI module already derives keys this way, so this is the in-repo
pattern rather than a new one.
"""

from __future__ import annotations

import hashlib
import hmac

#: Fixed HKDF salt. Not a secret — it only has to be non-empty and stable, so
#: that the same (secret, purpose) pair always yields the same subkey.
_HKDF_SALT = b"torrentcdn-key-derivation-v1"

#: Prefix every purpose label carries, so even a label collision across modules
#: would have to be a deliberate `torrentcdn/...` collision.
_LABEL_PREFIX = b"torrentcdn/"


def derive_purpose_key(secret: str, purpose: str, *, length: int = 32) -> bytes:
    """HKDF-SHA256(secret) → `length` bytes bound to `purpose`."""
    if not secret:
        raise ValueError("derive_purpose_key needs a non-empty secret")
    if not purpose:
        raise ValueError("derive_purpose_key needs a purpose label")
    if length < 1 or length > 32 * 255:
        raise ValueError("derive_purpose_key length out of range")
    info = _LABEL_PREFIX + purpose.encode("utf-8")
    prk = hmac.new(_HKDF_SALT, secret.encode("utf-8"), hashlib.sha256).digest()
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]
