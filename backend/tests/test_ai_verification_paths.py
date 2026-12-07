"""C10/X4: attacks on the verification path, across two real processes.

Two ``uvicorn app.main:app`` processes share one Postgres and one Redis (the
same harness X2 uses). Everything a worker can see about a run is compared
between a customer job and a verification run: the ticket's field set, its
lifetime on the wire, the job id's shape, and the sealed envelope's field set.
Then the money and transport edges of a verification run are attacked: a
receipt for a run nobody assigned, a receipt from the primary instead of the
verifier, a replayed receipt, a different output hash, another node's claim
and another node's frame upload, and a worker that parks and never starts.

The suspected tell from the spec -- the 300 s verification ticket TTL -- is
measured first, because a worker that can tell a check from a job can answer it
(and every other job) with anything.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid
from collections import Counter

import pytest
import pytest_asyncio

from app.ai import crypto
from app.ai.store import NodeRecord
from app.ai.worker import WorkerIdentity
from tests import test_ai_money_races as money
from tests import test_ai_pull_real_app as real

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not money.DSN or not money.REDIS,
        reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
    ),
]

#: Same batch settings as X2, except sampling is forced on (this is the
#: verification path) and the pull start window is short so the griefing case
#: can measure the bound instead of waiting 30 s.
X4_OVERRIDES = {
    **{
        key: value
        for key, value in money.X2_OVERRIDES.items()
        if key != "TCDN_AI_VERIFICATION_SAMPLE_PCT"
    },
    "TCDN_AI_VERIFICATION_SAMPLE_PCT": "100",
    "TCDN_AI_PULL_START_TIMEOUT_SECONDS": "3",
}

REPEATS = money.RACE_REPEATS

_VERIFIER_PRICE = 40_000_000


@pytest_asyncio.fixture
async def verify_env():
    """X2's isolated database and two-process app, with sampling at 100%."""
    database, dsn = await money._fresh_database()
    saved = real.DSN
    real.DSN = dsn
    seed = None
    env = None
    try:
        seed = await real._seed()
        seed.extra = await money._extra_node(seed)
        seed.admin_headers = await money._admin_headers(seed)
        # 2 s, not 0.2 s. The claim-theft case places a job, claims it, has
        # another node attempt an upload, and only then sends the legitimate
        # pull-start: four round trips. At 0.2 s the gateway's early-fail fired
        # between the claim and that start in 2 of 20 isolated runs, and the
        # test saw `job_failed / job is no longer startable` instead of the
        # theft being refused. 2 s fits those loopback round trips without
        # making each of the 50 repeats wait a whole 10 s window (shipping
        # default is 30 s); the theft refusal is what this test is about.
        env = await real._boot(
            seed, count=2, pool_size=6, idle_seconds=2, overrides=X4_OVERRIDES
        )
        env.extra = seed.extra
        env.dsn = dsn
        yield env
        await money._close_batch(env)
    finally:
        if env is not None:
            await real._teardown(seed, env.clients, env.procs)
        elif seed is not None:
            await real._teardown(seed, [], [])
        real.DSN = saved
        await money._drop_database(database, dsn)


def _auth(env) -> dict[str, str]:
    return {"Authorization": f"Bearer {env.api_key}"}


async def _both(env) -> None:
    """Primary pull node and the push verifier both eligible; primary wins.

    Selection is a score, so the verifier is priced high enough that the cheap
    pull node is chosen for the customer job -- the verification is then
    scheduled onto the other operator, which is what the gateway does with a
    sampled run.
    """
    await env.pool.execute(
        """UPDATE ai_nodes
           SET suspended = (node_id NOT IN ($1, $2)),
               transport = CASE WHEN node_id = $1 THEN 'pull' ELSE 'push' END,
               endpoint = CASE WHEN node_id = $1 THEN ''
                               ELSE COALESCE(NULLIF(endpoint, ''), 'http://127.0.0.1:9/a') END,
               price_micro_per_mtok = CASE WHEN node_id = $1 THEN 1000000 ELSE $3 END,
               last_heartbeat = $4""",
        env.node.node_id,
        env.extra.node_id,
        _VERIFIER_PRICE,
        int(time.time()),
    )


