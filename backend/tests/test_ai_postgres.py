"""Real-Postgres tests for the AI money paths (skipped without a test database).

The in-memory store cannot prove anything about concurrent writes; these tests
exist because ``PostgresStore.place_hold`` and ``PostgresStore.credit`` are the
only place where two requests can race. Set ``TEST_POSTGRES_URL`` to run them:

    TEST_POSTGRES_URL=postgresql://tcdn:tcdn@127.0.0.1:5432/tcdn \\
      .venv/bin/python -m pytest tests/test_ai_postgres.py -q

Each test uses fresh UUID accounts and removes its rows afterwards, so the suite
is safe to re-run against the same development database.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import asyncpg
import pytest
import pytest_asyncio

from app.ai.errors import InsufficientCredits
from app.ai.ledger import account_credits
from app.ai.store import AI_TABLES_DDL, NodeRecord, PostgresStore

DSN = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not DSN, reason="TEST_POSTGRES_URL not set (real Postgres integration lane)"
)


def _ai_schema_enabled() -> bool:
    """startup creates the ai_* schema only when ENABLE_TCDN_AI is on."""
    from app import main as app_main

    return bool(getattr(app_main, "_ai_enabled", False))


@pytest_asyncio.fixture
async def store():
    from app.database import USERS_TABLE_DDL

    pool = await asyncpg.create_pool(DSN, min_size=2, max_size=24)
    async with pool.acquire() as conn:
        # ``ai_accounts`` references ``users``; the real app creates users first.
        await conn.execute(USERS_TABLE_DDL)
        await conn.execute(AI_TABLES_DDL)
    settings = type("S", (), {"environment": "development"})()
    yield PostgresStore(pool, settings)
    await pool.close()


@pytest.mark.asyncio
async def test_node_transport_round_trips_and_defaults_to_push(store):
    """C2/P1: the column survives a real write/read and a re-registration."""
    node_id = "node_transport_" + uuid.uuid4().hex[:12]
    await store.register_node(
        NodeRecord(
            node_id=node_id,
            owner_id=None,
            identity_public_key="pub",
            identity_key_id="key",
            session_public_key="session",
            transport="pull",
        )
    )
    try:
        node = await store.get_node(node_id)
        assert node is not None and node.transport == "pull"

        # A re-registration updates the same row, including transport.
        await store.register_node(
            NodeRecord(
                node_id=node_id,
                owner_id=None,
                identity_public_key="pub",
                identity_key_id="key",
                session_public_key="session",
            )
        )
        node = await store.get_node(node_id)
        assert node is not None and node.transport == "push"
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute("DELETE FROM ai_nodes WHERE node_id = $1", node_id)


async def _cleanup(store: PostgresStore, account_id: str, source: str) -> None:
    async with store.pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM ai_ledger_entries WHERE credit_account = $1 OR debit_account = $2",
            account_credits(account_id),
            source,
        )
        await conn.execute(
            "DELETE FROM ai_holds WHERE account_id = $1", uuid.UUID(account_id)
        )


@pytest.mark.asyncio
async def test_concurrent_credits_with_the_same_key_post_once(store):
    account = str(uuid.uuid4())
    source = "gateway:test"
    try:
        await asyncio.gather(
            *(
                store.credit(
                    account,
                    1_000,
                    source=source,
                    idempotency_key="same-webhook-event",
                    kind="credit_purchase",
                )
                for _ in range(40)
            )
        )
        assert await store.balance_micro(account) == 1_000

        await asyncio.gather(
            *(
                store.credit(
                    account,
                    1_000,
                    source=source,
                    idempotency_key=f"event-{i}",
                    kind="credit_purchase",
                )
                for i in range(20)
            )
        )
        assert await store.balance_micro(account) == 21_000
    finally:
        await _cleanup(store, account, source)


@pytest.mark.asyncio
async def test_concurrent_holds_cannot_overspend(store):
    account = str(uuid.uuid4())
    source = "gateway:test"
    jobs = [f"job-{account[:8]}-{i}" for i in range(50)]
    try:
        await store.credit(
            account,
            1_000,
            source=source,
            idempotency_key="hold-funding",
            kind="credit_purchase",
        )
        results = await asyncio.gather(
            *(store.place_hold(job, account, 100) for job in jobs),
            return_exceptions=True,
        )
        ok = [r for r in results if r is None]
        failures = [r for r in results if isinstance(r, Exception)]
        assert len(ok) == 10, f"{len(ok)} holds succeeded for a 10-hold balance"
        assert len(failures) == 40
        assert all(isinstance(f, InsufficientCredits) for f in failures)

        assert await store.held_micro(account) == 1_000
        assert await store.balance_micro(account) == 1_000
        # Available credit is exactly zero, never negative.
        assert await store.balance_micro(account) - await store.held_micro(account) == 0
    finally:
        await _cleanup(store, account, source)


@pytest.mark.asyncio
async def test_release_is_idempotent_and_restores_capacity(store):
    account = str(uuid.uuid4())
    source = "gateway:test"
    job = f"job-{account[:8]}-release"
    try:
        await store.credit(
            account,
            500,
            source=source,
            idempotency_key="release-funding",
            kind="credit_purchase",
        )
        await store.place_hold(job, account, 500)
        with pytest.raises(InsufficientCredits):
            await store.place_hold(f"{job}-2", account, 1)

        await store.release_hold(job)
        await store.release_hold(job)  # replay: no double release, no error
        assert await store.held_micro(account) == 0
        await store.place_hold(f"{job}-3", account, 500)
        assert await store.held_micro(account) == 500
    finally:
        await _cleanup(store, account, source)


@pytest.mark.asyncio
async def test_every_ledger_entry_has_equal_debits_and_credits(store):
    """Global invariant: the ledger is double-entry, so it sums to zero."""
    account = str(uuid.uuid4())
    source = "gateway:test"
    try:
        await store.credit(
            account,
            3_000,
            source=source,
            idempotency_key="inv-1",
            kind="credit_purchase",
        )
        await store.credit(
            account,
            2_000,
            source=source,
            idempotency_key="inv-2",
            kind="credit_purchase",
        )
        label = account_credits(account)
        async with store.pool.acquire() as conn:
            credited, debited, self_dealing = await conn.fetchrow(
                """
                SELECT COALESCE(SUM(CASE WHEN credit_account = $1 THEN amount_micro END), 0)
                           AS credited,
                       COALESCE(SUM(CASE WHEN debit_account = $1 THEN amount_micro END), 0)
                           AS debited,
                       COUNT(*) FILTER (WHERE debit_account = credit_account) AS self_dealing
                FROM ai_ledger_entries
                WHERE $1 IN (debit_account, credit_account)
                """,
                label,
            )
        # Every posting against the account must have a real counterparty and a
        # positive amount, and the balance must equal credits minus debits.
        assert int(credited) == 5_000
        assert int(debited) == 0
        assert int(self_dealing) == 0
        assert await store.balance_micro(account) == int(credited) - int(debited)
    finally:
        await _cleanup(store, account, source)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _ai_schema_enabled(),
    reason="ENABLE_TCDN_AI is off: startup creates no ai_* schema to bootstrap",
)
async def test_startup_migrations_bootstrap_a_fresh_database():
    """A brand-new database must get the AI schema on first boot.

    Regression: the startup batch used to run ``ALTER TABLE uploads`` before
    ``uploads`` existed (it was created lazily by the first signup), so the whole
    batch aborted and every AI table was missing on a fresh checkout.
    """
    import uuid as _uuid

    import asyncpg as _asyncpg

    from app import main as app_main

    admin = await _asyncpg.connect(DSN)
    name = f"mig_check_{_uuid.uuid4().hex[:12]}"
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()

    fresh_dsn = DSN.rsplit("/", 1)[0] + "/" + name
    pool = await _asyncpg.create_pool(fresh_dsn, min_size=1, max_size=2)
    try:

        async def fake_get_db_pool(*, settings=None):
            return pool

        original = app_main.get_db_pool
        app_main.get_db_pool = fake_get_db_pool
        try:
            await app_main.run_startup_migrations()
        finally:
            app_main.get_db_pool = original

        async with pool.acquire() as conn:
            tables = {
                row["tablename"]
                for row in await conn.fetch(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                )
            }
        for required in (
            "users",
            "uploads",
            "analytics",
            "ai_accounts",
            "ai_jobs",
            "ai_ledger_entries",
        ):
            assert required in tables, f"{required} missing after startup migrations"
    finally:
        await pool.close()
        admin = await _asyncpg.connect(DSN)
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            await admin.close()


@pytest.mark.asyncio
async def test_job_created_at_survives_the_postgres_round_trip(store):
    """Regression: a job read back from Postgres had created_at=0.

    That made every job look older than the TTL, so submit_receipt rejected
    every worker receipt as "job has expired" and nothing could ever settle.
    """
    import time as _time
    import uuid as _uuid

    from app.ai.store import JobRecord, Split

    account = str(_uuid.uuid4())
    job = JobRecord(
        job_id=_uuid.uuid4().hex,
        account_id=account,
        node_id="node_created_at_test",
        model="m",
        manifest_hash="a" * 64,
        status="placed",
        tier="standard",
        confidentiality="none",
        max_tokens=8,
        max_price_micro=100,
        prompt_tokens_estimate=4,
        hold_micro=100,
        ticket_hash="b" * 64,
        price_effective_from=0,
        split=Split(compute_pct=70, seeder_pct=20, platform_pct=10),
        created_at=int(_time.time()),
    )
    try:
        await store.create_job(job)
        loaded = await store.get_job(job.job_id)
        assert loaded is not None
        assert abs(int(loaded.created_at) - int(_time.time())) < 120
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute("DELETE FROM ai_jobs WHERE job_id = $1", job.job_id)


@pytest.mark.asyncio
async def test_idempotency_reservation_is_atomic_across_connections(store):
    """Row 2.5 on the real store: one claim, one replay, one refusal.

    The in-memory test proves the service logic; this proves the SQL the
    production store actually issues — ``INSERT ... ON CONFLICT DO NOTHING``
    is what makes a retry safe across coordinator processes.
    """
    account = str(uuid.uuid4())
    key = "postgres-idempotency"
    scope = "placement"
    body_hash = "c" * 64
    try:
        # Concurrent claims: exactly one wins, and it is the only one that gets
        # a None back ("you may proceed").
        claims = await asyncio.gather(
            *(
                store.reserve_idempotency(account, scope, key, body_hash)
                for _ in range(8)
            )
        )
        assert sum(claim is None for claim in claims) == 1, claims

        await store.complete_idempotency(
            account, scope, key, {"job_id": "job_replayed"}
        )
        replayed = await store.reserve_idempotency(account, scope, key, body_hash)
        assert replayed == {
            "request_hash": body_hash,
            "response": {"job_id": "job_replayed"},
        }

        # A different body under the same key is visible to the service, which
        # turns it into a 409 rather than a replayed ticket.
        changed = await store.reserve_idempotency(account, scope, key, "d" * 64)
        assert changed is not None and changed["request_hash"] == body_hash

        await store.clear_idempotency(account, scope, key)
        assert await store.reserve_idempotency(account, scope, key, body_hash) is None
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM ai_idempotency WHERE account_id = $1",
                uuid.UUID(account),
            )


@pytest.mark.asyncio
async def test_expire_stale_jobs_releases_the_hold(store):
    """A crashed worker must not lock the customer's credits forever."""
    import time as _time
    import uuid as _uuid

    from app.ai.store import JobRecord, Split

    account = str(_uuid.uuid4())
    source = f"gateway:expire-{_uuid.uuid4()}"
    job = JobRecord(
        job_id=_uuid.uuid4().hex,
        account_id=account,
        node_id="node_expiry_test",
        model="m",
        manifest_hash="a" * 64,
        status="placed",
        tier="standard",
        confidentiality="none",
        max_tokens=8,
        max_price_micro=100,
        prompt_tokens_estimate=4,
        hold_micro=100,
        ticket_hash="b" * 64,
        price_effective_from=0,
        split=Split(compute_pct=70, seeder_pct=20, platform_pct=10),
        created_at=int(_time.time()),
    )
    try:
        await store.credit(
            account,
            1_000,
            source=source,
            idempotency_key="expire-seed",
            kind="credit_purchase",
        )
        await store.create_job(job)
        await store.place_hold(job.job_id, account, 100)
        assert await store.held_micro(account) == 100
        # TTL 0 makes the just-created job immediately stale.
        expired = await store.expire_stale_jobs(0)
        assert job.job_id in expired
        assert await store.held_micro(account) == 0
        reloaded = await store.get_job(job.job_id)
        assert reloaded is not None and reloaded.status == "expired"
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute("DELETE FROM ai_jobs WHERE job_id = $1", job.job_id)
            await conn.execute("DELETE FROM ai_holds WHERE job_id = $1", job.job_id)
            await conn.execute(
                "DELETE FROM ai_ledger_entries WHERE credit_account = $1 OR debit_account = $2",
                account_credits(account),
                source,
            )


