"""
R-01: file visibility (private | unlisted | public) and the opaque object key.

Three properties, each with its own failure mode if it regresses:

* a private file and an unknown id are INDISTINGUISHABLE at every public door
  (/files/public, /analytics/public) — same status, same body, same 404 counter,
  so neither endpoint can be used to confirm that someone else's upload exists;
* the only ways into 'unlisted' are the owner's own sharing actions (embed code,
  share link, explicit choice), and revoking the last share link closes the door
  again on every route rather than only for the token's holder;
* uploads get an object key with 160 bits of CSPRNG in it and no owner UUID, so a
  leaked storage URL reveals the object and nothing about who uploaded it.
"""
from unittest.mock import AsyncMock
from uuid import UUID

from app.routes import files as files_route
from app.routes import upload as upload_route

FILE_ID = UUID("22222222-2222-4222-8222-222222222222")
OTHER_ID = UUID("33333333-3333-4333-8333-333333333333")


def _row(**over):
    row = {
        "id": FILE_ID,
        "filename": "clip.mp4",
        "minio_url": "http://minio:9000/bucket/abc123/22222222-2222-4222-8222-222222222222/clip.mp4",
        "torrent_magnet": "magnet:?xt=urn:btih:deadbeef",
        "file_size_mb": 4.2,
        "visibility": "unlisted",
    }
    row.update(over)
    return row


class TestPublicDoorDoesNotConfirmExistence:
    """/files/public/{id}: private and unknown must look the same."""

    URL = "/files/public"

    def test_private_and_unknown_are_identical(self, client, mock_conn):
        """The whole point of the fix: no existence oracle.

        Both requests return the same status AND the same body. A 403 for the
        closed case would confirm the id is real, which is the leak the finding
        is about.
        """
        mock_conn.fetchrow.return_value = None  # the query excludes private rows

        private_looking = client.get(f"{self.URL}/{FILE_ID}")
        unknown = client.get(f"{self.URL}/{OTHER_ID}")

        assert private_looking.status_code == unknown.status_code == 404
        assert private_looking.json() == unknown.json()

    def test_the_door_filters_private_in_the_query(self, client, mock_conn, test_file_id):
        """The row is never loaded, so no code path below can leak its fields.

        Asserting on the SQL rather than on the mock's behaviour is the only way
        this test can fail when someone removes the predicate: a mock returns
        whatever the test tells it to, predicate or no predicate.
        """
        mock_conn.fetchrow.return_value = _row()
        client.get(f"{self.URL}/{test_file_id}")
        sql = str(mock_conn.fetchrow.call_args.args[0])
        assert "visibility <> 'private'" in sql, sql

    def test_unlisted_and_public_are_served(self, client, mock_conn, test_file_id):
        for visibility in ("unlisted", "public"):
            mock_conn.fetchrow.return_value = _row(visibility=visibility)
            resp = client.get(f"{self.URL}/{test_file_id}")
            assert resp.status_code == 200, (visibility, resp.text)
            assert resp.json()["id"] == str(FILE_ID)

    def test_analytics_public_door_hides_private_identically(self, client, mock_conn, test_file_id):
        """/analytics/public is a second door onto the same file — same rule.

        It exposes only counters, which is exactly enough to confirm that an id
        exists and to watch someone else's traffic.
        """
        mock_conn.fetchrow.return_value = None  # the query excludes private rows
        private_looking = client.get(f"/analytics/public/{test_file_id}")
        unknown = client.get(f"/analytics/public/{OTHER_ID}")
        assert private_looking.status_code == unknown.status_code == 404
        assert private_looking.json() == unknown.json()

    def test_analytics_public_door_filters_private_in_the_query(self, client, mock_conn, test_file_id):
        """Statement-level, so removing the predicate actually fails this test."""
        mock_conn.fetchrow.side_effect = [
            _row(visibility="unlisted"),  # the visibility-gated existence check
            {  # the aggregate
                "total_views": 3, "total_leaves": 1,
                "total_p2p": 1024, "total_origin": 1024,
            },
        ]
        assert client.get(f"/analytics/public/{test_file_id}").status_code == 200
        gate_sql = str(mock_conn.fetchrow.call_args_list[0].args[0])
        assert "visibility <> 'private'" in gate_sql, gate_sql