async def _handoff(env, *, temperature: float = 0.0):
    """Park the primary, place a gateway job, return the handed-over envelope."""
    await _both(env)
    parked = asyncio.create_task(
        env.a.post(
            f"/api/ai/v1/nodes/{env.node.node_id}/pull",
            json=real._park_envelope(env, wait_seconds=8),
            headers=_auth(env),
            timeout=20,
        )
    )
    await real._wait_parked(env, task=parked)
    completion = asyncio.create_task(
        env.b.post(
            "/v1/chat/completions",
            json={
                "model": env.model,
                "messages": [{"role": "user", "content": "hi there"}],
                "max_tokens": 8,
                "temperature": temperature,
            },
            headers=_auth(env),
            timeout=20,
        )
    )
    handed = await asyncio.wait_for(parked, 10)
    assert handed.status_code == 200, handed.text
    body = handed.json()
    row = await env.pool.fetchrow(
        "SELECT * FROM ai_jobs WHERE job_id = $1", body["job_id"]
    )
    assert row is not None
    return body, completion, row


def _ticket(body) -> dict:
    return body["sealed"]["ticket"]


def _ticket_payload(ticket: dict) -> dict:
    return ticket["payload"]


def _lifetime(ticket: dict) -> int:
    payload = _ticket_payload(ticket)
    return int(payload["expires_at"]) - int(payload["issued_at"])


def _field_set(ticket: dict) -> tuple[str, ...]:
    return tuple(sorted(_ticket_payload(ticket)))


_HEX32 = re.compile(r"^[0-9a-f]{32}$")


# ── 1: can a worker tell it is being verified? ──────────────────────────────


async def test_verification_tickets_carry_the_customer_lifetime(verify_env):
    """The verification ticket is a wire object: its TTL must not be a tell.

    A worker reads ``ticket.payload.expires_at - issued_at`` before it runs
    anything. If a sample's is 300 s and a customer job's is 120 s, the check
    is announced in the envelope and can be answered from a lookup table.
    """
    env = verify_env
    lifetimes: Counter = Counter()
    fields: Counter = Counter()
    shapes: Counter = Counter()
    for _ in range(REPEATS):
        body, completion, job = await _handoff(env)
        customer = _ticket(body)
        record = await env.pool.fetchrow(
            "SELECT ticket FROM ai_verifications WHERE job_id = $1", job["job_id"]
        )
        assert record is not None and record["ticket"], "no sampled verification"
        sample = record["ticket"]
        if isinstance(sample, str):
            import json

            sample = json.loads(sample)

        lifetimes[
            f"customer={_lifetime(customer)}s verification={_lifetime(sample)}s"
        ] += 1
        fields[
            f"same={_field_set(customer) == _field_set(sample)} "
            f"customer={_field_set(customer)}"
        ] += 1
        shapes[
            f"customer_hex32={bool(_HEX32.match(_ticket_payload(customer)['job_id']))} "
            f"verification_hex32={bool(_HEX32.match(_ticket_payload(sample)['job_id']))}"
        ] += 1

        assert _lifetime(sample) == _lifetime(customer), (
            "the verification ticket's lifetime differs from a customer job's "
            f"({_lifetime(sample)}s vs {_lifetime(customer)}s)"
        )
        assert _field_set(sample) == _field_set(customer)
        assert _HEX32.match(_ticket_payload(sample)["job_id"])

        # Close the handoff so the batch does not accumulate live parks.
        await env.a.post(
            f"/api/ai/v1/jobs/{job['job_id']}/pull-fail",
            json=real._start_envelope(env, job["job_id"], body["claim_id"]),
            headers=_auth(env),
        )
        await asyncio.wait_for(completion, 20)

    money._print_table("X4 ticket lifetime seen by a worker", lifetimes)
    money._print_table("X4 ticket field set, customer vs verification", fields)
    money._print_table("X4 ticket job id shape", shapes)
    await money._batch_assertions(env, f"verification ticket tell ({REPEATS} runs)")