@pytest.mark.asyncio
async def test_signup_grants_enforce_one_identity_and_count_velocity(store):
    """The anti-farming columns are real on Postgres, not only in the memory store.

    A second account with the same canonical email hash must not get a row (the
    partial unique index), and the velocity counters must respect their window
    and their grouping columns. This is the lane where "one grant per identity"
    is an index rather than a Python `if`.
    """
    first = str(uuid.uuid4())
    second = str(uuid.uuid4())
    identity = "a" * 64
    try:
        assert await store.record_signup_grant(
            first,
            "ip-one",
            1_000,
            email_hash=identity,
            device_hash="device-one",
            email_domain="farm.example",
        )
        # Same inbox, different account/IP/device: the identity index refuses.
        assert not await store.record_signup_grant(
            second,
            "ip-two",
            2_000,
            email_hash=identity,
            device_hash="device-two",
            email_domain="farm.example",
        )
        assert await store.count_grants_for_identity(identity) == 1
        assert await store.count_grants_for_account(first) == 1
        assert await store.count_grants_for_account(second) == 0
        assert await store.count_grants_for_device("device-one", 0) == 1
        assert await store.count_grants_for_domain("farm.example", 0) == 1
        # A window that starts after the grant sees nothing.
        assert await store.count_grants_for_ip("ip-one", 1_001) == 0
        assert await store.count_signup_grants_since(2_001) == 0
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM ai_signup_grants WHERE account_id = ANY($1::uuid[])",
                [uuid.UUID(first), uuid.UUID(second)],
            )


