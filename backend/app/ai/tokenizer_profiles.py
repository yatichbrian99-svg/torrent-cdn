"""Verified tokenizer profiles: the model's tokenizer as a manifest artifact.

Phase B2 replaces an *estimate* with a *measurement*: the canonical token count
is one pinned reference tokenizer's count of the profile-normalized text. That
only means something if the tokenizer used for a count is provably the one the
model was registered with, so a profile is not configuration — it is an
**artifact of the signed manifest**, exactly like a weight shard:

* it is fetched at model registration through the coordinator's one SSRF-safe
  path (``validate_url`` + ``PinnedHTTPTransport``: https only, host allowlist,
  one DNS resolution, no redirects, response size cap);
* it names the tokenizer file by SHA-256 and the manifest it belongs to, and
  every field is checked before a single prompt is counted;
* a mismatch is ``tokenizer_profile_mismatch`` — a refusal, never a warning.

A model with no verified profile is handled by one explicit policy
(``TCDN_AI_GATEWAY_UNKNOWN_TOKENIZER``): ``refuse`` by default, or
``experimental`` to keep billing from the worker receipt while the profile is
missing. Nothing here ever writes a prompt, a completion, or a vocabulary to a
log.

The real Qwen ``tokenizer.json`` is ~7 MB and is **never** committed; in-repo
tests use tiny synthetic vocabularies and the profile document only carries
hashes and ids.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import httpx

from ..pinned_http import PinnedHTTPTransport
from . import crypto
from .errors import ValidationError
from .ssrf import validate_url

logger = logging.getLogger(__name__)

#: Bumped only when the document shape changes in a way older readers must not
#: silently accept.
PROFILE_DOCUMENT_VERSION = 1

#: Domain separation for the profile hash, so this digest can never be confused
#: with a manifest hash or a ticket hash.
PROFILE_HASH_DOMAIN = b"tcdn-ai/tokenizer-profile/v1\n"

#: A profile document larger than this is refused before it is parsed: the
#: document is a handful of ids and hashes, and the tokenizer file itself is a
#: separate artifact.
MAX_PROFILE_BYTES = 64 * 1024

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

_PROFILE_FIELDS = (
    "model_id",
    "manifest_hash",
    "tokenizer_id",
    "tokenizer_sha256",
    "chat_template_id",
    "chat_template_sha256",
    "max_context",
)

#: Unknown-profile policy. ``refuse`` rejects a request that needs a canonical
#: count; ``experimental`` lets it through on the worker's receipt alone. The
#: second half of the name is what it is: an experiment, not a guarantee.
UnknownProfilePolicy = Literal["refuse", "experimental"]


@dataclass(frozen=True)
class TokenProfile:
    """Everything needed to reproduce one model's canonical count.

    ``tokenizer_sha256`` identifies the tokenizer *file*; ``chat_template_sha256``
    identifies the rendered-template contract (``chat_templates``), so a change
    to either side is visible as a different profile hash on every shadow row.
    """

    model_id: str
    manifest_hash: str
    tokenizer_id: str
    tokenizer_sha256: str
    chat_template_id: str
    chat_template_sha256: str
    max_context: int

    def as_document(self) -> dict[str, Any]:
        body = {name: getattr(self, name) for name in _PROFILE_FIELDS}
        body["version"] = PROFILE_DOCUMENT_VERSION
        return body

    @property
    def profile_hash(self) -> str:
        """Stable digest of the identity fields, stored on every shadow row."""
        return profile_hash(self)


def profile_hash(profile: TokenProfile) -> str:
    body = {name: getattr(profile, name) for name in _PROFILE_FIELDS}
    return crypto.sha256_hex(PROFILE_HASH_DOMAIN + crypto.canonical_json(body))


def _mismatch(reason: str) -> ValidationError:
    # Deliberately no values: a profile document can name an internal origin,
    # and the message is client-visible.
    return ValidationError(
        f"tokenizer profile does not match the model manifest: {reason}",
        code="tokenizer_profile_mismatch",
    )


def verify_profile_document(
    document: Mapping[str, Any],
    *,
    model_id: str,
    manifest_hash: str,
    tokenizer_sha256: str | None = None,
) -> TokenProfile:
    """Turn a fetched document into a profile, or refuse it.

    ``tokenizer_sha256`` is the digest of the tokenizer bytes actually present
    for this deployment. When supplied it must equal the document's claim:
    otherwise the deployment would count with one vocabulary while the manifest
    pins another, which is precisely the drift this registry exists to stop.
    """
    if not isinstance(document, Mapping):
        raise _mismatch("the profile document is not an object")

    version = document.get("version", PROFILE_DOCUMENT_VERSION)
    if version != PROFILE_DOCUMENT_VERSION:
        raise _mismatch("unsupported profile document version")

    unknown = sorted(set(document) - set(_PROFILE_FIELDS) - {"version"})
    if unknown:
        # A field we ignore is a field an attacker can rely on being ignored.
        raise _mismatch("unknown profile field(s)")

    missing = [name for name in _PROFILE_FIELDS if name not in document]
    if missing:
        raise _mismatch("required profile field(s) missing")

    if document["model_id"] != model_id:
        raise _mismatch("profile names a different model")
    if str(document["manifest_hash"]).lower() != manifest_hash.lower():
        raise _mismatch("profile is pinned to a different manifest")

    for name in ("manifest_hash", "tokenizer_sha256", "chat_template_sha256"):
        if not _HASH_RE.match(str(document[name])):
            raise _mismatch(f"{name} is not a lowercase SHA-256 digest")

    for name in ("tokenizer_id", "chat_template_id"):
        if not _ID_RE.match(str(document[name])):
            raise _mismatch(f"{name} is not a valid identifier")

    max_context = document["max_context"]
    if isinstance(max_context, bool) or not isinstance(max_context, int):
        raise _mismatch("max_context is not an integer")
    if not 1 <= max_context <= 10**7:
        raise _mismatch("max_context is out of range")

    if tokenizer_sha256 is not None and tokenizer_sha256 != document["tokenizer_sha256"]:
        raise _mismatch("the tokenizer artifact does not match the profile hash")

    return TokenProfile(
        model_id=str(document["model_id"]),
        manifest_hash=str(document["manifest_hash"]).lower(),
        tokenizer_id=str(document["tokenizer_id"]),
        tokenizer_sha256=str(document["tokenizer_sha256"]),
        chat_template_id=str(document["chat_template_id"]),
        chat_template_sha256=str(document["chat_template_sha256"]),
        max_context=int(max_context),
    )


async def fetch_profile_document(
    origin_url: str,
    *,
    model_id: str,
    allowed_hosts: Iterable[str],
    client: httpx.AsyncClient | None = None,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Fetch ``<origin>/<model_id>/tokenizer_profile.json`` through the SSRF path.

    Same rules as shard fetching, because the input is the same shape of input:
    a URL derived from a model id at registration time. The validated address is
    the address dialed, and redirects are not followed.
    """
    if not _ID_RE.match(model_id):
        raise _mismatch("model id is not a valid identifier")
    target = validate_url(
        origin_url.rstrip("/") + "/", allowed_hosts=tuple(allowed_hosts)
    )
    url = (
        f"{origin_url.rstrip('/')}/{quote(model_id, safe='')}/tokenizer_profile.json"
    )
    owned = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            transport=PinnedHTTPTransport(target.ip),
        )
    try:
        response = await client.get(url)
        if response.url.host and response.url.host.lower() != target.host:
            raise _mismatch("profile origin redirected to a different host")
        if response.status_code != 200:
            raise _mismatch(f"profile fetch failed with HTTP {response.status_code}")
        body = response.content
        if len(body) > MAX_PROFILE_BYTES:
            raise _mismatch("profile document exceeds the size cap")
    except httpx.HTTPError as exc:
        raise _mismatch(f"profile fetch failed ({type(exc).__name__})") from exc
    finally:
        if owned:
            await client.aclose()
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _mismatch("profile document is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise _mismatch("profile document is not an object")
    return parsed


class ProfileRegistry:
    """Verified profiles, keyed by (model_id, manifest_hash).

    Keyed by both on purpose: re-registering a model under a new manifest must
    not keep counting with the old vocabulary, so a stale profile simply stops
    resolving.
    """

    def __init__(self) -> None:
        self._profiles: dict[tuple[str, str], TokenProfile] = {}

    def register(self, profile: TokenProfile) -> None:
        self._profiles[(profile.model_id, profile.manifest_hash.lower())] = profile

    def resolve(self, model_id: str, manifest_hash: str) -> TokenProfile | None:
        return self._profiles.get((model_id, manifest_hash.lower()))

    def profiles(self) -> list[TokenProfile]:
        return sorted(
            self._profiles.values(), key=lambda p: (p.model_id, p.manifest_hash)
        )

    def register_document(
        self,
        document: Mapping[str, Any],
        *,
        manifest_hash: str,
        tokenizer_sha256: str | None = None,
    ) -> TokenProfile:
        model_id = str(document.get("model_id", ""))
        profile = verify_profile_document(
            document,
            model_id=model_id,
            manifest_hash=manifest_hash,
            tokenizer_sha256=tokenizer_sha256,
        )
        self.register(profile)
        logger.info(
            "registered tokenizer profile %s model=%s manifest=%s",
            profile.tokenizer_id,
            profile.model_id,
            profile.manifest_hash[:12],
        )
        return profile


def select_profile(
    registry: ProfileRegistry,
    *,
    model_id: str,
    manifest_hash: str,
    policy: UnknownProfilePolicy,
) -> TokenProfile | None:
    """Resolve a model's profile under the configured unknown-profile policy.

    ``refuse`` (the default) is a 400 with a stable code: a request that cannot
    be measured canonically is rejected rather than billed on an estimate.
    ``experimental`` returns ``None``, which means "keep using the worker
    receipt" — the pre-B2 behaviour, explicitly opted into.
    """
    profile = registry.resolve(model_id, manifest_hash)
    if profile is not None:
        return profile
    if policy == "experimental":
        return None
    raise ValidationError(
        "this model has no verified tokenizer profile, so it cannot be counted "
        "canonically (TCDN_AI_GATEWAY_UNKNOWN_TOKENIZER=refuse)",
        code="unknown_tokenizer_profile",
        details={"model": model_id},
    )


__all__ = [
    "MAX_PROFILE_BYTES",
    "PROFILE_DOCUMENT_VERSION",
    "ProfileRegistry",
    "TokenProfile",
    "UnknownProfilePolicy",
    "fetch_profile_document",
    "profile_hash",
    "select_profile",
    "verify_profile_document",
]