async def test_a_verification_ticket_is_minted_at_handoff(verify_env):
    """Freshness is server-side: the ticket is issued when it is handed over.

    The run waits behind the customer job, so its ticket cannot be minted at
    scheduling time without either expiring or being long-lived. It is minted
    here, at dispatch, with the same lifetime a customer job's has.
    """
    env = verify_env
    await money._only(env, env.node.node_id)
    placed = await env.a.post(
        "/api/ai/v1/placements",
        json={
            "model": env.model,
            "max_tokens": 8,
            "prompt_tokens_estimate": 40,
        },
        headers=_auth(env),
    )
    assert placed.status_code == 200, placed.text
    customer = placed.json()["ticket"]
    job = await env.pool.fetchrow(
        "SELECT * FROM ai_jobs WHERE job_id = $1", placed.json()["job_id"]
    )

    # A sample recorded now, dispatched two seconds later: the wait behind the
    # primary is exactly why the ticket used to be long-lived. The one handed
    # over must instead be fresh, and carry a customer job's lifetime.
    scheduled_at = int(time.time())
    shadow = await _pin_scheduled(env, job, env.extra.node_id)
    await asyncio.sleep(2)

    assignment = await env.coordinator.verification_assignment(job["job_id"])
    assert assignment is not None, "the sample could not be dispatched"
    sample = assignment["ticket"]
    issued_at = int(_ticket_payload(sample)["issued_at"])
    print(
        f"\nX4 ticket freshness: scheduled_at={scheduled_at} issued_at={issued_at} "
        f"customer_lifetime={_lifetime(customer)}s "
        f"verification_lifetime={_lifetime(sample)}s"
    )
    assert issued_at >= scheduled_at + 1, (
        "the verification ticket was minted at scheduling time, not at handoff"
    )
    assert _lifetime(sample) == _lifetime(customer)
    assert _ticket_payload(sample)["job_id"] == shadow

    # One dispatch only: asking again must not hand the run to a second node.
    again = await env.coordinator.verification_assignment(job["job_id"])
    print(f"X4 second verification_assignment for the same run: {again}")
    assert again is None
    await money._batch_assertions(env, "verification ticket freshness")


async def _pin_scheduled(env, job, verifier_node_id: str | None = None) -> str:
    """Make the sampled record a scheduled run for a chosen verifier.

    The placement route records the sample as ``skipped_nondeterministic``
    (only the gateway can re-run the prompt), so the dispatch precondition is
    set here instead of inserting a second row for the same job -- the
    per-job primary key is part of the contract.
    """
    row = await env.pool.fetchrow(
        "SELECT verification_job_id FROM ai_verifications WHERE job_id = $1",
        job["job_id"],
    )
    assert row is not None, "the placement recorded no sampled run"
    await env.pool.execute(
        """UPDATE ai_verifications
           SET status = 'scheduled', outcome = NULL, reason = NULL,
               ticket = NULL, shadow_output_sha256 = NULL,
               verification_node_id = COALESCE($2, verification_node_id)
           WHERE job_id = $1""",
        job["job_id"],
        verifier_node_id,
    )
    return str(row["verification_job_id"])


def _verification_envelope(env, job, shadow: str, signer, **overrides) -> dict:
    payload = money._verification_payload(job, shadow, env.extra.node_id, **overrides)
    return money._envelope(payload, signer)


# ── 2: receipts for runs nobody assigned, forgeries, replays ────────────────


