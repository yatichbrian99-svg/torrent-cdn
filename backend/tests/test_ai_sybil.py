"""C8/V4: a Sybil cannot own the three votes a majority needs.

The cheapest sufficient control is an operator gate: a node's owner counts as a
distinct vote only when the account has a verified email and is older than a
cooldown. These tests cover the resolver rule and the real-Postgres gate; the
residual risk is stated in ``docs/tcdn-ai/LIMITATIONS.md``.
"""

from __future__ import annotations

import os
import time
import uuid

import asyncpg
import pytest
import pytest_asyncio

from app.ai.store import AI_TABLES_DDL, NodeRecord, PostgresStore
from app.ai.verification import resolve_executions

DSN = os.environ.get("TEST_POSTGRES_URL")
FORGED = "a" * 64
HONEST = "b" * 64


class TestResolverGate:
    def test_an_ineligible_owner_cannot_supply_a_majority_vote(self):
        outputs = {"a": FORGED, "b": FORGED, "c": HONEST, "d": HONEST}
        owners = {"a": "o1", "b": "o2", "c": "o3", "d": "o4"}
        # o1 and o2 are fresh unverified accounts: their votes are ignored, so
        # the two honest owners cannot reach three and nobody is penalised.
        outcome = resolve_executions(
            job_id="job",
            outputs=outputs,
            owners=owners,
            eligible_owners={"o3", "o4"},
        )
        assert outcome.status == "inconclusive"
        assert outcome.faulty_nodes == ()

    def test_three_ineligible_owners_cannot_penalise_an_honest_node(self):
        outputs = {"a": FORGED, "b": FORGED, "c": FORGED, "d": HONEST}
        owners = {"a": "o1", "b": "o2", "c": "o3", "d": "o4"}
        outcome = resolve_executions(
            job_id="job",
            outputs=outputs,
            owners=owners,
            eligible_owners={"o4"},
        )
        assert outcome.status == "inconclusive"
        assert outcome.faulty_nodes == ()

    def test_three_eligible_owners_still_penalise_a_cheater(self):
        """One cheater + three honest owners: the cheater is the minority."""
        outputs = {"a": FORGED, "b": HONEST, "c": HONEST, "d": HONEST}
        owners = {"a": "o1", "b": "o2", "c": "o3", "d": "o4"}
        outcome = resolve_executions(
            job_id="job",
            outputs=outputs,
            owners=owners,
            eligible_owners={"o1", "o2", "o3", "o4"},
        )
        assert outcome.status == "majority"
        assert outcome.faulty_nodes == ("a",)

    def test_an_ineligible_cheater_is_not_penalised_by_a_majority(self):
        """Dropping its vote cuts both ways: it is neither a vote nor a target."""
        outputs = {"a": FORGED, "b": HONEST, "c": HONEST, "d": HONEST}
        owners = {"a": "o1", "b": "o2", "c": "o3", "d": "o4"}
        outcome = resolve_executions(
            job_id="job",
            outputs=outputs,
            owners=owners,
            eligible_owners={"o2", "o3", "o4"},
        )
        # The three eligible owners agree, so the evidence is strong -- but the
        # outvoted node belongs to an ineligible owner and takes no penalty.
        assert outcome.status == "majority"
        assert outcome.faulty_nodes == ()


class TestMemoryGate:
    @pytest.mark.asyncio
    async def test_memory_store_defaults_to_eligible_and_can_be_told_otherwise(
        self, ai_env
    ):
        await ai_env.store.register_node(
            NodeRecord(
                node_id="node-x",
                owner_id="owner-x",
                identity_public_key="p",
                identity_key_id="k",
                session_public_key="s",
            )
        )
        ok, reason = await ai_env.store.owner_verification_eligible(
            "owner-x", min_age_seconds=86_400, at=1_000_000
        )
        assert (ok, reason) == (True, "memory_store")
        ai_env.store.unverified_owners.add("owner-x")
        ok, reason = await ai_env.store.owner_verification_eligible(
            "owner-x", min_age_seconds=86_400, at=1_000_000
        )
        assert (ok, reason) == (False, "email_not_verified")

    @pytest.mark.asyncio
    async def test_an_ineligible_owner_is_dropped_from_a_verdict(self, ai_env):
        owners = {
            "node-a": "owner-a",
            "node-b": "owner-b",
            "node-c": "owner-c",
        }
        for node_id, owner_id in owners.items():
            await ai_env.store.register_node(
                NodeRecord(
                    node_id=node_id,
                    owner_id=owner_id,
                    identity_public_key="p",
                    identity_key_id="k",
                    session_public_key="s",
                )
            )
        ai_env.store.unverified_owners.update({"owner-a", "owner-b"})
        outcome = await ai_env.coordinator.record_verification(
            "job-sybil",
            {"node-a": FORGED, "node-b": FORGED, "node-c": HONEST},
        )
        assert outcome.status == "inconclusive"
        assert outcome.faulty_nodes == ()
        node = await ai_env.store.get_node("node-c")
        assert node is not None and node.reputation == 50


@pytest.mark.skipif(not DSN, reason="TEST_POSTGRES_URL not set")
class TestPostgresGate:
    @pytest_asyncio.fixture
    async def store(self):
        from app.database import USERS_TABLE_DDL

        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        async with pool.acquire() as conn:
            await conn.execute(USERS_TABLE_DDL)
            await conn.execute(AI_TABLES_DDL)
        settings = type("S", (), {"environment": "development"})()
        yield PostgresStore(pool, settings)
        await pool.close()

    @pytest.mark.asyncio
    async def test_the_gate_reads_verified_and_account_age(self, store):
        verified_old = str(uuid.uuid4())
        verified_new = str(uuid.uuid4())
        unverified = str(uuid.uuid4())
        async with store.pool.acquire() as conn:
            for account_id, verified in (
                (verified_old, True),
                (verified_new, True),
                (unverified, False),
            ):
                await conn.execute(
                    "INSERT INTO users (id, email, password_hash, verified) "
                    "VALUES ($1, $2, 'x', $3)",
                    uuid.UUID(account_id),
                    f"{account_id}@example.test",
                    verified,
                )
                await conn.execute(
                    "INSERT INTO ai_accounts (account_id) VALUES ($1)",
                    uuid.UUID(account_id),
                )
            await conn.execute(
                "UPDATE ai_accounts SET created_at = NOW() - INTERVAL '2 days' "
                "WHERE account_id = $1",
                uuid.UUID(verified_old),
            )
        try:
            at = int(time.time())
            assert await store.owner_verification_eligible(
                verified_old, min_age_seconds=86_400, at=at
            ) == (True, "verified")
            allowed, reason = await store.owner_verification_eligible(
                unverified, min_age_seconds=0, at=at
            )
            assert (allowed, reason) == (False, "email_not_verified")
            allowed, reason = await store.owner_verification_eligible(
                verified_new, min_age_seconds=86_400, at=at
            )
            assert (allowed, reason) == (False, "account_too_new")
            assert await store.owner_verification_eligible(
                "not-a-uuid", min_age_seconds=0, at=at
            ) == (False, "unknown_account")
        finally:
            async with store.pool.acquire() as conn:
                for account_id in (verified_old, verified_new, unverified):
                    await conn.execute(
                        "DELETE FROM ai_accounts WHERE account_id = $1",
                        uuid.UUID(account_id),
                    )
                    await conn.execute(
                        "DELETE FROM users WHERE id = $1", uuid.UUID(account_id)
                    )
