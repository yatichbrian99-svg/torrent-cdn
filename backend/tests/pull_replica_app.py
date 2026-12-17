"""Minimal ASGI harness for the two-uvicorn pull-replica lane.

It is deliberately not the full API: the test is about two *processes* sharing
one Postgres and one Redis over real sockets, not about router wiring (that is
covered by ``test_ai_pull_http.py``). Each endpoint calls the same Coordinator
methods the real routes call.
"""

from __future__ import annotations

import os
from typing import Any

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.ai.config import AISettings
from app.ai.errors import AIError
from app.ai.keyring import KeyRing
from app.ai.models import PlacementRequest, PullRequestPayload, SignedEnvelope
from app.ai.pull import PullStore
from app.ai.service import Coordinator
from app.ai.store import PostgresStore

app = FastAPI()
_state: dict[str, Any] = {}


async def get_redis_client():
    from redis.asyncio import Redis

    return Redis.from_url(os.environ["REDIS_URL"], decode_responses=False)


@app.on_event("startup")
async def _startup() -> None:
    settings = AISettings()
    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=8)
    store = PostgresStore(pool, settings)
    keyring = KeyRing.generate(f"replica-{os.getpid()}")
    coordinator = Coordinator(
        store=store,
        keyring=keyring,
        settings=settings,
        # Both of the pull store's pools are built on its own database; it no
        # longer borrows the coordinator's shared client (C5/L2).
        pull_store=PullStore.from_url(
            os.environ.get("TCDN_AI_REDIS_URL") or os.environ["REDIS_URL"], settings
        ),
    )
    _state.update(pool=pool, coordinator=coordinator, settings=settings)


@app.on_event("shutdown")
async def _shutdown() -> None:
    pool = _state.get("pool")
    if pool is not None:
        await pool.close()


@app.exception_handler(AIError)
async def _ai_error(request: Request, exc: AIError) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": exc.code, "message": str(exc)}},
        status_code=getattr(exc, "status_code", 400),
    )


@app.get("/health")
async def _health() -> dict:
    return {"ok": True, "pid": os.getpid()}


async def _auth(api_key: str):
    return await _state["coordinator"].authenticate(api_key)


@app.post("/park")
async def _park(body: dict) -> Response:
    coordinator: Coordinator = _state["coordinator"]
    auth = await _auth(body["api_key"])
    payload, node = await coordinator.authorize_pull(
        auth, SignedEnvelope(**body["envelope"])
    )
    assert isinstance(payload, PullRequestPayload)
    item = await coordinator.pull.open_park(node.node_id, payload.wait_seconds)
    if item is None:
        return Response(status_code=204)
    return JSONResponse(
        {
            "job_id": item["job_id"],
            "claim_id": item.get("claim_id"),
            "sealed": item.get("sealed"),
        }
    )


@app.post("/place")
async def _place(body: dict) -> dict:
    coordinator: Coordinator = _state["coordinator"]
    auth = await _auth(body["api_key"])
    ticket = await coordinator.place(
        auth,
        PlacementRequest(model=body["model"], max_tokens=8, prompt_tokens_estimate=5),
        via_gateway=True,
    )
    return {"job_id": ticket.job_id}


@app.post("/claim")
async def _claim(body: dict) -> dict:
    coordinator: Coordinator = _state["coordinator"]
    claimed = await coordinator.claim_pull_job(
        body["node_id"], body["job_id"], {"ciphertext": "sealed"}
    )
    return {"claimed": claimed}
