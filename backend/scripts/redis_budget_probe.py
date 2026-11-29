"""C6b/A6: prove the Redis budget at production's real cap.

The formula is only worth something if the server enforces the same number.
This probe runs Redis with ``--maxclients`` set to the plan's cap, starts N
processes that each build every pool the coordinator builds, fills every park
slot, and exercises the paths that share the connection budget: park, claim,
frames (upload + poll), ticket replay, attestation nonces and the rate limiter.
Then it reads ``CLIENT LIST`` and fails if any pool had to raise.

    .venv/bin/python scripts/redis_budget_probe.py --park-pool-size 7
    .venv/bin/python scripts/redis_budget_probe.py --park-pool-size 7 --processes 2

The container is started and removed by this script; it never touches the dev
Redis. Output is a single JSON document plus a one-line summary.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

CONTAINER = "tcdn-budget-redis"
PORT = 6391
REDIS_URL = f"redis://127.0.0.1:{PORT}/0"


def _start_redis(maxclients: int) -> None:
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "--name",
            CONTAINER,
            "-p",
            f"127.0.0.1:{PORT}:6379",
            "redis:7.4.2-alpine",
            "redis-server",
            "--maxclients",
            str(maxclients),
            "--save",
            "",
        ],
        check=True,
        capture_output=True,
    )


def _stop_redis() -> None:
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)


def _settings(park_pool: int):
    from app.ai.config import AISettings

    return AISettings(
        environment="development",
        api_key_pepper="budget-probe-pepper",
        pull_transport_enabled=True,
        redis_url=REDIS_URL,
        pull_park_pool_size=park_pool,
        redis_max_connections=50,
    )


async def _child(park_pool: int, label: str) -> dict[str, Any]:
    """One coordinator process's worth of pools and traffic."""
    from redis.asyncio import BlockingConnectionPool, Redis

    from app.ai.keyring import KeyRing
    from app.ai.pull import PullStore
    from app.ai.pull_frames import PullFrameStream
    from app.ai.ratelimit import RedisRateLimiter
    from app.ai.redis_cache import RedisNonceStore, RedisReplayCache
    from app.ai.tickets import TicketService

    settings = _settings(park_pool)
    pid = os.getpid()
    out: dict[str, Any] = {"label": label, "pid": pid, "steps": {}}

    app_pool = BlockingConnectionPool.from_url(
        REDIS_URL,
        max_connections=settings.redis_app_pool_size,
        timeout=2.0,
        decode_responses=True,
        client_name=f"app-cdn:{pid}",
    )
    app = Redis(connection_pool=app_pool)
    # The CDN client and the AI client are separate processes in production;
    # here one process holds both, which exercises the cap harder.
    store = PullStore.from_url(REDIS_URL, settings)
    frames = PullFrameStream(store.frames, settings)
    replay = RedisReplayCache(app)
    nonces = RedisNonceStore(app)
    limiter = RedisRateLimiter(app, max_per_window=100_000, window_seconds=60)
    tickets = TicketService.from_redis(
        KeyRing.generate(label),
        app,
        ttl_seconds=settings.ticket_ttl_seconds,
        skew_seconds=settings.ticket_skew_seconds,
        clock=lambda: int(time.time()),
    )

    parks: list[asyncio.Task[Any]] = []
    try:
        # Every park slot, held for the whole probe. ``try_acquire_park`` is
        # what the route calls before it starts a park; ``open_park`` alone
        # does not consume a budget slot.
        for index in range(park_pool):
            assert store.try_acquire_park(), "park budget refused a slot it had"
            parks.append(
                asyncio.create_task(store.open_park(f"node_{label}_{index}", 8))
            )
        for _ in range(200):
            if store.active_parks == park_pool and store.pool_in_use == park_pool:
                break
            await asyncio.sleep(0.02)
        out["steps"]["parks_held"] = store.pool_in_use

        # One park above capacity must be refused as pull_capacity (the route
        # turns try_acquire_park's False into that code) — never a pool error.
        refused = not store.try_acquire_park()
        if not refused:
            store.release_park()
        out["steps"]["park_above_capacity_refused"] = refused

        # The shared pool: park keys, claims, strikes.
        node = f"node_{label}_0"
        park = await store.current_park(node)
        out["steps"]["park_key_readable"] = park is not None
        pushed = await store.push(park, f"job_probe_{label}", {"sealed": "x"}, "claim")
        out["steps"]["claim_push"] = bool(pushed)

        # Frames: upload then poll, with every park connection still held.
        job_key = f"job_probe_{label}_{secrets.token_hex(4)}"
        await frames.append(job_key, b"sealed-frame")
        entries = await frames.read(job_key, "0-0")
        out["steps"]["frames_roundtrip"] = len(entries) == 1
        await frames.delete(job_key)

        # Ticket replay, attestation nonce, rate limiter: the paths whose
        # starvation is the reason the budget exists.
        out["steps"]["ticket_first_claim"] = replay.claim(
            f"jti-{secrets.token_hex(8)}", int(time.time()) + 60
        )
        nonce = nonces.issue("node_probe")
        nonces.consume(nonce, "node_probe")
        out["steps"]["nonce_consumed"] = True
        limit = await limiter.allow("probe-key")
        out["steps"]["rate_limit_allowed"] = bool(limit.allowed)
        out["steps"]["ticket_service"] = tickets is not None
        return out
    finally:
        for task in parks:
            task.cancel()
        await asyncio.gather(*parks, return_exceptions=True)
        await store.redis.aclose()
        await store.shared.aclose()
        await store.frames.aclose()
        await app.aclose()


