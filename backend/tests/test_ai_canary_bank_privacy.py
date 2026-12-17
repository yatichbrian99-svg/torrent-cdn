"""C10/C-PRIV: the canary bank is private, rotating and non-committable.

The repository is public. The old bank lived in ``app/ai/canaries.py``, so a
worker could hash a prompt against it, recognise a probe and answer it while
cheating on customer traffic. These tests pin the replacement:

* the tree ships the mechanism and synthetic fixtures only -- no production
  bank, and a test fails if a registered production prompt appears under
  ``backend/`` or ``docs/``;
* the real bank is a JSON file outside the repository, loaded by an admin-only
  route (or script) that returns counts only;
* rotation: absent probes are retired, and one node is not asked the same probe
  twice inside the cooldown window;
* parametric probes derive their expected output locally, so a leaked bank has
  a short life;
* the secret scanner refuses any commit that adds a file at the private path.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.ai.canaries import (
    PARAMETRIC_KINDS,
    SYNTHETIC_CANARY_PROBES,
    derive_expected,
    generate_parametric_probes,
)
from app.ai.canary_bank import (
    BANK_PATH_ENV,
    DEFAULT_BANK_PATH,
    REPO_ROOT,
    ensure_outside_repository,
    install_from_path,
    load_private_bank,
)
from app.ai.errors import ValidationError

MODEL = "llama-3.1-8b-instruct"


def _bank_document(model: str = MODEL, count: int = 3) -> dict:
    """A bank built from the parametric generator -- no committed prompt text."""
    probes = generate_parametric_probes("c-priv-test-seed-0001", count)
    return {
        "model_id": model,
        "probes": [
            {
                "probe_id": probe.probe_id,
                "messages": [dict(message) for message in probe.messages],
                "max_tokens": probe.max_tokens,
                "accepted": {
                    hashlib.sha256(probe.expected_output.encode()).hexdigest(): [
                        "engine-a",
                        "engine-b",
                    ]
                },
            }
            for probe in probes
        ],
    }


def _write_bank(path: Path, document: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


# ── the tree holds the mechanism, not the bank ─────────────────────────────


def test_the_repository_ships_only_the_mechanism_and_synthetic_fixtures():
    from app.ai import canaries

    assert not hasattr(canaries, "CANARY_PROBES"), (
        "a committed canary bank is visible to every cheater; the bank belongs "
        "in the private file loaded into the registry"
    )
    assert 1 <= len(SYNTHETIC_CANARY_PROBES) <= 4
    assert all(
        probe.probe_id.startswith("synthetic-") for probe in SYNTHETIC_CANARY_PROBES
    ), "only clearly synthetic fixtures may ship"


def test_no_registered_production_canary_prompt_appears_under_backend_or_docs():
    """Fails if the private bank's prompts are committed anywhere in the tree."""
    import os

    configured = os.environ.get(BANK_PATH_ENV)
    if not configured:
        pytest.skip(f"no private bank configured ({BANK_PATH_ENV}); nothing to scan")
    bank = load_private_bank(Path(configured))
    prompts = [
        message["content"]
        for probe in bank.probes
        for message in probe.messages
        if message["role"] == "user"
    ]
    roots = [REPO_ROOT / "backend", REPO_ROOT / "docs"]
    offenders: list[str] = []
    for root in roots:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix in {".pyc", ".png", ".mp4", ".gif"}:
                continue
            if any(
                part in {".venv", "__pycache__", "node_modules"} for part in path.parts
            ):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if any(prompt in text for prompt in prompts):
                offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, (
        "a registered production canary prompt is committed under "
        f"backend/ or docs/: {offenders}"
    )


# ── private file loading ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_private_bank_file_registers_confirms_and_returns_counts_only(
    ai_env, tmp_path
):
    document = _bank_document()
    path = _write_bank(tmp_path / "canary_bank.json", document)

    loaded = await install_from_path(ai_env.coordinator, path)

    assert loaded["loaded"] == 3
    assert loaded["confirmed"] == 3
    assert loaded["source"] == "private_file"
    assert loaded["retired"] == 0
    # Nothing that could let a caller read the bank back out.
    rendered = json.dumps(loaded)
    assert "messages" not in rendered
    assert "accepted" not in rendered
    for probe in document["probes"]:
        assert probe["messages"][0]["content"] not in rendered
        assert next(iter(probe["accepted"])) not in rendered

    registry = await ai_env.coordinator.list_canary_probes(MODEL)
    assert len(registry) == 3
    assert all(probe.confirmed for probe in registry)


def test_the_loader_refuses_a_bank_file_inside_the_repository(tmp_path):
    inside = REPO_ROOT / "backend" / "canary_bank.json"
    with pytest.raises(ValidationError) as caught:
        ensure_outside_repository(inside)
    assert caught.value.code == "canary_bank_inside_repo"

    # The same refusal happens before the file is read.
    written = _write_bank(tmp_path / "canary_bank.json", _bank_document())
    with pytest.raises(ValidationError):
        ensure_outside_repository(inside)
    assert written.is_file()


