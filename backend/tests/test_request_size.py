"""Request bodies are capped by counting bytes, not by trusting a header.

The previous middleware only compared the declared ``Content-Length`` against a
single 2GB ceiling. A chunked request carries no such header, and any client can
declare a small length and then send more — so the limit was advisory exactly
where it mattered.

These tests drive the real middleware through the app: a large body must come
back 413 whether it declares its size or streams without one.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

MB = 1024 * 1024


def _too_large(resp) -> bool:
    return resp.status_code == 413 and resp.json()["detail"] == "Request too large"


class TestDeclaredSize:
    def test_a_json_body_over_one_mib_is_rejected(self, client):
        resp = client.post(
            "/auth/login",
            json={"email": "a@b.c", "password": "x" * (2 * MB)},
        )
        assert _too_large(resp)

    def test_a_body_under_the_limit_reaches_the_route(self, client):
        resp = client.post("/auth/login", json={"email": "a@b.c", "password": "short"})
        assert resp.status_code != 413

    def test_a_lying_content_length_is_still_caught(self, client):
        """Declare 10 bytes, send 2 MiB. The header is not the authority."""

        def body():
            yield b"x" * (2 * MB)

        resp = client.post(
            "/auth/login",
            content=body(),
            headers={"content-type": "application/json", "content-length": "10"},
        )
        assert resp.status_code == 413


class TestChunkedBody:
    def test_a_chunked_body_with_no_content_length_is_capped(self, client):
        """The case the old middleware could not see at all."""

        def body():
            for _ in range(4):
                yield b"x" * (512 * 1024)

        resp = client.post(
            "/auth/login",
            content=body(),
            headers={"content-type": "application/json"},
        )
        assert _too_large(resp)


class TestPerRouteCaps:
    def test_the_chunk_upload_route_allows_more_than_the_json_default(self, client, auth_headers, mock_conn):
        """A 2 MiB chunk must not be a 413 on the chunk route (it is 8 MiB there),
        even though it would be rejected on a JSON route."""
        mock_conn.fetchrow.return_value = None
        resp = client.post(
            "/upload/chunk/00000000-0000-4000-8000-000000000000/0",
            content=b"x" * (2 * MB),
            headers=auth_headers,
        )
        assert resp.status_code != 413

    def test_a_webhook_body_at_two_mib_is_rejected(self, client):
        resp = client.post(
            "/billing/webhook",
            content=b"x" * (2 * MB),
            headers={"x-paystack-signature": "whatever"},
        )
        assert _too_large(resp)

    def test_a_gateway_body_keeps_the_openai_error_envelope(self):
        """The cap is outermost, so it answers before any AI route runs — but
        the TCDN-AI surface promises OpenAI-shaped errors, and its SDKs branch
        on ``error.code``. A generic ``{"detail": ...}`` there breaks them.

        Driven through a minimal app so this holds with the AI flag off, which
        is the shipped default (the full gateway route is covered by
        ``test_ai_api.py::test_body_size_limit`` in the flag-on job).
        """
        from app.main import MaxBodySizeMiddleware

        inner = FastAPI()

        @inner.post("/api/ai/v1/placements")
        async def _echo(request: Request):
            return {"read": len(await request.body())}

        guarded = TestClient(MaxBodySizeMiddleware(inner))
        resp = guarded.post(
            "/api/ai/v1/placements",
            content=b"x" * (2 * MB),
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == "body_too_large"
        assert resp.headers["x-content-type-options"] == "nosniff"

    def test_the_multipart_upload_route_keeps_its_generous_ceiling(self, client, auth_headers, mock_conn):
        """The direct upload is the product; its cap stays at the old 2GB, so a
        request that would be a 413 elsewhere must get past the middleware."""
        mock_conn.fetchrow.return_value = None
        resp = client.post(
            "/upload",
            content=b"x" * (3 * MB),
            headers={**auth_headers, "content-type": "application/octet-stream"},
        )
        assert resp.status_code != 413