async def test_verification_receipts_are_bound_to_the_assigned_verifier(
    verify_env,
):
    env = verify_env
    counts: Counter = Counter()
    for _ in range(REPEATS):
        job = await money._place(env, env.node.node_id)
        assert (await money._submit(env.a, job, env.identity)).status_code == 200
        shadow = await _pin_scheduled(env, job, env.extra.node_id)
        ledger = "SELECT kind, amount_micro FROM ai_ledger_entries WHERE job_id = $1"

        # (a) an id that is not a verification run at all. The route checks
        # the path against the signed body first, so this is both a mismatch
        # and an unknown run; it must never be routed to the customer ledger.
        stranger = uuid.uuid4().hex
        unknown = await env.a.post(
            f"/api/ai/v1/jobs/{stranger}/receipt",
            json=_verification_envelope(env, job, stranger, env.extra.identity),
        )
        counts[f"unknown run: {money._outcome(unknown)}"] += 1
        assert unknown.status_code in (404, 422), unknown.text
        assert (
            await env.pool.fetchval(
                "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1",
                stranger,
            )
            == 0
        )

        # (b) the assigned verifier's id, signed by the *primary* node.
        forged = await env.a.post(
            f"/api/ai/v1/jobs/{shadow}/receipt",
            json=_verification_envelope(env, job, shadow, env.identity),
        )
        counts[f"forged verifier: {money._outcome(forged)}"] += 1
        assert forged.status_code in (400, 401, 403), forged.text
        assert (
            await env.pool.fetchval(
                "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1 "
                "AND kind = 'verification_compute'",
                job["job_id"],
            )
            == 0
        )

        # (c) the assigned verifier's own signed receipt: paid once.
        first = await env.a.post(
            f"/api/ai/v1/jobs/{shadow}/receipt",
            json=_verification_envelope(env, job, shadow, env.extra.identity),
        )
        counts[f"assigned verifier: {money._outcome(first)}"] += 1
        assert first.status_code == 200, first.text
        payout = first.json()["payout_micro"]
        assert payout > 0

        # (d) the identical receipt again, on the other replica: no second pay.
        replay = await env.b.post(
            f"/api/ai/v1/jobs/{shadow}/receipt",
            json=_verification_envelope(env, job, shadow, env.extra.identity),
        )
        counts[f"replay: {money._outcome(replay)}"] += 1
        assert replay.status_code in (200, 409), replay.text
        rows = await env.pool.fetch(ledger, job["job_id"])
        paid = [row for row in rows if row["kind"] == "verification_compute"]
        assert len(paid) == 1, [dict(row) for row in rows]
        assert int(paid[0]["amount_micro"]) == payout

        # (e) a different claimed output for the same run: conflict, no pay.
        different = await env.a.post(
            f"/api/ai/v1/jobs/{shadow}/receipt",
            json=_verification_envelope(
                env,
                job,
                shadow,
                env.extra.identity,
                output_sha256=hashlib.sha256(b"x4-other-output").hexdigest(),
            ),
        )
        counts[f"different output: {money._outcome(different)}"] += 1
        assert different.status_code == 409, different.text
        assert different.json()["error"]["code"] == "duplicate_receipt"
        assert (
            await env.pool.fetchval(
                "SELECT COUNT(*) FROM ai_ledger_entries WHERE job_id = $1 "
                "AND kind = 'verification_compute'",
                job["job_id"],
            )
            == 1
        )

    money._print_table("X4 verification receipt attacks", counts)
    await money._batch_assertions(env, f"verification receipts ({REPEATS} runs)")


# ── 3: stealing another node's claim or frame upload ────────────────────────


def _start_envelope_for(identity, job_id: str, claim_id: str, sent_at=None) -> dict:
    from app.ai.models import PullStartPayload

    payload = PullStartPayload(
        node_id=identity.node_id,
        job_id=job_id,
        claim_id=claim_id,
        sent_at=int(sent_at if sent_at is not None else time.time()),
    ).model_dump(mode="json")
    return {
        "payload": payload,
        "key_id": identity.identity_key_id,
        "sig": crypto.sign(
            real.PULL_START_DOMAIN, payload, identity.identity_private_key
        ),
    }


def _upload_headers(identity, claim_id: str, sent_at: int) -> dict[str, str]:
    signed = crypto.sign(
        real.PULL_START_DOMAIN,
        {"node_id": identity.node_id, "claim_id": claim_id, "sent_at": sent_at},
        identity.identity_private_key,
    )
    return {
        "X-TCDN-Node-Id": identity.node_id,
        "X-TCDN-Claim-Id": claim_id,
        "X-TCDN-Sent-At": str(sent_at),
        "X-TCDN-Signature": signed,
    }