@pytest.mark.asyncio
async def test_console_key_listing_and_revocation_are_account_scoped(store):
    """The console's key list never carries a hash, and revoking is scoped.

    Postgres is the only place these queries run (the in-memory store has its
    own implementation), so the SQL is what is under test here.
    """
    from app.ai.store import ApiKeyRecord

    mine, theirs = str(uuid.uuid4()), str(uuid.uuid4())
    hashes = [f"hash-{uuid.uuid4().hex}" for _ in range(2)]
    # ai_accounts references users(id): the console creates keys for real users.
    async with store.pool.acquire() as conn:
        for account in (mine, theirs):
            await conn.execute(
                "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'x')",
                uuid.UUID(account),
                f"console-{account}@example.com",
            )
    for account, digest, prefix in (
        (mine, hashes[0], "tcdn_mineprefix"),
        (theirs, hashes[1], "tcdn_theirprefix"),
    ):
        await store.credit(
            account,
            1,
            source="gateway:test",
            idempotency_key=f"seed-{digest}",
            kind="credit_purchase",
        )
        await store.create_api_key(
            ApiKeyRecord(account_id=account, key_hash=digest, prefix=prefix)
        )
    try:
        listed = await store.list_api_keys(mine)
        assert [record.prefix for record in listed] == ["tcdn_mineprefix"]
        assert listed[0].key_id and listed[0].status == "active"

        # Someone else's key id cannot be revoked through my account.
        their_key = (await store.list_api_keys(theirs))[0]
        assert await store.revoke_api_key(mine, their_key.key_id) is False
        assert (await store.get_api_key(hashes[1])) is not None

        assert await store.revoke_api_key(mine, listed[0].key_id) is True
        assert await store.revoke_api_key(mine, listed[0].key_id) is False
        assert await store.get_api_key(hashes[0]) is None
        revoked = (await store.list_api_keys(mine))[0]
        assert revoked.status == "revoked" and revoked.revoked_at
    finally:
        async with store.pool.acquire() as conn:
            # ai_accounts and ai_api_keys cascade from users.
            await conn.execute(
                "DELETE FROM users WHERE id = ANY($1::uuid[])",
                [uuid.UUID(mine), uuid.UUID(theirs)],
            )
            await conn.execute(
                "DELETE FROM ai_ledger_entries WHERE credit_account = ANY($1::text[])",
                [account_credits(mine), account_credits(theirs)],
            )