def test_the_default_private_path_is_outside_the_repository():
    assert DEFAULT_BANK_PATH.resolve() not in REPO_ROOT.resolve().parents
    assert REPO_ROOT.resolve() not in DEFAULT_BANK_PATH.resolve().parents


def test_a_bank_hash_needs_two_distinct_engine_sources(tmp_path):
    document = _bank_document()
    digest = next(iter(document["probes"][0]["accepted"]))
    document["probes"][0]["accepted"][digest] = ["engine-a", "engine-a"]
    path = _write_bank(tmp_path / "canary_bank.json", document)
    bank = load_private_bank(path)
    assert bank.probes[0].accepted[digest] == ("engine-a",)
    assert bank.confirmed == 2


def test_a_malformed_bank_is_refused_without_echoing_prompts(tmp_path):
    document = _bank_document()
    document["probes"][0]["accepted"] = {"not-a-hash": ["engine-a"]}
    path = _write_bank(tmp_path / "canary_bank.json", document)
    with pytest.raises(ValidationError) as caught:
        load_private_bank(path)
    assert caught.value.code == "invalid_canary_bank"
    assert "messages" not in str(caught.value)


# ── admin-only route ───────────────────────────────────────────────────────


def _ai_surface_enabled() -> bool:
    from app.ai.config import get_ai_settings
    from app.config import get_settings

    try:
        return get_ai_settings().is_ai_enabled_for_host(get_settings().app_env)
    except Exception:
        return False


AI_OFF = pytest.mark.skipif(
    not _ai_surface_enabled(),
    reason="ENABLE_TCDN_AI is off: /api/ai/v1 is not mounted",
)


@pytest.fixture()
def ai_admin(client, ai_env):
    """Point the AI admin surface at the in-memory coordinator, then clean up."""
    from app.ai import routes as ai_routes

    if not _ai_surface_enabled():
        yield None
        return
    ai_routes.reset_for_tests()
    ai_routes.set_coordinator_for_tests(ai_env.coordinator)
    try:
        yield ai_env
    finally:
        ai_routes.set_coordinator_for_tests(None)
        ai_routes.reset_for_tests()


@AI_OFF
def test_the_admin_route_loads_the_configured_file_and_returns_counts_only(
    client, ai_admin, mock_conn, admin_headers, tmp_path, monkeypatch
):
    document = _bank_document()
    path = _write_bank(tmp_path / "canary_bank.json", document)
    monkeypatch.setenv(BANK_PATH_ENV, str(path))

    mock_conn.fetchrow.return_value = {"is_admin": True}
    response = client.post("/api/ai/v1/admin/canaries/load", headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["loaded"] == 3
    assert body["confirmed"] == 3
    rendered = response.text
    assert "messages" not in rendered
    for probe in document["probes"]:
        assert probe["messages"][0]["content"] not in rendered
        assert next(iter(probe["accepted"])) not in rendered

    status = client.get(
        "/api/ai/v1/admin/canaries",
        params={"model_id": MODEL},
        headers=admin_headers,
    )
    assert status.status_code == 200, status.text
    counts = status.json()
    assert counts["probes"] == 3
    assert counts["confirmed"] == 3
    assert counts["uses"] == 0
    assert "content" not in status.text
    assert "accepted" not in status.text


@AI_OFF
def test_the_route_never_accepts_a_path_from_the_request(
    client, ai_admin, mock_conn, admin_headers, tmp_path, monkeypatch
):
    configured = _write_bank(tmp_path / "configured.json", _bank_document())
    monkeypatch.setenv(BANK_PATH_ENV, str(configured))
    mock_conn.fetchrow.return_value = {"is_admin": True}
    response = client.post(
        "/api/ai/v1/admin/canaries/load",
        json={"path": str(tmp_path / "does-not-exist.json")},
        headers=admin_headers,
    )
    # A body-supplied path is ignored: only the configured file is loaded.
    assert response.status_code == 200, response.text
    assert response.json()["loaded"] == 3


@AI_OFF
def test_an_unauthenticated_caller_cannot_load_or_read_the_bank(client, ai_admin):
    load = client.post("/api/ai/v1/admin/canaries/load")
    assert load.status_code in {401, 403}
    read = client.get("/api/ai/v1/admin/canaries", params={"model_id": MODEL})
    assert read.status_code in {401, 403}


# ── rotation and cooldown ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rotation_retires_absent_probes_and_keeps_them_out_of_selection(
    ai_env, ai_worker_factory, tmp_path
):
    agent = await ai_worker_factory()
    node = ai_env.store.nodes[agent.identity.node_id]
    node.models = [MODEL]
    node.transport = "push"

    document = _bank_document(count=4)
    path = _write_bank(tmp_path / "canary_bank.json", document)
    await install_from_path(ai_env.coordinator, path)

    removed = document["probes"][0]["probe_id"]
    document["probes"] = document["probes"][1:]
    _write_bank(path, document)
    rotated = await install_from_path(ai_env.coordinator, path)
    assert rotated["retired"] == 1

    retired = await ai_env.store.get_canary_probe(MODEL, removed)
    assert retired is not None and retired.retired

    seen: set[str] = set()
    for _ in range(12):
        assignment = await ai_env.coordinator.schedule_canary(
            node.node_id, model_id=MODEL
        )
        assert assignment is not None
        seen.add(assignment["probe_id"])
    assert removed not in seen, "a retired probe was selected again"