async def test_another_node_cannot_take_the_handoff(verify_env):
    """A different registered node may not start or upload the claim.

    Both nodes belong to the same account, so nothing in the account layer
    separates them: the proof has to be the claim itself, signed by the node
    the coordinator handed it to.
    """
    env = verify_env
    counts: Counter = Counter()
    for _ in range(REPEATS):
        body, completion, _job = await _handoff(env)
        claim_id = body["claim_id"]
        job_id = body["job_id"]
        sent_at = int(time.time())

        stolen_start = await env.a.post(
            f"/api/ai/v1/jobs/{job_id}/pull-start",
            json=_start_envelope_for(env.extra.identity, job_id, claim_id, sent_at),
            headers=_auth(env),
        )
        counts[f"steal start: {money._outcome(stolen_start)}"] += 1
        assert stolen_start.status_code >= 400, stolen_start.text
        assert not await env.pull_redis.exists(f"ai:pull:started:{job_id}")

        stolen_frames = await env.a.post(
            f"/api/ai/v1/jobs/{job_id}/pull-frames",
            content=b"",
            headers={
                **_auth(env),
                **_upload_headers(env.extra.identity, claim_id, sent_at),
            },
        )
        counts[f"steal upload: {money._outcome(stolen_frames)}"] += 1
        assert stolen_frames.status_code >= 400, stolen_frames.text
        assert not await env.pull_redis.exists(f"ai:pull:frames:{job_id}")

        legit = await env.a.post(
            f"/api/ai/v1/jobs/{job_id}/pull-start",
            json=real._start_envelope(env, job_id, claim_id),
            headers=_auth(env),
        )
        counts[f"own start: {money._outcome(legit)}"] += 1
        assert legit.status_code == 200, legit.text

        await env.a.post(
            f"/api/ai/v1/jobs/{job_id}/pull-fail",
            json=real._start_envelope(env, job_id, claim_id),
            headers=_auth(env),
        )
        await asyncio.wait_for(completion, 20)

    money._print_table("X4 claim theft on the pull transport", counts)
    await money._batch_assertions(env, f"claim theft ({REPEATS} runs)")


# ── canaries: are the probes a fingerprint? ─────────────────────────────────

#: Representative customer traffic, by class, as this deployment actually sees
#: it (soak clients send short instructions; the gateway also serves longer
#: requests). Used only to compare the canary bank's shape with normal traffic.
TRAFFIC_CLASSES: dict[str, list[str]] = {
    "greeting": ["hello", "hi there", "Hello, are you there?"],
    "short instruction": [
        "Summarise this in one line: the build failed on the test stage.",
        "Translate 'good morning' into French.",
        "List three colours.",
    ],
    "code": [
        "Fix this Python snippet:\n\ndef add(a, b):\n    return a - b",
        "What does git rebase do? Explain briefly.",
    ],
    "long form": [
        (
            "Write a short paragraph explaining how a content delivery network "
            "caches an object at the edge, including what happens on a cache "
            "miss and how the origin is protected from a thundering herd."
        ),
        (
            "Compare TCP and QUIC for interactive video, mention head-of-line "
            "blocking, handshake latency and middlebox behaviour."
        ),
    ],
}


def _features(text: str) -> dict[str, object]:
    words = re.findall(r"[A-Za-z0-9']+", text)
    shingles = {
        " ".join(words[index : index + 3]).lower()
        for index in range(max(0, len(words) - 2))
    }
    return {
        "length": len(text),
        "words": len(words),
        "question": text.rstrip().endswith("?"),
        "format_instruction": bool(
            re.search(
                r"\b(only|reply with|answer with|return|give)\b",
                text,
                re.IGNORECASE,
            )
        ),
        "shingles": shingles,
        "first_word": words[0].lower() if words else "",
    }


