"""C2/P1: transport is a signed registration fact, defaulting to push.

The column is deliberately not a placement decision yet — C2 only records how a
node expects to be reached. These tests pin the three properties that make the
later scheduler change safe:

* an existing registration (no field) is `push`, so no deployed worker changes
  behaviour when this ships;
* `pull` is stored, and a change from `push` is audited with both values;
* the field is inside the signed payload, so flipping it without the identity
  key is a rejected request, not a silent switch.
"""

from __future__ import annotations

import hashlib

import pytest

from app.ai import crypto
from app.ai.errors import AuthorizationError
from app.ai.models import NodeType, SignedEnvelope, WorkerRegistrationPayload
from app.ai.service import NODE_REGISTER_DOMAIN
from app.ai.worker import WorkerIdentity


def _registration(identity: WorkerIdentity, **overrides) -> SignedEnvelope:
    fields = {
        "identity_public_key": identity.identity_public_key,
        "session_public_key": identity.session_public_key,
        "node_type": NodeType.COMPUTE,
        "models": ["llama-3.1-8b-instruct"],
        "gpu_model": "test-gpu",
        "vram_gb": 24,
        "region": "eu-west",
        "price_micro_per_mtok": 1_000_000,
        "endpoint": "http://127.0.0.1:9",
    }
    fields.update(overrides)
    payload = WorkerRegistrationPayload(**fields).model_dump(mode="json")
    return SignedEnvelope(
        payload=payload,
        key_id=identity.identity_key_id,
        sig=crypto.sign(NODE_REGISTER_DOMAIN, payload, identity.identity_private_key),
    )


def _node_id(identity: WorkerIdentity) -> str:
    return (
        "node_"
        + hashlib.sha256(identity.identity_public_key.encode("utf-8")).hexdigest()[:24]
    )


def _transport_changes(store) -> list[dict]:
    return [
        entry["detail"]
        for entry in store.audit_log
        if entry["event"] == "node.transport_changed"
    ]


@pytest.mark.asyncio
async def test_registration_without_the_field_is_a_push_node(ai_env):
    identity = WorkerIdentity.generate("pending")
    await ai_env.coordinator.register_node(ai_env.auth, _registration(identity))

    node = await ai_env.store.get_node(_node_id(identity))
    assert node is not None
    assert node.transport == "push"
    assert _transport_changes(ai_env.store) == []


@pytest.mark.asyncio
async def test_pull_is_stored_and_a_change_is_audited(ai_env):
    identity = WorkerIdentity.generate("pending")
    await ai_env.coordinator.register_node(ai_env.auth, _registration(identity))

    await ai_env.coordinator.register_node(
        ai_env.auth, _registration(identity, transport="pull")
    )
    node = await ai_env.store.get_node(_node_id(identity))
    assert node is not None and node.transport == "pull"
    assert _transport_changes(ai_env.store) == [{"from": "push", "to": "pull"}]

    # Re-registering as pull is not a change: the audit stays one entry.
    await ai_env.coordinator.register_node(
        ai_env.auth, _registration(identity, transport="pull")
    )
    assert _transport_changes(ai_env.store) == [{"from": "push", "to": "pull"}]


@pytest.mark.asyncio
async def test_transport_cannot_be_flipped_without_the_identity_key(ai_env):
    identity = WorkerIdentity.generate("pending")
    envelope = _registration(identity)
    tampered = dict(envelope.payload)
    tampered["transport"] = "pull"
    forged = SignedEnvelope(
        payload=tampered, key_id=envelope.key_id, sig=envelope.sig
    )

    with pytest.raises(AuthorizationError) as caught:
        await ai_env.coordinator.register_node(ai_env.auth, forged)
    assert caught.value.code == "bad_signature"
    assert await ai_env.store.get_node(_node_id(identity)) is None
