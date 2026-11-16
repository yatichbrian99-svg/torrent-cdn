"""
R-04 / V-09: delivery counters are a CLIENT CLAIM, and the data now says so.

`POST /analytics/event` is unauthenticated by design — logged-out embed viewers
have to be able to post it — so `bytes_p2p` / `bytes_origin` are whatever the
browser says. The rate limits bound how fast one host can claim; nothing makes
the claim true.

The fix does not pretend to verify what cannot be verified. It records WHICH rows
are claims (`verified = false`) and publishes that basis in the aggregate, so a
dashboard, an embed page or a future settlement job has a field to check before
treating a number as a measurement. These tests pin that line:
  * a byte-carrying beacon row is stored unverified;
  * a view/leave row (no bytes) stays verified — we did serve the connection;
  * the aggregate states its basis explicitly;
  * the batch path applies the same rule as the inline one.
"""
import json
from uuid import UUID

from app.routes import analytics as analytics_route

FILE_ID = UUID("22222222-2222-4222-8222-222222222222")


def _event(**over):
    body = {"file_id": str(FILE_ID), "event_type": "chunk_downloaded"}
    body.update(over)
    return body


class TestTheFlag:
    def test_a_byte_claim_is_stored_unverified(self, client, mock_conn):
        """Anonymous byte counts are exactly what the finding says they are."""
        mock_conn.fetchrow.return_value = {"id": FILE_ID, "file_size_mb": 100.0}
        # peer_joined is an INLINE event, so the row hits the DB synchronously;
        # a client may still attach a byte claim to it, which is the case that
        # must be stored unverified.
        resp = client.post(
            "/analytics/event",
            json=_event(event_type="peer_joined", bytes_p2p=1024, bytes_origin=0),
        )
        assert resp.status_code == 200, resp.text
        inserts = [
            c for c in mock_conn.execute.call_args_list
            if "INSERT INTO analytics" in str(c.args[0])
        ]
        assert inserts, "no analytics row written"
        assert inserts[-1].args[-1] is False, inserts[-1].args

    def test_a_view_with_no_bytes_stays_verified(self, client, mock_conn):
        """A view is a connection we served; it carries no claim to doubt."""
        mock_conn.fetchrow.return_value = {"id": FILE_ID, "file_size_mb": 100.0}
        resp = client.post("/analytics/event", json=_event(event_type="peer_joined"))
        assert resp.status_code == 200, resp.text
        inserts = [
            c for c in mock_conn.execute.call_args_list
            if "INSERT INTO analytics" in str(c.args[0])
        ]
        assert inserts[-1].args[-1] is True, inserts[-1].args

    def test_the_insert_names_the_column(self, client, mock_conn):
        """Statement-level: a forgotten column would silently default to TRUE."""
        mock_conn.fetchrow.return_value = {"id": FILE_ID, "file_size_mb": 100.0}
        client.post(
            "/analytics/event", json=_event(event_type="peer_joined", bytes_p2p=10)
        )
        sql = str(mock_conn.execute.call_args_list[-1].args[0])
        assert "verified" in sql, sql

    def test_the_batch_path_applies_the_same_rule(self, mock_conn, monkeypatch):
        """The buffer is the hot path for chunk events — the one that matters."""
        import asyncio

        async def _no_redis():
            return None

        monkeypatch.setattr(analytics_route, "get_redis", _no_redis)
        analytics_route._memory_event_buffer.clear()
        analytics_route._memory_event_buffer.append(
            json.dumps(
                {
                    "file_id": str(FILE_ID),
                    "event_type": "chunk_downloaded",
                    "bytes_p2p": 5000,
                    "bytes_origin": 0,
                }
            )
        )
        try:
            written = asyncio.run(analytics_route._drain_analytics_buffer_once())
        finally:
            analytics_route._memory_event_buffer.clear()
        assert written == 1, written
        rows = mock_conn.executemany.call_args.args[1]
        assert rows[0][-1] is False, rows


class TestTheAggregateStatesItsBasis:
    def test_the_payload_says_the_numbers_are_client_reported(self, client, mock_conn):
        mock_conn.fetchrow.side_effect = [
            {"id": FILE_ID},  # visibility-gated existence check
            {
                "total_views": 10,
                "total_leaves": 2,
                "total_p2p": 5_000,
                "total_origin": 5_000,
            },
        ]
        resp = client.get(f"/analytics/public/{FILE_ID}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["bytes_basis"] == "client_reported_unverified"
        # The existing keys survive: this is additive, not a re-scaling.
        assert body["p2p_offload_percent"] == 50.0


class TestMoneyNeverReadsThese:
    """The finding's conditional: 'the moment any settlement consumes bytes_p2p'."""

    def test_no_money_path_reads_analytics_bytes(self):
        """Billing, payouts and the AI ledger must not read these counters.

        A grep-level guard rather than a behavioural one on purpose: the risk is
        a FUTURE line of code joining analytics bytes into a payout or ledger
        calculation, and that is visible in the statements, not in a response.
        """
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1] / "app"
        suspects = ["routes/billing.py", "routes/payouts.py", "ai/ledger.py", "ai/service.py"]
        offenders = []
        for rel in suspects:
            text = (root / rel).read_text(encoding="utf-8")
            for needle in ("bytes_p2p", "bytes_origin", "FROM analytics"):
                if needle in text:
                    offenders.append(f"{rel}: {needle}")
        assert offenders == [], offenders