async def _sample(maxclients: int) -> dict[str, Any]:
    """Peak CLIENT LIST total and per role while the children run."""
    from redis.asyncio import Redis

    client = Redis.from_url(
        REDIS_URL, decode_responses=True, client_name="budget-probe-sampler"
    )
    peak_total = 0
    peak_roles: dict[str, int] = {}
    rejects = 0
    refused = 0
    try:
        info = await client.info("stats")
        refused = int(info.get("rejected_connections", 0))
        for _ in range(120):
            try:
                total = int((await client.info("clients"))["connected_clients"])
            except Exception:
                rejects += 1
                await asyncio.sleep(0.1)
                continue
            peak_total = max(peak_total, total)
            roles: dict[str, int] = {}
            for entry in await client.client_list():
                role = str(entry.get("name") or "unnamed").split(":")[0]
                roles[role] = roles.get(role, 0) + 1
            for role, count in roles.items():
                peak_roles[role] = max(peak_roles.get(role, 0), count)
            stats = await client.info("stats")
            refused = int(stats.get("rejected_connections", 0))
            await asyncio.sleep(0.1)
    finally:
        await client.aclose()
    return {
        "maxclients": maxclients,
        "peak_total": peak_total,
        "peak_roles": peak_roles,
        "rejected_connections": refused,
        "sampler_errors": rejects,
    }


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    _start_redis(args.maxclients)
    try:
        for _ in range(100):
            try:
                from redis.asyncio import Redis

                probe = Redis.from_url(REDIS_URL, socket_connect_timeout=0.3)
                await probe.ping()
                await probe.aclose()
                break
            except Exception:
                await asyncio.sleep(0.1)
        sampler = asyncio.create_task(_sample(args.maxclients))
        if args.processes == 1:
            children = [
                asyncio.create_task(_child(args.park_pool_size, f"p{index}"))
                for index in range(1)
            ]
            results: list[Any] = await asyncio.gather(*children, return_exceptions=True)
        else:
            # Real OS processes: one pool set each, exactly as uvicorn workers.
            procs = [
                await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--child",
                    "--park-pool-size",
                    str(args.park_pool_size),
                    "--label",
                    f"p{index}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                for index in range(args.processes)
            ]
            results = []
            for proc in procs:
                stdout, stderr = await proc.communicate()
                try:
                    results.append(json.loads(stdout.decode("utf-8")))
                except ValueError:
                    results.append(
                        {
                            "error": (
                                f"child exited {proc.returncode}: "
                                f"{stderr.decode('utf-8')[-300:]}"
                            )
                        }
                    )
        await asyncio.sleep(0.5)
        sample = await sampler
        report: dict[str, Any] = {
            "processes": args.processes,
            "park_pool_size": args.park_pool_size,
            "children": [
                result if isinstance(result, dict) else {"error": repr(result)}
                for result in results
            ],
            "clients": sample,
        }
        failures = [child for child in report["children"] if "error" in child]
        steps_ok = all(
            all(
                value is True
                for value in child.get("steps", {}).values()
                if isinstance(value, bool)
            )
            and child.get("steps", {}).get("parks_held") == args.park_pool_size
            for child in report["children"]
            if "error" not in child
        )
        report["ok"] = (
            not failures
            and steps_ok
            and sample["peak_total"] <= args.maxclients
            and sample["rejected_connections"] == 0
        )
        return report
    finally:
        _stop_redis()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--park-pool-size", type=int, default=7)
    parser.add_argument("--processes", type=int, default=1)
    parser.add_argument("--maxclients", type=int, default=50)
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--label", default="p0")
    args = parser.parse_args(argv)
    if args.child:
        result = asyncio.run(_child(args.park_pool_size, args.label))
        print(json.dumps(result))
        return 0
    report = asyncio.run(_run(args))
    print(json.dumps(report, indent=1))
    clients = report["clients"]
    print(
        f"budget probe: {report['processes']} process(es), cap {clients['maxclients']}, "
        f"peak {clients['peak_total']}, rejected {clients['rejected_connections']}, "
        f"roles {clients['peak_roles']}, ok={report['ok']}"
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