class TestPublicCacheHeadersFollowVisibility:
    """Review F-01: the cache header is where "closed" previously leaked.

    The origin 404s a closed file immediately, but a shared cache holding the
    metadata payload — which carries `minio_url` and the magnet — kept serving it
    for up to 120s, because the header was written when the payload really was
    immutable. Now the response says how long each state may be cached, and the
    closed state may not be cached at all.
    """

    URL = "/files/public"

    def test_a_public_file_keeps_the_long_policy(self, client, mock_conn, test_file_id):
        mock_conn.fetchrow.return_value = _row(visibility="public")
        resp = client.get(f"{self.URL}/{test_file_id}")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == (
            "public, max-age=60, stale-while-revalidate=60"
        )

    def test_an_unlisted_file_gets_one_short_shared_window(self, client, mock_conn, test_file_id):
        """s-maxage=15, and no stale-while-revalidate: one window, not two.

        `max-age=0` keeps browsers re-asking, because a browser cache is not
        purgeable from here at all.
        """
        mock_conn.fetchrow.return_value = _row(visibility="unlisted")
        resp = client.get(f"{self.URL}/{test_file_id}")
        assert resp.headers["cache-control"] == "public, max-age=0, s-maxage=15"
        assert "stale-while-revalidate" not in resp.headers["cache-control"]

    def test_a_cached_payload_is_served_with_its_own_header(
        self, client, mock_conn, test_file_id, mock_redis
    ):
        """The hot path is the cache hit, so the header has to be computed there.

        A cached entry written before this change has no `visibility`; it must
        fall back to the SHORT policy, not the long one.
        """
        import json as _json

        cached_payload = _json.dumps(
            {"id": str(FILE_ID), "filename": "clip.mp4", "minio_url": "http://x/b/c",
             "magnet_link": "magnet:?xt=urn:btih:aa", "file_size_mb": 4.2}
        )

        async def _get(key, *a, **k):
            # The rate-limit counter and the payload share one Redis handle.
            return None if key.startswith("public_file_rate") else cached_payload

        mock_redis.get.side_effect = _get
        resp = client.get(f"{self.URL}/{test_file_id}")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "public, max-age=0, s-maxage=15"

    def test_the_closed_door_is_not_cacheable(self, client, mock_conn, test_file_id):
        """A 404 for a closed (or unknown) file must not be stored by a cache:
        the same url can become valid again when the owner shares it, and a
        cached 404 would outlive that."""
        mock_conn.fetchrow.return_value = None
        resp = client.get(f"{self.URL}/{test_file_id}")
        assert resp.status_code == 404
        assert resp.headers["cache-control"] == "no-store"