@pytest.mark.asyncio
async def test_ledger_amount_answers_the_paid_question(store):
    """A checkout is 'paid' only if the ledger has its reference."""
    account = str(uuid.uuid4())
    reference = f"tcdnai-sim-starter-{uuid.uuid4().hex[:12]}"
    try:
        assert await store.ledger_amount(f"payment:fake:{reference}") is None
        await store.credit(
            account,
            7_500,
            source="gateway:fake:clearing",
            idempotency_key=f"payment:fake:{reference}",
            kind="credit_purchase",
        )
        assert await store.ledger_amount(f"payment:fake:{reference}") == 7_500
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM ai_ledger_entries WHERE idempotency_key = $1",
                f"payment:fake:{reference}",
            )


@pytest.mark.asyncio
async def test_settled_job_timestamps_are_epoch_seconds(store):
    """created_at/settled_at must be ints, not timestamptz objects.

    The console renders these directly; a datetime that leaks through the
    dataclass contract becomes an invalid date in the browser (it took the job
    page down with a RangeError before this test existed).
    """
    from app.ai.store import JobRecord, Split

    account = str(uuid.uuid4())
    job_id = f"job-{uuid.uuid4().hex[:12]}"
    async with store.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'x')",
            uuid.UUID(account),
            f"settled-{account}@example.com",
        )
    try:
        await store.create_job(
            JobRecord(
                job_id=job_id,
                account_id=account,
                node_id="node-test",
                model="llama-3.1-8b-instruct",
                manifest_hash="a" * 64,
                status="placed",
                tier="standard",
                confidentiality="none",
                max_tokens=8,
                max_price_micro=1_000,
                prompt_tokens_estimate=1,
                hold_micro=100,
                ticket_hash="b" * 64,
                price_effective_from=0,
                split=Split(compute_pct=70, seeder_pct=10, platform_pct=20),
            )
        )
        # Only settle_job() stamps settled_at, so set it the same way the DB does.
        async with store.pool.acquire() as conn:
            await conn.execute(
                "UPDATE ai_jobs SET status = 'settled', settled_at = NOW() WHERE job_id = $1",
                job_id,
            )
        job = await store.get_job(job_id)
        assert job is not None
        assert isinstance(job.created_at, int) and job.created_at > 0
        assert isinstance(job.settled_at, int) and job.settled_at > 0
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute("DELETE FROM ai_jobs WHERE job_id = $1", job_id)
            await conn.execute("DELETE FROM users WHERE id = $1", uuid.UUID(account))