async def test_canary_prompts_are_not_a_fingerprint():
    """Measure whether a probe can be spotted by shape rather than by its text.

    The original bank was four probes of 47-59 characters, three of which said
    "one word only": a worker could recognise a check with one regex, without
    ever seeing the bank. This measures the bank against representative traffic
    classes and fails if a single 3-word shingle or opening word covers too much
    of it.
    """
    from app.ai.canary_bank import measurement_prompts

    # C10/C-PRIV: the committed bank is gone. Measure the configured private
    # bank when one is installed, otherwise the bank the parametric generator
    # produces (same kinds, same template set) -- never a committed sample.
    prompts = measurement_prompts()
    bank = [_features(text) for text in prompts]
    traffic = [_features(text) for texts in TRAFFIC_CLASSES.values() for text in texts]
    shingle_counts: Counter = Counter()
    for item in bank:
        shingle_counts.update(item["shingles"])
    openings: Counter = Counter(item["first_word"] for item in bank)
    lengths = [int(item["length"]) for item in bank]

    print("\nX4 canary bank shape (private/parametric, not committed)")
    print(f"{'probe':<22} {'len':>4} {'words':>5} {'question':>8} {'format':>6}")
    for index, item in enumerate(bank, start=1):
        print(
            f"{f'probe-{index}':<22} {item['length']:>4} {item['words']:>5} "
            f"{item['question']!s:>8} {item['format_instruction']!s:>6}"
        )
    print(
        f"\nbank size={len(bank)} lengths={min(lengths)}-{max(lengths)} "
        f"format_instruction={sum(bool(i['format_instruction']) for i in bank)}/"
        f"{len(bank)} "
        f"traffic_format_instruction="
        f"{sum(bool(i['format_instruction']) for i in traffic)}/{len(traffic)}"
    )
    shared = shingle_counts.most_common(3)
    print(f"most repeated bank shingles: {shared}")
    print(f"distinct opening words: {sorted(openings)}")

    assert len(bank) >= 16, "the bank is too small to draw from"
    assert max(lengths) - min(lengths) >= 30, "probe lengths are a fingerprint"
    top_shingle, top_hits = shared[0]
    assert top_hits / len(bank) <= 0.25, (
        f"the shingle {top_shingle!r} appears in {top_hits}/{len(bank)} probes"
    )
    assert len(openings) >= 8, "probe openings are a fingerprint"


# ── 4: a worker that parks and never starts ─────────────────────────────────


async def _extra_pull_node(env) -> object:
    identity = WorkerIdentity.generate("pending")
    identity.node_id = "node_" + uuid.uuid4().hex[:24]
    node = NodeRecord(
        node_id=identity.node_id,
        owner_id=env.account,
        identity_public_key=identity.identity_public_key,
        identity_key_id=identity.identity_key_id,
        session_public_key=identity.session_public_key,
        models=[env.model],
        vram_gb=24,
        region="eu-west",
        price_micro_per_mtok=1_000_000,
        endpoint="",
        transport="pull",
        last_heartbeat=int(time.time()),
        healthy=True,
    )
    await env.coordinator.store.register_node(node)
    return type(
        "ExtraPull",
        (),
        {"identity": identity, "node_id": node.node_id, "node": node},
    )()


async def _wait_park(env, node_id: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await env.pull_redis.exists(f"ai:pull:park:{node_id}"):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"park key for {node_id} never appeared")


def _park_envelope_for(node_id: str, identity) -> dict:
    from app.ai.models import PullRequestPayload

    payload = PullRequestPayload(
        node_id=node_id,
        park_nonce=uuid.uuid4().hex,
        wait_seconds=8,
        sent_at=int(time.time()),
    ).model_dump(mode="json")
    return {
        "payload": payload,
        "key_id": identity.identity_key_id,
        "sig": crypto.sign(real.PULL_DOMAIN, payload, identity.identity_private_key),
    }


