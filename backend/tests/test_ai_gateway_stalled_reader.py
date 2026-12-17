"""F1-e: a client that stops reading must not pin anything forever.

The customer here is a raw socket. It reads the response headers (so the job id
is visible) and then stops reading *without closing*. uvicorn's ``send`` blocks
once the peer's receive window is full, so before this fix the response task,
the worker's stream and the job's hold stayed open for as long as the client
wanted — one pinned request slot per stalled reader, with no upper bound on how
long.

The gateway is the shipping ``app.main:app`` under uvicorn (two processes). The
worker is a real ``WorkerAgent`` behind a real uvicorn worker app, registered as
a push node, so the completion arrives over the same encrypted frame stream a
deployment uses.

The fix bounds each body write by ``gateway_client_drain_timeout_seconds``. When
the bound expires the response abandons the stream through the F1-a path (the
gateway's own measurement of the tokens it actually delivered is written), the
upstream worker stream is closed, and the ASGI response ends so uvicorn releases
the connection.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
import uvicorn

from app.ai.worker import create_worker_app
from tests.test_ai_pull_real_app import _boot, _port, _seed, _teardown
from tests.test_ai_pull_worker import _register

DSN = os.environ.get("TEST_POSTGRES_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
LANE = pytest.mark.skipif(
    not DSN or not REDIS,
    reason="needs TEST_POSTGRES_URL and TEST_REDIS_URL (real app lane)",
)
BACKEND = Path(__file__).resolve().parents[1]

#: How many stalled requests one evidence run makes. Five in the lane; the
#: report's 50-run batch sets ``TCDN_STALL_REPEATS=50``.
REPEATS = int(os.environ.get("TCDN_STALL_REPEATS", "5"))
DRAIN_TIMEOUT = 2.0

#: 15 tokens of 1 MiB = 15 MiB of decoded output. The gateway's cap for this
#: request is ``max_tokens * gateway_output_bytes_per_token`` = 16 MiB, and the
#: stream is far larger than a paused asyncio transport (64 KiB high-water write
#: buffer) plus the kernel's send buffer can absorb. The test proves the stall
#: instead of assuming it: the client must have received less than half of the
#: body when the abandoned stream's EOF arrives.
TOKEN_BYTES = 1024 * 1024
TOKENS = 15
FULL_BODY = TOKEN_BYTES * TOKENS

pytestmark = [pytest.mark.asyncio, LANE]


class FloodBackend:
    """A development backend that emits large deterministic tokens.

    Nothing here depends on an engine: it exists to fill the customer's socket
    faster than a client that stopped reading can drain it.
    """

    name = "flood-stub"
    transcript_source = "simulated"

    def __init__(self, *, tokens: int = TOKENS, size: int = TOKEN_BYTES) -> None:
        self.tokens = tokens
        self.size = size
        self.last_usage: dict[str, int] = {}
        self.last_transcript: tuple = ()
        #: Set when the engine generator is closed — the worker has let go of
        #: the request. The gateway closing the upstream stream must produce it.
        self.released = asyncio.Event()

    async def stream(self, *, model, messages, max_tokens, temperature, top_p, stop):
        count = min(self.tokens, max(1, int(max_tokens)))
        # A small request (the honest neighbour in the fairness test) must not be
        # answered with 15 MiB per token; the flood is for the stalled streams.
        size = self.size if int(max_tokens) > 64 else 64
        self.last_transcript = ()
        try:
            for index in range(count):
                letter = "abcdefghijklmnop"[index % 16]
                yield letter * size
            prompt_tokens = sum(len(m["content"]) for m in messages) // 4
            self.last_usage = {
                "input_tokens": max(1, prompt_tokens),
                "output_tokens": count,
            }
        finally:
            self.released.set()


class _WorkerApp:
    """The real worker HTTP surface on a loopback port."""

    def __init__(self, agent, port: int) -> None:
        self.agent = agent
        self.port = port
        self.server: uvicorn.Server | None = None
        self.task: asyncio.Task | None = None
        #: The shipping heartbeat cadence (three missed beats = 120 s = gone).
        self.heartbeat: asyncio.Task | None = None
        self.base_url = ""

    async def start(self) -> None:
        config = uvicorn.Config(
            create_worker_app(self.agent),
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
        )
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve())
        deadline = time.monotonic() + 20
        while not self.server.started:
            if self.task.done():
                raise AssertionError(f"worker app failed: {self.task.exception()}")
            if time.monotonic() > deadline:
                raise AssertionError("worker app never started")
            await asyncio.sleep(0.05)

    async def start_heartbeat(self, base_url: str) -> None:
        """Sign and post a real heartbeat every 20 s.

        A push node that never heartbeats stops being eligible after 120 s, and
        a 50-run batch is longer than that. The payload is signed by the worker
        identity and verified by the same route a deployment uses.
        """
        from app.ai import crypto
        from app.ai.models import HeartbeatPayload, SignedEnvelope
        from app.ai.service import HEARTBEAT_DOMAIN

        self.base_url = base_url

        async def loop() -> None:
            import httpx

            async with httpx.AsyncClient(base_url=base_url, timeout=10) as client:
                while True:
                    payload = HeartbeatPayload(
                        node_id=self.agent.identity.node_id,
                        free_vram_gb=24,
                        loaded_models=[
                            str(model) for model in self.agent.config.models
                        ],
                        sent_at=int(time.time()),
                    ).model_dump(mode="json")
                    envelope = SignedEnvelope(
                        payload=payload,
                        key_id=self.agent.identity.identity_key_id,
                        sig=crypto.sign(
                            HEARTBEAT_DOMAIN,
                            payload,
                            self.agent.identity.identity_private_key,
                        ),
                    )
                    try:
                        await client.post(
                            "/api/ai/v1/nodes/heartbeat",
                            json=envelope.model_dump(mode="json"),
                        )
                    except Exception:  # a lost beat is fine; the next one lands
                        pass
                    await asyncio.sleep(20)

        self.heartbeat = asyncio.create_task(loop())

    async def stop(self) -> None:
        if self.heartbeat is not None:
            self.heartbeat.cancel()
            await asyncio.gather(self.heartbeat, return_exceptions=True)
        if self.server is not None:
            self.server.should_exit = True
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)


@pytest_asyncio.fixture
async def stall_app():
    seed = await _seed()
    worker_port = _port()
    env = await _boot(
        seed,
        count=2,
        pool_size=4,
        idle_seconds=60.0,
        overrides={
            # The knob under test. Two seconds keeps a 100-run batch bounded.
            "TCDN_AI_GATEWAY_CLIENT_DRAIN_TIMEOUT_SECONDS": str(DRAIN_TIMEOUT),
            # Room for the 15 MiB completion, and a measurement window long
            # enough that the abandon write always beats the settlement.
            "TCDN_AI_GATEWAY_OUTPUT_BYTES_PER_TOKEN": "4096",
            "TCDN_AI_GATEWAY_OUTPUT_CAP_BYTES": str(32 * 1024 * 1024),
            "TCDN_AI_GATEWAY_MEASUREMENT_WAIT_SECONDS": "10",
            # A small per-account cap: three stalled readers must hit it while a
            # different account is unaffected.
            "TCDN_AI_MAX_CONCURRENT_JOBS_PER_KEY": "2",
        },
    )
    env.worker_port = worker_port
    try:
        yield env
    finally:
        await _teardown(seed, env.clients, env.procs)


async def _push_worker(env, backend):
    """Register a node and point it at a real worker app on loopback."""
    worker_info = await _register(env, backend=backend)
    node_id = worker_info.identity.node_id
    endpoint = f"http://127.0.0.1:{env.worker_port}"
    async with env.pool.acquire() as conn:
        # The seeded node has no worker behind it; only the push node may be
        # selected, or placement can hand the job to a node nothing serves.
        await conn.execute("DELETE FROM ai_nodes WHERE node_id = $1", env.node.node_id)
        await conn.execute(
            """UPDATE ai_nodes
               SET transport = 'push', endpoint = $2, last_heartbeat = $3,
                   healthy = TRUE
               WHERE node_id = $1""",
            node_id,
            endpoint,
            int(time.time()),
        )
    app = _WorkerApp(worker_info.agent, env.worker_port)
    await app.start()
    await app.start_heartbeat(f"http://127.0.0.1:{env.ports[0]}")
    return worker_info, app


def _stalled_stream_request(env, port: int, api_key: str, model: str):
    """Send a streaming completion and stop reading after the headers.

    ``SO_RCVBUF`` is set small *before* connect, so the advertised window stays
    tiny and the server's writes fill.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    sock.settimeout(20)
    sock.connect(("127.0.0.1", port))
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "stall me"}],
            "max_tokens": 4096,
            "stream": True,
        }
    ).encode()
    head = (
        f"POST /v1/chat/completions HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer {api_key}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode()
    sock.sendall(head + body)
    received = b""
    try:
        while b"\r\n\r\n" not in received:
            chunk = sock.recv(2048)
            if not chunk:
                sock.close()
                raise AssertionError("server closed before sending response headers")
            received += chunk
    except OSError:
        sock.close()
        tails = [
            f"--- {port} ---\n"
            + Path(proc.log_path).read_text(errors="replace")[-2000:]
            for proc in env.procs
            if getattr(proc, "log_path", None)
        ]
        raise AssertionError("no response headers (timeout)\n" + "\n".join(tails))
    head_bytes, _, tail = received.partition(b"\r\n\r\n")
    header_block = head_bytes.decode("latin-1")
    lines = header_block.split("\r\n")
    if not lines[0].startswith("HTTP/1.1 200"):
        # Read the error body: a stable code is the whole diagnosis.
        detail = tail
        try:
            sock.settimeout(2)
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                detail += chunk
        except OSError:
            pass
        sock.close()
        raise AssertionError(f"{lines[0]}: {detail.decode('utf-8', 'replace')[:500]}")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return sock, headers, len(tail)


def _wait_eof(sock: socket.socket, timeout: float) -> tuple[float, int]:
    """Read until the server closes; return how long it took and how many bytes.

    Called only *after* the drain timeout has expired, so the bytes still in the
    client's kernel buffer are the tail of the abandoned body. A server that
    never abandoned the stream would keep the connection open and this would
    time out.
    """
    sock.settimeout(timeout)
    started = time.monotonic()
    total = 0
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return time.monotonic() - started, total
        total += len(chunk)


async def _measurement(env, job_id: str):
    async with env.pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT body FROM ai_receipts
               WHERE kind = 'gateway' AND job_id = $1""",
            job_id,
        )
    if row is None:
        return None
    body = row["body"]
    return json.loads(body) if isinstance(body, str) else body


async def _wait_measurement(env, job_id: str, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        measurement = await _measurement(env, job_id)
        if measurement is not None:
            return measurement
        await asyncio.sleep(0.1)
    raise AssertionError(f"no gateway measurement for stalled job {job_id}")


async def _wait_terminal(env, job_id: str, timeout: float = 40.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with env.pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT j.status, j.output_tokens, j.total_micro,
                          COALESCE(h.status, 'none') AS hold_status
                   FROM ai_jobs j
                   LEFT JOIN ai_holds h ON h.job_id = j.job_id
                   WHERE j.job_id = $1""",
                job_id,
            )
        if row is not None and row["status"] in ("settled", "failed", "expired"):
            return row
        await asyncio.sleep(0.1)
    raise AssertionError(f"stalled job {job_id} never reached a terminal state")


