"""Private canary bank loading (C10/C-PRIV).

The repository is public, so a bank committed to it is a bank a cheater knows.
The bank -- prompts plus the output hashes two trusted engines accepted -- lives
in a JSON file *outside* the repository and is loaded into the database registry
by an admin-only operator:

* a script: ``backend/scripts/canary_register.py``,
* a route: ``POST /api/ai/v1/admin/canaries/load`` (admin JWT, no body path).

Both read the same configured path (``TCDN_AI_CANARY_BANK_FILE``, default
``<repo-parent>/.tcdn-canary/canary_bank.json``), which is gitignored and
blocked by ``backend/scripts/secret_scan.sh``. Neither ever logs, returns or
audits prompt text or accepted hashes: the loader reports counts only, and no
non-admin route exposes the registry at all.

File schema (all keys required)::

    {
      "model_id": "qwen2.5:0.5b",
      "probes": [
        {
          "probe_id": "param-reverse-001",
          "messages": [{"role": "user", "content": "..."}],
          "max_tokens": 16,
          "accepted": {
            "<64-hex sha256>": ["engine-a", "engine-b"]
          }
        }
      ]
    }

``accepted`` maps an accepted output hash to the distinct trusted engine ids
that produced it. A hash needs at least two distinct sources; a probe with no
such hash is loaded but can never penalise a node (the registry's existing
``single_source`` rule).

Rotation: probes absent from the loaded file are retired (kept in the registry
for history and for runs already in flight, never selected again); probes that
reappear are un-retired. Selection additionally enforces a per-probe cooldown
per node (see ``Coordinator._select_canary_probe``).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .canaries import generate_parametric_probes
from .errors import ValidationError

if TYPE_CHECKING:  # pragma: no cover - import cycle only for typing
    from .service import Coordinator

#: Environment variable holding the private bank path. The default is outside
#: the repository on purpose.
BANK_PATH_ENV = "TCDN_AI_CANARY_BANK_FILE"

#: Repo root, derived from this file: backend/app/ai/canary_bank.py.
REPO_ROOT = Path(__file__).resolve().parents[3]

#: Default private path: a sibling of the repository, never inside it.
DEFAULT_BANK_PATH = REPO_ROOT.parent / ".tcdn-canary" / "canary_bank.json"

_PROBE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,32}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_PROBES = 512
_MAX_MESSAGES = 8
_MAX_CONTENT = 4096


def private_bank_path() -> Path:
    """The configured private bank path (not created, not read here)."""
    configured = os.environ.get(BANK_PATH_ENV)
    return Path(configured).expanduser() if configured else DEFAULT_BANK_PATH


def ensure_outside_repository(path: Path, *, repo_root: Path = REPO_ROOT) -> Path:
    """Refuse a bank path inside the repository (it must never be committable)."""
    resolved = path.expanduser().resolve()
    root = repo_root.resolve()
    if resolved == root or root in resolved.parents:
        raise ValidationError(
            "the private canary bank must live outside the repository",
            code="canary_bank_inside_repo",
        )
    return resolved


@dataclass(frozen=True)
class PrivateProbe:
    probe_id: str
    messages: tuple[dict[str, str], ...]
    max_tokens: int
    accepted: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class PrivateBank:
    model_id: str
    probes: tuple[PrivateProbe, ...]

    @property
    def confirmed(self) -> int:
        return sum(
            1
            for probe in self.probes
            if any(len(sources) >= 2 for sources in probe.accepted.values())
        )


def _fail(message: str) -> None:
    raise ValidationError(message, code="invalid_canary_bank")


def parse_bank(document: Any) -> PrivateBank:
    """Validate a decoded bank document. Messages never echo prompt content."""
    if not isinstance(document, dict):
        _fail("the canary bank must be a JSON object")
    model_id = document.get("model_id")
    if not isinstance(model_id, str) or not model_id or len(model_id) > 128:
        _fail("the canary bank needs a model_id of at most 128 characters")
    raw_probes = document.get("probes")
    if not isinstance(raw_probes, list) or not raw_probes:
        _fail("the canary bank needs a non-empty probes list")
    if len(raw_probes) > _MAX_PROBES:
        _fail(f"the canary bank may hold at most {_MAX_PROBES} probes")

    probes: list[PrivateProbe] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_probes):
        label = f"probe #{index}"
        if not isinstance(raw, dict):
            _fail(f"{label} must be an object")
        probe_id = raw.get("probe_id")
        if not isinstance(probe_id, str) or not _PROBE_ID.match(probe_id):
            _fail(f"{label} needs a probe_id matching [A-Za-z0-9_.:-]{{1,32}}")
        if probe_id in seen:
            _fail(f"duplicate probe_id {probe_id!r}")
        seen.add(probe_id)
        messages = raw.get("messages")
        if not isinstance(messages, list) or not messages:
            _fail(f"probe {probe_id!r} needs a non-empty messages list")
        if len(messages) > _MAX_MESSAGES:
            _fail(f"probe {probe_id!r} has too many messages")
        parsed_messages: list[dict[str, str]] = []
        for message in messages:
            if not isinstance(message, dict):
                _fail(f"probe {probe_id!r} has a non-object message")
            role = message.get("role")
            content = message.get("content")
            if role not in {"system", "user", "assistant"}:
                _fail(f"probe {probe_id!r} has an invalid message role")
            if (
                not isinstance(content, str)
                or not content.strip()
                or len(content) > _MAX_CONTENT
            ):
                _fail(f"probe {probe_id!r} has an invalid message content")
            parsed_messages.append({"role": role, "content": content})
        max_tokens = raw.get("max_tokens", 16)
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool):
            _fail(f"probe {probe_id!r} needs an integer max_tokens")
        if not 1 <= max_tokens <= 256:
            _fail(f"probe {probe_id!r} max_tokens must be between 1 and 256")
        accepted_raw = raw.get("accepted")
        if not isinstance(accepted_raw, dict) or not accepted_raw:
            _fail(f"probe {probe_id!r} needs a non-empty accepted map")
        accepted: dict[str, tuple[str, ...]] = {}
        for digest, sources in accepted_raw.items():
            if not isinstance(digest, str) or not _SHA256.match(digest):
                _fail(f"probe {probe_id!r} has an accepted key that is not sha256")
            if not isinstance(sources, list) or not sources:
                _fail(f"probe {probe_id!r} needs a source list per accepted hash")
            cleaned: list[str] = []
            for source in sources:
                if (
                    not isinstance(source, str)
                    or not source.strip()
                    or len(source) > 200
                ):
                    _fail(f"probe {probe_id!r} has an invalid source id")
                if source not in cleaned:
                    cleaned.append(source)
            accepted[digest] = tuple(cleaned)
        probes.append(
            PrivateProbe(
                probe_id=probe_id,
                messages=tuple(parsed_messages),
                max_tokens=max_tokens,
                accepted=accepted,
            )
        )
    return PrivateBank(model_id=model_id, probes=tuple(probes))


def load_private_bank(path: Path | None = None) -> PrivateBank:
    """Read and validate the private bank file. Nothing is logged."""
    bank_path = ensure_outside_repository(path or private_bank_path())
    if not bank_path.is_file():
        raise ValidationError(
            f"the private canary bank file is missing ({BANK_PATH_ENV} or --bank-file)",
            code="canary_bank_missing",
        )
    try:
        document = json.loads(bank_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(
            f"the private canary bank file is unreadable ({type(exc).__name__})",
            code="canary_bank_unreadable",
        ) from None
    except json.JSONDecodeError:
        raise ValidationError(
            "the private canary bank file is not valid JSON",
            code="canary_bank_unreadable",
        ) from None
    return parse_bank(document)


async def install_bank(
    coordinator: Coordinator,
    bank: PrivateBank,
    *,
    retire_missing: bool = True,
) -> dict[str, Any]:
    """Load a validated bank into the registry and rotate out absent probes.

    Returns counts only -- never prompt text, never accepted hashes -- so it is
    safe for a route response, a log line or an audit detail.
    """
    for probe in bank.probes:
        await coordinator.register_canary_probe(
            model_id=bank.model_id,
            probe_id=probe.probe_id,
            messages=list(probe.messages),
            max_tokens=probe.max_tokens,
        )
        # A probe that reappears after a retirement is deliberately back in use.
        await coordinator.store.set_canary_probe_retired(
            bank.model_id, probe.probe_id, False
        )
        for digest, sources in probe.accepted.items():
            for source in sources:
                await coordinator.record_canary_observation(
                    model_id=bank.model_id,
                    probe_id=probe.probe_id,
                    output_sha256=digest,
                    source=source,
                )

    retired = 0
    if retire_missing:
        wanted = {probe.probe_id for probe in bank.probes}
        for record in await coordinator.list_canary_probes(bank.model_id):
            if record.probe_id not in wanted and not record.retired:
                await coordinator.store.set_canary_probe_retired(
                    bank.model_id, record.probe_id, True
                )
                retired += 1

    probes = await coordinator.list_canary_probes(bank.model_id)
    live = [probe for probe in probes if not probe.retired]
    confirmed = [probe for probe in live if probe.confirmed]
    await coordinator.store.audit(
        "canary.bank_loaded",
        subject=bank.model_id,
        detail={
            "probes": len(bank.probes),
            "confirmed": len(confirmed),
            "retired": retired,
            "source": "private_file",
        },
    )
    return {
        "model_id": bank.model_id,
        "loaded": len(bank.probes),
        "confirmed": len(confirmed),
        "retired": retired,
        "total_registered": len(live),
        "source": "private_file",
    }


#: A fixed, non-secret seed used only to measure the *shape* of the bank a
#: deployment generates. It is not a deployment seed and generates no probe any
#: deployment uses.
MEASUREMENT_SEED = "c10-c-priv-measurement-bank"


def measurement_prompts(limit: int = 40) -> list[str]:
    """Prompts to measure for indistinguishability (private bank if present).

    The measurement itself must never commit what it measures, so this returns
    prompt strings to an in-process test and nothing else.
    """
    path = private_bank_path()
    if path.is_file():
        try:
            bank = load_private_bank(path)
        except ValidationError:
            bank = None
        if bank is not None:
            return [
                message["content"]
                for probe in bank.probes
                for message in probe.messages
                if message["role"] == "user"
            ]
    return [
        probe.messages[0]["content"]
        for probe in generate_parametric_probes(MEASUREMENT_SEED, limit)
    ]


async def install_from_path(
    coordinator: Coordinator,
    path: Path | None = None,
    *,
    retire_missing: bool = True,
) -> dict[str, Any]:
    """Load, validate and install the private bank in one step."""
    bank = load_private_bank(path)
    return await install_bank(coordinator, bank, retire_missing=retire_missing)