@pytest.mark.asyncio
async def test_shadow_tokenizer_rows_round_trip_and_aggregate(store):
    """T5 on the real store: the columns accept the measurement and report it.

    The in-memory store proves the wiring; this proves the SQL. It also pins
    that ``record_shadow_*`` touches nothing else on the job row.
    """
    from app.ai.ledger import Split
    from app.ai.store import JobRecord

    account = str(uuid.uuid4())
    job_id = uuid.uuid4().hex
    async with store.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ($1,$2,'x')",
            uuid.UUID(account),
            f"{account}@shadow.test",
        )
        await conn.execute(
            "INSERT INTO ai_accounts (account_id) VALUES ($1) ON CONFLICT DO NOTHING",
            uuid.UUID(account),
        )
    job = JobRecord(
        job_id=job_id,
        account_id=account,
        node_id="node_shadow",
        model="shadow-test-model",
        manifest_hash="a" * 64,
        status="placed",
        tier="standard",
        confidentiality="none",
        max_tokens=16,
        max_price_micro=1,
        prompt_tokens_estimate=5,
        hold_micro=1,
        ticket_hash="b" * 64,
        price_effective_from=0,
        split=Split(),
    )
    try:
        await store.create_job(job)
        await store.record_shadow_prompt(
            job_id,
            tokenizer_id="synthetic-wordlevel",
            profile_hash="p" * 64,
            prompt_tokens=7,
            delta_prompt=2,
        )
        await store.record_shadow_output(job_id, output_tokens=9, delta_output=-1)

        async with store.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM ai_jobs WHERE job_id = $1", job_id)
        assert (row["tokenizer_id"], row["profile_hash"]) == (
            "synthetic-wordlevel",
            "p" * 64,
        )
        assert (
            row["shadow_prompt_tokens"],
            row["shadow_output_tokens"],
            row["shadow_delta_prompt"],
            row["shadow_delta_output"],
        ) == (7, 9, 2, -1)
        # Billing columns untouched.
        assert (row["prompt_tokens_estimate"], row["hold_micro"], row["status"]) == (
            5,
            1,
            "placed",
        )

        report = await store.shadow_tokenizer_report()
        assert {
            "tokenizer_id": "synthetic-wordlevel",
            "profile_hash": "p" * 64,
            "jobs": 1,
            "prompt_exact": 0,
            "output_exact": 0,
        } in report["by_profile"]
        assert report["output"]["distribution"].get("-1", 0) >= 1
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute("DELETE FROM ai_jobs WHERE job_id = $1", job_id)
            await conn.execute(
                "DELETE FROM ai_accounts WHERE account_id = $1", uuid.UUID(account)
            )
            await conn.execute("DELETE FROM users WHERE id = $1", uuid.UUID(account))