async def _ledger(env) -> None:
    """Paste ledger_invariants.py for this test's own database; fail on a break."""
    result = await asyncio.create_subprocess_exec(
        sys.executable,
        "scripts/ledger_invariants.py",
        "--database-url",
        DSN or "",
        cwd=BACKEND,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    output, _ = await result.communicate()
    text = output.decode("utf-8", errors="replace").strip()
    print(f"\nledger_invariants.py after the stalled-reader batch:\n{text}")
    assert result.returncode == 0, text


async def test_a_client_that_stops_reading_is_measured_and_released(stall_app, capsys):
    env = stall_app
    backend = FloodBackend()
    _worker_info, app = await _push_worker(env, backend)
    stalls = 0
    job_ids: list[str] = []
    try:
        for index in range(REPEATS):
            port = env.ports[index % len(env.ports)]
            # A thread, not the loop: the blocking socket read must not starve
            # the worker app that has to deliver the first frame.
            sock, headers, buffered = await asyncio.to_thread(
                _stalled_stream_request, env, port, env.api_key, env.model
            )
            job_id = headers.get("x-tcdn-job-id")
            assert job_id, headers
            stalls += 1
            job_ids.append(job_id)
            try:
                # The client is not reading from here on. The server must still
                # write its own count of what it delivered.
                measurement = await _wait_measurement(env, job_id)
                assert measurement["token_frames"] > 0, measurement
                assert measurement["completion_tokens"] >= measurement["token_frames"]
                # And it must let go of the connection: uvicorn closes the
                # transport when the response ends, so the client sees EOF.
                await asyncio.sleep(DRAIN_TIMEOUT + 0.5)
                elapsed, tail = await asyncio.wait_for(
                    asyncio.to_thread(_wait_eof, sock, 10.0), timeout=15
                )
                received = buffered + tail
                assert elapsed < 10.0
                # Proof the client really stopped the server mid-stream: the
                # abandoned body is a fraction of the full completion.
                assert received < FULL_BODY // 2, (received, FULL_BODY)
                # The upstream worker stream is closed too: the gateway's
                # abandon path closes the generator it was reading from.
                await asyncio.wait_for(backend.released.wait(), timeout=10)
                row = await _wait_terminal(env, job_id)
                if row["status"] == "settled":
                    # R9: min(receipt, delivered). The gateway's own count can
                    # never be exceeded by the bill.
                    assert row["output_tokens"] <= measurement["completion_tokens"]
                assert row["hold_status"] != "open", row
                print(
                    f"run {index + 1} on port {port}: job {job_id}, "
                    f"delivered {measurement['token_frames']} frames / "
                    f"{measurement['completion_tokens']} tokens, "
                    f"client saw {received}/{FULL_BODY} B, EOF after {elapsed:.2f}s, "
                    f"job {row['status']} hold {row['hold_status']}"
                )
            finally:
                sock.close()
        # Let in-flight background writes land before reading the ledger.
        await asyncio.sleep(1.0)
    finally:
        await app.stop()

    print(
        f"\nstalled readers: {stalls} across {len(env.ports)} replicas, "
        f"drain timeout {DRAIN_TIMEOUT}s, {TOKENS} x {TOKEN_BYTES} B per stream "
        f"({FULL_BODY} B total)"
    )
    with capsys.disabled():
        print(f"worker app requests released: {backend.released.is_set()}")

    async with env.pool.acquire() as conn:
        holds = await conn.fetchval(
            """SELECT count(*) FROM ai_holds
               WHERE status = 'open' AND job_id = ANY($1::text[])""",
            job_ids,
        )
    print(f"open holds after the batch: {holds} (of {len(job_ids)} stalled jobs)")
    assert holds == 0
    await _ledger(env)


async def test_stalled_readers_cannot_starve_another_account(stall_app):
    """The existing per-account cap bounds the stallers; another account sails on.

    Two stalled readers from account A reach A's in-flight cap, so a third job
    from A is refused with the stable ``too_many_concurrent_jobs`` code instead
    of being queued forever. Account B's completion is served while both stalled
    sockets are still open and unread.
    """
    env = stall_app
    # Small tokens for the honest neighbour: this request asks for 16. The two
    # stalled readers keep the big flood above.
    backend = FloodBackend()
    _worker_info, app = await _push_worker(env, backend)

    # A second, independent customer.
    other = str(uuid.uuid4())
    async with env.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'x')",
            uuid.UUID(other),
            f"other-{other}@example.test",
        )
    other_key = await env.coordinator.provision_api_key(
        other, scopes=("inference", "worker")
    )
    await env.coordinator.store.credit(
        other,
        100_000_000,
        source="stalled-reader:test",
        idempotency_key=f"seed-other-{other}",
        kind="credit_purchase",
    )

    sockets = []
    try:
        for index in range(2):
            sock, headers, _buffered = await asyncio.to_thread(
                _stalled_stream_request,
                env,
                env.ports[index % len(env.ports)],
                env.api_key,
                env.model,
            )
            sockets.append(sock)
            assert headers.get("x-tcdn-job-id")

        # A third job from the stalled account: bounded, not queued.
        refused = await env.a.post(
            "/v1/chat/completions",
            json={
                "model": env.model,
                "messages": [{"role": "user", "content": "third"}],
                "max_tokens": 16,
            },
            headers={"Authorization": f"Bearer {env.api_key}"},
            timeout=30,
        )
        assert refused.status_code == 429, refused.text
        assert refused.json()["error"]["code"] == "too_many_concurrent_jobs"

        # Another account is untouched by the two stalls.
        served = await env.b.post(
            "/v1/chat/completions",
            json={
                "model": env.model,
                "messages": [{"role": "user", "content": "honest neighbour"}],
                "max_tokens": 16,
            },
            headers={"Authorization": f"Bearer {other_key}"},
            timeout=60,
        )
        assert served.status_code == 200, served.text
        assert served.json()["choices"][0]["message"]["content"]

        print(
            f"\nstalled sockets open: {len(sockets)}; "
            f"third job from the stalled account: {refused.status_code} "
            f"{refused.json()['error']['code']}; other account: {served.status_code}"
        )
    finally:
        for sock in sockets:
            sock.close()
        await app.stop()