async def test_a_griefer_cannot_hold_a_slot_forever(verify_env):
    """A park that takes a job and never starts it must not starve the fleet.

    Two pull nodes are parked. The first job is handed to one of them, which
    then goes silent. The second job must still be handed to the *other* node
    (no queuing behind the griefed slot), and the griefed slot's claim and
    reservation must carry a bounded TTL -- the job's start window, not the
    claim lifetime -- so the slot is free again on its own.
    """
    env = verify_env
    other = await _extra_pull_node(env)
    await env.pool.execute(
        """UPDATE ai_nodes
           SET suspended = (node_id NOT IN ($1, $2)),
               transport = 'pull', endpoint = '',
               last_heartbeat = $3""",
        env.node.node_id,
        other.node_id,
        int(time.time()),
    )

    async def _park(node_id: str, identity, parker) -> asyncio.Task:
        task = asyncio.create_task(
            parker.post(
                f"/api/ai/v1/nodes/{node_id}/pull",
                json=_park_envelope_for(node_id, identity),
                headers=_auth(env),
                timeout=20,
            )
        )
        await _wait_park(env, node_id)
        return task

    completions = []
    handed = []
    for node_id, identity, parker in (
        (env.node.node_id, env.identity, env.a),
        (other.node_id, other.identity, env.a),
    ):
        park = await _park(node_id, identity, parker)
        completion = asyncio.create_task(
            env.b.post(
                "/v1/chat/completions",
                json={
                    "model": env.model,
                    "messages": [{"role": "user", "content": "hi there"}],
                    "max_tokens": 8,
                    "temperature": 0.0,
                },
                headers=_auth(env),
                timeout=20,
            )
        )
        completions.append(completion)
        response = await asyncio.wait_for(park, 10)
        print(
            f"X4 griefing handoff to {node_id}: {response.status_code} "
            f"{response.text[:80]!r}"
        )
        assert response.status_code == 200, response.text
        handed.append(response.json())

    first, second = handed
    print(
        f"\nX4 griefing: job1={first['job_id']} job2={second['job_id']} "
        f"distinct_jobs={first['job_id'] != second['job_id']}"
    )
    assert first["job_id"] != second["job_id"]
    rows = await env.pool.fetch(
        "SELECT job_id, node_id, status FROM ai_jobs WHERE job_id = ANY($1::text[])",
        [first["job_id"], second["job_id"]],
    )
    nodes = {row["job_id"]: row["node_id"] for row in rows}
    print(f"X4 griefing jobs: {sorted(nodes.items())}")
    assert nodes[first["job_id"]] != nodes[second["job_id"]], (
        "both jobs went to one parked node; the second was queued behind the "
        "silent first job"
    )

    # The silent worker's claim and reservation are bounded, not immortal.
    claim_ttl = await env.redis.ttl(f"ai:pull:claimed:{first['job_id']}")
    reserve_ttl = await env.redis.ttl(f"ai:pull:reserve:{nodes[first['job_id']]}")
    print(f"X4 griefing TTLs: claim={claim_ttl}s reservation={reserve_ttl}s")
    # Either both keys exist with a bounded lifetime, or the silent worker's
    # claim was already ended (the start window or the gateway's no-frames
    # path), which is the bound being enforced early.
    if claim_ttl > 0 or reserve_ttl > 0:
        assert 0 < claim_ttl <= 900
        assert 0 < reserve_ttl <= 900

    # The start window expires the job and frees the slot on its own. Wait for
    # the terminal state instead of assuming the exact latency: the gateway's
    # no-frames path can fire before or after the start watchdog.
    deadline = time.monotonic() + 10
    record = None
    while time.monotonic() < deadline:
        record = await env.pool.fetchrow(
            "SELECT status FROM ai_jobs WHERE job_id = $1", first["job_id"]
        )
        if record["status"] in ("failed", "expired"):
            break
        await asyncio.sleep(0.1)
    assert record is not None
    hold = await env.pool.fetchval(
        "SELECT status FROM ai_holds WHERE job_id = $1", first["job_id"]
    )
    print(f"X4 griefing after the start window: status={record['status']} hold={hold}")
    assert record["status"] in ("failed", "expired")
    assert hold in ("released", "settled")
    assert not await env.redis.exists(f"ai:pull:reserve:{nodes[first['job_id']]}")

    for completion in completions:
        await asyncio.wait_for(completion, 20)
    await money._batch_assertions(env, "reservation griefing")
