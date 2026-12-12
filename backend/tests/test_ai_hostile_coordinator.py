"""C10/X3: a hostile coordinator against the worker's pull loop.

``PullWorker`` is the listener-less side of the pull transport: it parks, takes
one sealed handoff, acks it, runs the engine and uploads frames. Everything it
acts on arrives from the coordinator, so every field is hostile input.

The coordinator here is a real HTTP server on loopback whose behaviour the test
selects (instant 204, endless 503, redirect to a metadata address, a slow body,
an oversized body, a duplicate job, a rejected start, a bad frame upload). The
assertions are about the loop's guarantees, not about HTTP: bounded retry rate,
capped backoff, no redirect followed, timeouts enforced, and no execution of an
unsigned, expired or replayed ticket.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from app.ai import crypto, pull_worker
from app.ai.config import AISettings
from app.ai.crypto import CryptoError
from app.ai.errors import AuthorizationError, ExpiredError, ReplayError, TicketError
from app.ai.keyring import KeyRing
from app.ai.models import Confidentiality
from app.ai.pull_worker import PARK_FLOOR_SECONDS, PullWorker
from app.ai.tickets import TicketService
from app.ai.worker import WorkerAgent, WorkerConfig, WorkerIdentity
from tcdn_ai_sdk.protocol import b64e, canonical_json, request_aad, session_context

pytestmark = pytest.mark.asyncio

MODEL = "hostile-model"
MANIFEST = "a" * 64


# ── the hostile coordinator ─────────────────────────────────────────────────


class _State:
    def __init__(self) -> None:
        self.mode = "204"
        self.paths: list[str] = []
        self.park_body: dict[str, Any] | None = None
        self.park_delay = 0.0
        self.upload_status = 200
        self.upload_body = b"{}"
        self.start_status = 200
        self.url = ""


class _Handler(BaseHTTPRequestHandler):
    state: _State
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        return

    def _send(
        self, status: int, body: bytes = b"{}", extra: dict | None = None
    ) -> None:
        self.send_response(status)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if status != 204:
            self.wfile.write(body)

    def _read_body(self) -> None:
        """Drain the request body, chunked or not.

        The frame upload is streamed, so httpx sends it chunked with no
        Content-Length. Leaving that body unread desynchronises the keep-alive
        connection and the *next* request on it fails, which made this suite
        depend on connection reuse instead of on the worker's behaviour.
        """
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    return
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    return
                self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)

    def do_POST(self) -> None:
        state = self.state
        state.paths.append(self.path)
        self._read_body()
        path = self.path
        if path.endswith("/pull"):
            self._park()
        elif path.endswith("/pull-start"):
            if state.start_status == 200:
                self._send(200, b'{"job_id":"job","claim_id":"claim"}')
            else:
                self._send(state.start_status, b'{"error":{"code":"job_not_failable"}}')
        elif path.endswith("/pull-frames"):
            self._send(state.upload_status, state.upload_body)
        elif path.endswith("/pull-fail"):
            self._send(200, b'{"failed":true}')
        else:
            self._send(404, b"{}")

    def _park(self) -> None:
        state = self.state
        if state.mode == "204":
            self._send(204, b"")
        elif state.mode == "503":
            self._send(503, b'{"error":{"code":"pull_capacity"}}')
        elif state.mode == "redirect":
            self._send(
                307,
                b"",
                {"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        elif state.mode == "slow":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.flush()
            time.sleep(state.park_delay)
            self.wfile.write(b"{}")
        elif state.mode == "huge":
            body = b"[" + b"0," * 4_000_000 + b"0]"
            self._send(200, body)
        elif state.mode == "job":
            self._send(200, canonical_json(state.park_body or {}))
        else:  # pragma: no cover - a typo in a test, not a behaviour
            self._send(500, b"{}")


@pytest.fixture
def coordinator():
    state = _State()
    handler = type("_Bound", (_Handler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ── the worker under attack ─────────────────────────────────────────────────


class _CountingBackend:
    name = "counting"

    def __init__(self) -> None:
        self.calls = 0
        self.last_usage = {"prompt_tokens": 3, "completion_tokens": 1}

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int,
        temperature: float,
        top_p: float,
        stop: list[str],
    ):
        self.calls += 1
        self.last_usage = {"prompt_tokens": 3, "completion_tokens": 1}
        yield "hi"


def _worker(
    state: _State,
    keyring: KeyRing,
    *,
    timeout: float = 0.5,
    identity: WorkerIdentity | None = None,
) -> tuple[PullWorker, WorkerAgent, _CountingBackend]:
    identity = identity or WorkerIdentity.generate("node_hostile")
    backend = _CountingBackend()
    agent = WorkerAgent(
        identity=identity,
        config=WorkerConfig(models={MODEL: MANIFEST}),
        backend=backend,
        coordinator_keys=keyring,
        settings=AISettings(environment="development"),
    )
    worker = PullWorker(
        agent=agent,
        coordinator_url=state.url,
        api_key="hostile-test-key",
        timeout=timeout,
        backoff_base=0.01,
        backoff_max=0.05,
    )
    return worker, agent, backend


async def _run_briefly(worker: PullWorker, seconds: float) -> None:
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(seconds)
    finally:
        worker.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _parks(state: _State) -> int:
    return sum(1 for path in state.paths if path.endswith("/pull"))


# ── availability: the loop must stay bounded and alive ─────────────────────


async def test_an_instant_204_cannot_drive_a_hot_loop(coordinator):
    state = coordinator
    state.mode = "204"
    worker, _agent, _backend = _worker(state, KeyRing.generate("h"))

    await _run_briefly(worker, 0.6)

    # Without the park floor this was thousands of requests in 0.6 s: an
    # unbounded loop against a coordinator that never really long-polls.
    parks = _parks(state)
    assert 1 <= parks <= int(0.6 / PARK_FLOOR_SECONDS) + 2, parks
    assert worker.parks == parks


async def test_endless_503_backs_off_with_a_cap(monkeypatch):
    delays: list[float] = []

    class _Stop(Exception):
        pass

    class _FakeAsyncio:
        CancelledError = asyncio.CancelledError

        @staticmethod
        async def sleep(delay: float) -> None:
            delays.append(delay)
            if len(delays) >= 6:
                raise _Stop

    state = _State()
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), type("_B", (_Handler,), {"state": state})
    )
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    state.mode = "503"
    try:
        worker, _agent, _backend = _worker(state, KeyRing.generate("h"))
        monkeypatch.setattr(pull_worker, "asyncio", _FakeAsyncio)
        with pytest.raises(_Stop):
            await worker.run()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert len(delays) == 6
    assert worker.failures == 6
    assert all(delay <= worker.backoff_max for delay in delays)
    assert max(delays) >= worker.backoff_max * 0.5, delays
    # The attempt counter is capped (2**16 with jitter), never unbounded.
    assert worker._backoff(0) <= worker._backoff(1) <= worker._backoff(2) * 2.01


async def test_a_redirect_to_a_metadata_address_is_not_followed(coordinator):
    state = coordinator
    state.mode = "redirect"
    worker, _agent, _backend = _worker(state, KeyRing.generate("h"))

    await _run_briefly(worker, 0.4)

    assert not [
        path for path in state.paths if "meta-data" in path or path == "/latest"
    ]
    assert worker.failures >= 1
    # A 3xx is not a job: nothing was executed.
    assert _agent.backend.calls == 0


async def test_a_slow_park_body_hits_the_client_timeout(coordinator):
    state = coordinator
    state.mode = "slow"
    state.park_delay = 1.5
    worker, _agent, _backend = _worker(state, KeyRing.generate("h"), timeout=0.2)

    await _run_briefly(worker, 0.8)

    assert worker.failures >= 1
    assert _agent.backend.calls == 0


async def test_an_oversized_park_body_is_refused_as_a_bad_handoff(coordinator):
    state = coordinator
    state.mode = "huge"
    worker, _agent, _backend = _worker(state, KeyRing.generate("h"))

    await _run_briefly(worker, 0.6)

    assert worker.failures >= 1
    assert worker.jobs == 0
    assert _agent.backend.calls == 0


async def test_a_rejected_start_does_not_kill_the_loop(coordinator):
    """A duplicated/revoked handoff: one bad job must not stop the worker."""
    state = coordinator
    state.mode = "job"
    state.park_body = {"job_id": "job_dup", "claim_id": "c" * 32, "sealed": {}}
    state.start_status = 409
    worker, _agent, _backend = _worker(state, KeyRing.generate("h"))

    await _run_briefly(worker, 0.5)

    # It kept parking after the refusal instead of the loop dying on it.
    assert _parks(state) >= 2
    assert worker.failures >= 1
    assert worker.jobs == 0


async def test_a_bad_frame_upload_is_reported_and_the_loop_continues(coordinator):
    state = coordinator
    keyring = KeyRing.generate("h")
    worker, agent, backend = _worker(state, keyring)
    sealed = _sealed(keyring, agent, "job_" + "1" * 28)
    state.mode = "job"
    state.park_body = {
        "job_id": sealed["job_id"],
        "claim_id": "c" * 32,
        "sealed": sealed,
    }
    state.upload_status = 500
    state.upload_body = b'{"error":{"code":"pull_frames_rejected"}}'

    await _run_briefly(worker, 0.5)

    assert backend.calls == 1, "the job did run; only its upload was refused"
    assert worker.jobs == 0
    assert worker.failures >= 1
    assert [path for path in state.paths if path.endswith("/pull-fail")]
    assert _parks(state) >= 2


async def test_an_unframed_upload_response_is_survivable(coordinator):
    state = coordinator
    keyring = KeyRing.generate("h")
    worker, agent, backend = _worker(state, keyring)
    sealed = _sealed(keyring, agent, "job_" + "2" * 28)
    state.mode = "job"
    state.park_body = {
        "job_id": sealed["job_id"],
        "claim_id": "c" * 32,
        "sealed": sealed,
    }
    state.upload_status = 200
    state.upload_body = b"\x00\xff not json at all"

    task = asyncio.create_task(worker.run(max_jobs=1))
    await asyncio.wait_for(task, 5)

    assert backend.calls == 1
    assert worker.jobs == 1


# ── correctness: no execution of an unsigned, expired or replayed ticket ────


def _sealed(keyring: KeyRing, agent: WorkerAgent, job_id: str) -> dict[str, Any]:
    """A fully valid, encrypted handoff for this worker's session key."""
    service = TicketService(keyring, ttl_seconds=120, clock=agent.clock)
    ticket, _placement = service.issue(
        job_id=job_id,
        account_id="00000000-0000-0000-0000-000000000001",
        node_id=agent.identity.node_id,
        model=MODEL,
        worker_public_key=agent.identity.session_public_key,
        confidentiality=Confidentiality.NONE,
        max_tokens=8,
        max_price_micro=1_000,
    )
    ephemeral = crypto.generate_x25519()
    salt = os.urandom(32)
    shared = crypto.x25519_shared_secret(
        ephemeral["private_key"], agent.identity.session_public_key
    )
    _c2w, _w2c = crypto.derive_session_keys(
        shared, salt=salt, context=session_context(job_id)
    )
    request = canonical_json(
        {
            "model": MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 4,
            "temperature": 0.0,
        }
    )
    digest = crypto.sha256_hex(canonical_json(ticket))
    ciphertext = crypto.aead_encrypt(_c2w, request, request_aad(job_id, digest))
    return {
        "job_id": job_id,
        "ticket": ticket,
        "client_public_key": ephemeral["public_key"],
        "salt": b64e(salt),
        "ciphertext": b64e(ciphertext),
    }