@pytest.mark.asyncio
async def test_mark_dispatched_is_single_use_on_postgres(store):
    """K2 on the real store: one atomic statement, one winner, one timestamp."""
    import time

    from app.ai.ledger import Split
    from app.ai.store import JobRecord

    account = str(uuid.uuid4())
    job_id = uuid.uuid4().hex
    async with store.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ($1,$2,'x')",
            uuid.UUID(account),
            f"{account}@dispatch.test",
        )
        await conn.execute(
            "INSERT INTO ai_accounts (account_id) VALUES ($1) ON CONFLICT DO NOTHING",
            uuid.UUID(account),
        )
    job = JobRecord(
        job_id=job_id,
        account_id=account,
        node_id="node_dispatch",
        model="dispatch-test-model",
        manifest_hash="a" * 64,
        status="placed",
        tier="standard",
        confidentiality="none",
        max_tokens=16,
        max_price_micro=1,
        prompt_tokens_estimate=5,
        hold_micro=1,
        ticket_hash="b" * 64,
        price_effective_from=0,
        split=Split(),
    )
    try:
        await store.create_job(job)
        stamp = int(time.time())
        assert await store.mark_dispatched(job_id, stamp) is True
        # A second dispatch is refused, and the first timestamp is untouched.
        assert await store.mark_dispatched(job_id, stamp + 60) is False
        row = await store.get_job(job_id)
        assert row.dispatched_at == stamp
        assert row.status == "placed"
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute("DELETE FROM ai_jobs WHERE job_id = $1", job_id)
            await conn.execute(
                "DELETE FROM ai_accounts WHERE account_id = $1", uuid.UUID(account)
            )
            await conn.execute("DELETE FROM users WHERE id = $1", uuid.UUID(account))


@pytest.mark.asyncio
async def test_only_one_dispatcher_takes_a_scheduled_canary(store):
    """C10: two sweeps must not hand the same canary to the same worker twice.

    The 50-canary burst lost an honest canary in 1 of 20 runs this way: two
    coordinator processes read the same ``scheduled`` row, each pushed the
    handoff into the park, the loser's gateway idled out and failed the run as
    ``canary_transport_failed``, and the worker's pull-start then 404'd because
    the run was no longer live. The scheduled -> dispatched transition must be
    the thing that decides, not a prior read.
    """
    from app.ai.store import CanaryRunRecord

    job_id = "canary_" + uuid.uuid4().hex[:12]
    node_id = "node_canary_dispatch_" + uuid.uuid4().hex[:8]
    await store.save_canary_run(
        CanaryRunRecord(
            job_id=job_id,
            node_id=node_id,
            model_id="dispatch-test-model",
            probe_id="canary-1",
            status="scheduled",
            created_at=int(time.time()),
        )
    )
    try:
        results = await asyncio.gather(
            *(store.mark_canary_dispatched(job_id) for _ in range(8))
        )
        assert results.count(True) == 1, results
        run = await store.get_canary_run(job_id)
        assert run is not None and run.status == "dispatched"
        # A dispatched run is never taken again.
        assert await store.mark_canary_dispatched(job_id) is False
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM ai_canary_probe_uses WHERE node_id = $1", node_id
            )
            await conn.execute("DELETE FROM ai_canary_runs WHERE job_id = $1", job_id)


@pytest.mark.asyncio
async def test_expire_stale_jobs_releases_an_orphan_hold_with_no_job(store):
    """C12/Z1b: place_hold committed, create_job failed, hold had no job row."""
    import time as _time
    import uuid as _uuid

    account = str(_uuid.uuid4())
    job_id = _uuid.uuid4().hex
    source = f"gateway:orphan-{_uuid.uuid4()}"
    try:
        await store.credit(
            account,
            1_000,
            source=source,
            idempotency_key="orphan-hold-seed",
            kind="credit_purchase",
        )
        await store.place_hold(job_id, account, 100)
        assert await store.held_micro(account) == 100
        async with store.pool.acquire() as conn:
            await conn.execute(
                "UPDATE ai_holds SET created_at = NOW() - make_interval(secs => 120) "
                "WHERE job_id = $1",
                job_id,
            )
        await store.expire_stale_jobs(int(_time.time()))
        assert await store.held_micro(account) == 0
    finally:
        async with store.pool.acquire() as conn:
            await conn.execute("DELETE FROM ai_holds WHERE job_id = $1", job_id)
            await conn.execute(
                "DELETE FROM ai_ledger_entries WHERE credit_account = $1 OR debit_account = $2",
                account_credits(account),
                source,
            )