@pytest.mark.asyncio
async def test_one_node_is_not_asked_the_same_probe_twice_inside_the_window(
    ai_env, ai_worker_factory, tmp_path
):
    agent = await ai_worker_factory()
    node = ai_env.store.nodes[agent.identity.node_id]
    node.models = [MODEL]
    node.transport = "push"

    document = _bank_document(count=6)
    path = _write_bank(tmp_path / "canary_bank.json", document)
    await install_from_path(ai_env.coordinator, path)

    used: list[str] = []
    for _ in range(3):
        assignment = await ai_env.coordinator.schedule_canary(
            node.node_id, model_id=MODEL
        )
        assert assignment is not None
        used.append(assignment["probe_id"])
    assert len(set(used)) == len(used), f"a probe was reused inside the window: {used}"

    probes = {
        probe.probe_id: probe
        for probe in await ai_env.coordinator.list_canary_probes(MODEL)
    }
    assert sum(probes[probe_id].use_count for probe_id in used) == len(used)


@pytest.mark.asyncio
async def test_a_smaller_bank_relaxes_the_cooldown_rather_than_skipping_the_probe(
    ai_env, ai_worker_factory, tmp_path
):
    """D1's detection bound outranks cooldown: reusing is audited, not fatal."""
    agent = await ai_worker_factory()
    node = ai_env.store.nodes[agent.identity.node_id]
    node.models = [MODEL]
    node.transport = "push"

    document = _bank_document(count=2)
    path = _write_bank(tmp_path / "canary_bank.json", document)
    await install_from_path(ai_env.coordinator, path)

    for _ in range(4):
        assignment = await ai_env.coordinator.schedule_canary(
            node.node_id, model_id=MODEL
        )
        assert assignment is not None, "a node must still be probed"
    relaxed = [
        row
        for row in ai_env.store.audit_log
        if row.get("event") == "canary.cooldown_relaxed"
    ]
    assert relaxed, "reusing a probe inside the window must be audited"


# ── parametric generator ───────────────────────────────────────────────────


def test_parametric_expected_outputs_are_derivable_and_stable():
    first = generate_parametric_probes(
        "seed-alpha-0123456789", len(PARAMETRIC_KINDS) * 3
    )
    second = generate_parametric_probes(
        "seed-alpha-0123456789", len(PARAMETRIC_KINDS) * 3
    )
    other = generate_parametric_probes(
        "seed-beta-0123456789", len(PARAMETRIC_KINDS) * 3
    )

    assert [probe.messages for probe in first] == [probe.messages for probe in second]
    assert {probe.kind for probe in first} == set(PARAMETRIC_KINDS)
    assert [probe.messages for probe in first] != [probe.messages for probe in other]
    assert len({probe.probe_id for probe in first}) == len(first)
    assert len({probe.token for probe in first}) == len(first)

    for index, probe in enumerate(first):
        position = int(probe.probe_id.rsplit("-", 1)[1])
        assert position == index
        assert derive_expected(probe.kind, probe.token, index) == probe.expected_output


def test_the_generator_refuses_an_empty_seed_or_count():
    with pytest.raises(ValueError):
        generate_parametric_probes("", 4)
    with pytest.raises(ValueError):
        generate_parametric_probes("seed", 0)


# ── the scanner blocks the private path ────────────────────────────────────


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.test"], cwd=path, check=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=path, check=True)


def test_the_secret_scanner_blocks_a_file_at_the_private_canary_path(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    scanner = repo / "backend" / "scripts" / "secret_scan.sh"
    scanner.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "backend" / "scripts" / "secret_scan.sh", scanner)

    # Control: an ordinary file is clean.
    (repo / "backend" / "notes.txt").write_text("nothing secret here\n")
    (repo / "backend" / ".tcdn-canary").mkdir(parents=True)
    (repo / "backend" / ".tcdn-canary" / "canary_bank.json").write_text(
        '{"model_id": "m", "probes": []}\n'
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)

    result = subprocess.run(
        ["bash", str(scanner), "--full"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "private canary bank" in combined.lower()
    assert ".tcdn-canary/canary_bank.json" in combined