class TestVisibilityIsTheOwnersChoice:
    URL = f"/files/{FILE_ID}/visibility"

    def test_owner_can_close_and_open_a_file(self, client, auth_headers, mock_conn):
        mock_conn.execute.return_value = "UPDATE 1"
        resp = client.patch(self.URL, headers=auth_headers, json={"visibility": "unlisted"})
        assert resp.status_code == 200
        assert resp.json() == {
            "visibility": "unlisted",
            "label": "Anyone with the link can view",
        }
        sql, *args = mock_conn.execute.call_args.args
        assert "UPDATE uploads SET visibility" in sql
        assert "unlisted" in args

    def test_another_users_file_is_a_404_not_a_403(self, client, auth_headers, mock_conn):
        mock_conn.execute.return_value = "UPDATE 0"
        resp = client.patch(self.URL, headers=auth_headers, json={"visibility": "public"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "File not found"

    def test_an_unknown_visibility_is_rejected_at_the_edge(self, client, auth_headers):
        resp = client.patch(self.URL, headers=auth_headers, json={"visibility": "secret"})
        assert resp.status_code == 422

    def test_changing_visibility_invalidates_both_public_caches(
        self, client, auth_headers, mock_conn, mock_redis
    ):
        """A cached payload must not outlive the owner's decision."""
        mock_conn.execute.return_value = "UPDATE 1"
        client.patch(self.URL, headers=auth_headers, json={"visibility": "private"})
        deleted = {call.args[0] for call in mock_redis.delete.call_args_list}
        assert f"public_file:{FILE_ID}" in deleted
        assert f"analytics:public_agg:{FILE_ID}" in deleted


class TestEmbedGrant:
    """Creating an embed code is the act that makes a file reachable."""

    URL = f"/files/{FILE_ID}/embed"

    def test_a_private_file_becomes_unlisted(self, client, auth_headers, mock_conn):
        mock_conn.fetchrow.return_value = {"id": FILE_ID}  # the promote UPDATE hit
        resp = client.post(self.URL, headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json()["visibility"] == "unlisted"
        assert resp.json()["label"] == "Anyone with the link can view"

    def test_an_already_public_file_is_never_narrowed(self, client, auth_headers, mock_conn):
        """Re-opening the dialog on a public file must not demote it."""
        mock_conn.fetchrow.return_value = None  # nothing to promote
        mock_conn.fetchval.return_value = "public"
        resp = client.post(self.URL, headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json()["visibility"] == "public"

    def test_someone_elses_file_is_a_404(self, client, auth_headers, mock_conn):
        mock_conn.fetchrow.return_value = None
        mock_conn.fetchval.return_value = None
        resp = client.post(self.URL, headers=auth_headers)
        assert resp.status_code == 404

    def test_the_grant_is_idempotent(self, client, auth_headers, mock_conn):
        mock_conn.fetchrow.return_value = {"id": FILE_ID}
        first = client.post(self.URL, headers=auth_headers)
        second = client.post(self.URL, headers=auth_headers)
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()


class TestShareLinksMoveVisibilityWithThem:
    def test_creating_a_link_unlists_the_file(self, client, auth_headers, mock_conn):
        """A live link on a private file would resolve while the embed 404s."""
        mock_conn.fetchrow.side_effect = [
            {"id": FILE_ID},   # ownership check
            {"id": UUID("44444444-4444-4444-8444-444444444444"),
             "expires_at": None, "max_downloads": None,
             "download_count": 0, "revoked_at": None,
             "created_at": None},  # the INSERT ... RETURNING
        ]
        mock_conn.fetchval.return_value = 0  # link_count
        resp = client.post(
            f"/files/{FILE_ID}/links", headers=auth_headers, json={"expires_in_hours": None}
        )
        assert resp.status_code == 201, resp.text
        statements = [str(c.args[0]) for c in mock_conn.execute.call_args_list]
        assert any("SET visibility = 'unlisted'" in sql for sql in statements), statements


class TestObjectKeys:
    """The key is a capability, not an address book entry."""

    def test_the_key_does_not_contain_the_owner_id(self, test_user_id):
        key = upload_route._random_object_key(FILE_ID, "clip.mp4")
        assert str(test_user_id) not in key
        assert "11111111-1111" not in key

    def test_the_random_part_is_at_least_128_bits(self):
        key = upload_route._random_object_key(FILE_ID, "clip.mp4")
        token = key.split("/")[0]
        assert len(token) == 40, key  # 20 bytes hex = 160 bits
        int(token, 16)

    def test_keys_are_distinct_and_keep_the_row_id_segment(self):
        """The id segment is load-bearing: the orphan sweep maps key -> row by it."""
        keys = {upload_route._random_object_key(FILE_ID, "clip.mp4") for _ in range(200)}
        assert len(keys) == 200
        for key in keys:
            assert key.split("/")[1] == str(FILE_ID)

    def test_the_filename_is_sanitised(self):
        key = upload_route._random_object_key(
            FILE_ID, "../../etc/passwd<scr>.mp4"
        )
        assert ".." not in key
        assert "<" not in key and ">" not in key
        assert key.endswith(".mp4")

    def test_new_upload_rows_are_private(self, mock_pool):
        """The INSERT names the column explicitly, so the default is a backstop."""
        conn = mock_pool.acquire.return_value.__aenter__.return_value
        conn.fetchrow.return_value = {"id": FILE_ID}
        conn.fetchval.return_value = 10.0  # usage increment accepted
        import asyncio

        result = asyncio.run(
            upload_route._insert_upload_record(
                mock_pool,
                UUID("11111111-1111-4111-8111-111111111111"),
                str(FILE_ID),
                "clip.mp4",
                "http://minio:9000/bucket/token/22222222-2222-4222-8222-222222222222/clip.mp4",
                "magnet:?xt=urn:btih:deadbeef",
                4.2,
                None,
                None,
                "2026-11",
                100.0,
                0.0,
            )
        )
        assert result is not None
        insert_call = conn.fetchrow.call_args_list[0]
        sql = str(insert_call.args[0])
        assert "visibility" in sql
        assert insert_call.args[-1] == "private"


class TestDedupDoesNotLeakOrBreakTheOtherHolder:
    """Content dedup puts two users' rows on one stored object.

    Two things must stay true: one holder's delete must not take the bytes the
    other is still serving, and nothing in the surviving row's payload may tell
    its owner who the other holder is.
    """

    def test_one_holders_delete_keeps_the_object_for_the_other(
        self, client, auth_headers, mock_conn, mock_s3_client
    ):
        shared = "http://minio:9000/bucket/tok/22222222-2222-4222-8222-222222222222/clip.mp4"
        mock_conn.fetchrow.return_value = {"minio_url": shared}
        mock_conn.fetchval.return_value = 1  # the other user's row still references it

        resp = client.delete(f"/files/{FILE_ID}", headers=auth_headers)
        assert resp.status_code == 200
        mock_s3_client.delete_object.assert_not_called()

    def test_the_stored_key_is_derived_without_the_owner(
        self, client, auth_headers, mock_conn, mock_s3_client
    ):
        """The delete path recovers the key from the URL — still correct, and the
        recovered key carries no owner UUID."""
        shared = "http://minio:9000/bucket/tok/22222222-2222-4222-8222-222222222222/clip.mp4"
        mock_conn.fetchrow.return_value = {"minio_url": shared}
        mock_conn.fetchval.return_value = 0

        client.delete(f"/files/{FILE_ID}", headers=auth_headers)
        kwargs = mock_s3_client.delete_object.call_args.kwargs
        assert kwargs["Key"] == f"tok/{FILE_ID}/clip.mp4"
        assert "11111111-1111" not in kwargs["Key"]

    def test_the_public_payload_reveals_no_owner(self, client, mock_conn, test_file_id):
        """The surviving holder's embed must not name the other holder."""
        opaque = (
            "http://minio:9000/bucket/9f2c1d4e5a6b7c8d9e0f"
            f"1a2b3c4d5e6f7a8b9c/{FILE_ID}/clip.mp4"
        )
        mock_conn.fetchrow.return_value = _row(visibility="unlisted", minio_url=opaque)
        resp = client.get(f"/files/public/{test_file_id}")
        assert resp.status_code == 200
        body = resp.text
        assert "11111111-1111-4111-8111-111111111111" not in body
        assert "user_id" not in body


class TestCacheInvalidationHelper:
    def test_it_drops_both_keys(self, mock_redis):
        import asyncio

        asyncio.run(files_route._invalidate_public_caches(FILE_ID))
        deleted = {call.args[0] for call in mock_redis.delete.call_args_list}
        assert deleted == {
            f"public_file:{FILE_ID}",
            f"analytics:public_agg:{FILE_ID}",
        }

    def test_a_redis_failure_never_fails_the_request(self, mock_redis):
        """The door re-reads the DB on every miss, so a cache error is cosmetic."""
        import asyncio

        mock_redis.delete = AsyncMock(side_effect=RuntimeError("redis down"))
        asyncio.run(files_route._invalidate_public_caches(FILE_ID))