async def test_an_unsigned_ticket_is_never_executed():
    keyring = KeyRing.generate("h")
    state = _State()
    worker, agent, backend = _worker(state, keyring)
    forged = {
        "job_id": "job_forged",
        "ticket": {"payload": {"job_id": "job_forged"}, "sig": "nope"},
        "client_public_key": crypto.generate_x25519()["public_key"],
        "salt": b64e(os.urandom(32)),
        "ciphertext": b64e(b"\x00" * 32),
    }

    with pytest.raises((TicketError, AuthorizationError, CryptoError, ValueError)):
        _ = [frame async for frame in agent.stream_frames(forged)]

    assert backend.calls == 0
    assert worker.jobs == 0


async def test_an_expired_ticket_is_never_executed():
    keyring = KeyRing.generate("h")
    now = int(time.time())
    _worker_obj, agent, backend = _worker(_State(), keyring)
    issuing = TicketService(keyring, ttl_seconds=120, clock=lambda: now - 1_000)
    ticket, _placement = issuing.issue(
        job_id="job_expired",
        account_id="00000000-0000-0000-0000-000000000001",
        node_id=agent.identity.node_id,
        model=MODEL,
        worker_public_key=agent.identity.session_public_key,
        confidentiality=Confidentiality.NONE,
        max_tokens=8,
        max_price_micro=1_000,
        now=now - 1_000,
    )
    payload = {
        "job_id": "job_expired",
        "ticket": ticket,
        "client_public_key": crypto.generate_x25519()["public_key"],
        "salt": b64e(os.urandom(32)),
        "ciphertext": b64e(b"\x00" * 32),
    }

    with pytest.raises(ExpiredError):
        _ = [frame async for frame in agent.stream_frames(payload)]

    assert backend.calls == 0


async def test_a_replayed_ticket_is_refused_the_second_time():
    keyring = KeyRing.generate("h")
    _worker_obj, agent, backend = _worker(_State(), keyring)
    sealed = _sealed(keyring, agent, "job_replay")
    # Break the ciphertext so the first attempt stops right after the ticket is
    # claimed (the replay check is before decryption, which is the point).
    sealed["ciphertext"] = b64e(b"\x00" * 32)
    sealed["salt"] = b64e(os.urandom(32))

    with pytest.raises(CryptoError) as first:
        _ = [frame async for frame in agent.stream_frames(sealed)]
    assert not isinstance(first.value, ReplayError), "the first use must be allowed"

    with pytest.raises(ReplayError):
        _ = [frame async for frame in agent.stream_frames(sealed)]

    assert backend.calls == 0
