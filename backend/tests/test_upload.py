"""
Unit tests for upload routes: file upload with validation and MinIO integration.
"""
from io import BytesIO
from uuid import UUID


class TestTorrentAndThumbnail:
    """Unit tests for the shared torrent/thumbnail generator."""

    def test_no_existing_path_cleans_up_its_own_tempdir(self, tmp_path, mock_s3_client):
        """The generator writes its own temp file and removes its tempdir in
        the finally (no leaks on the direct/chunked path)."""
        import glob
        import os
        import tempfile
        from uuid import uuid4

        from app.routes.upload import _torrent_and_thumbnail

        # Snapshot the system temp root BEFORE the call. The assertion is
        # scoped to THIS call: it must not leave any NEW torrentcd-* dir
        # behind, but pre-existing leftovers from other processes (e.g. a
        # killed test run) are not this test's failure to report.
        def torrentcd_dirs():
            return set(glob.glob(os.path.join(tempfile.gettempdir(), "torrentcd-*")))

        before = torrentcd_dirs()

        stream = BytesIO(b"\x00\x00\x00\x20ftypmp42" + b"\x00" * 4096)
        user_id = uuid4()
        file_id = str(uuid4())

        magnet, _, _ = _torrent_and_thumbnail(stream, "clip.webm", user_id, file_id, mock_s3_client)

        assert magnet.startswith("magnet:?xt=urn:btih:")
        assert "btih:" + file_id not in magnet
        # The generator's OWN tempdir must be gone — no NEW torrentcd-* dirs.
        leaked = torrentcd_dirs() - before
        assert leaked == set(), f"leaked tempdirs: {leaked}"


class TestStreamingTorrentBuilder:
    """The streaming infohash builder MUST stay byte-identical to torrentool's
    Torrent.create_from — a divergence would fork the swarm (browser seeders
    rebuild the info dict from the magnet, so a wrong infohash means peers can
    never find each other). These tests pin that identity."""

    def test_piece_length_rule(self):
        from app.torrent_builder import torrentool_piece_length

        assert torrentool_piece_length(1) == 32768
        assert torrentool_piece_length(32768) == 32768
        assert torrentool_piece_length(32769) == 262144
        assert torrentool_piece_length(262144) == 262144
        assert torrentool_piece_length(10 * 1024 * 1024) == 262144

    def test_streaming_infohash_byte_identical_to_torrentool(self, tmp_path):
        """Same bytes hashed via our streaming builder and via torrentool's
        create_from must produce the IDENTICAL bencoded info dict and infohash,
        for every piece-length boundary and reader chunk size."""
        import hashlib
        import os

        from torrentool.api import Torrent
        from torrentool.bencode import Bencode

        from app.torrent_builder import (
            bencode_info,
            hash_pieces_from_stream,
            torrentool_piece_length,
        )

        # 2621450 ≈ 10 pieces of 262144 — multi-piece coverage beyond the
        # 4-piece (1 MiB) boundary, plus every boundary + trailing partial.
        sizes = [1, 32767, 32768, 32769, 262143, 262144, 262145, 1048576, 2621450]
        chunk_sizes = [3, 4096, 16384]

        for size in sizes:
            path = tmp_path / f"clip-{size}.mp4"
            path.write_bytes(os.urandom(size))
            name = path.name  # torrentool names the torrent after the file basename

            theirs = Torrent.create_from(str(path))
            theirs_info = Bencode.encode(theirs._struct["info"])

            for cs in chunk_sizes:
                with open(path, "rb") as fh:
                    pieces = hash_pieces_from_stream(lambda fh=fh, cs=cs: fh.read(cs), size)
                mine_info = bencode_info(name, pieces, torrentool_piece_length(size), size)
                assert mine_info == theirs_info, f"info bytes diverge at size={size} chunk={cs}"
                mine_hash = hashlib.sha1(mine_info).hexdigest()
                assert mine_hash == str(theirs.info_hash), f"infohash diverges at size={size} chunk={cs}"

    def test_build_magnet_format_and_infohash(self, tmp_path):
        """The magnet carries the real 40-hex infohash, the real dn, and all
        three canonical trackers as percent-encoded tr= params."""
        import os
        import urllib.parse

        from app.torrent_builder import (
            PUBLIC_TRACKERS,
            build_magnet,
            hash_pieces_from_stream,
        )

        size = 500_000
        path = tmp_path / "movie.webm"
        path.write_bytes(os.urandom(size))
        with open(path, "rb") as fh:
            pieces = hash_pieces_from_stream(lambda: fh.read(16384), size)

        magnet = build_magnet("movie.webm", pieces, size)

        assert magnet.startswith("magnet:?xt=urn:btih:")
        btih = magnet[len("magnet:?xt=urn:btih:"): magnet.index("&dn=")]
        assert len(btih) == 40
        assert all(c in "0123456789abcdef" for c in btih)
        assert "dn=movie.webm" in magnet
        for tr in PUBLIC_TRACKERS:
            assert f"tr={urllib.parse.quote(tr, safe='')}" in magnet
        assert magnet.count("&tr=") == len(PUBLIC_TRACKERS)

    def test_with_webseed_appends_ws_param_without_changing_infohash(self):
        """with_webseed appends a percent-encoded ws= param (BEP 19 webseed)
        to the magnet. The infohash is over the info dict ONLY, so appending
        ws= must never change the 40-hex btih — otherwise the webseed would
        fork the swarm and peers could never find each other."""
        import urllib.parse

        from app.torrent_builder import (
            build_magnet,
            with_webseed,
        )

        pieces = bytes(range(256)) * 64  # 16 KiB of deterministic pieces
        magnet = build_magnet("clip.webm", pieces, len(pieces))
        btih = magnet[len("magnet:?xt=urn:btih:"): magnet.index("&dn=")]

        seeded = with_webseed(magnet, "https://pub-abc.r2.dev/bucket/u1/f1/clip.webm")
        assert seeded.startswith(magnet)  # base magnet unchanged (param appended)
        assert seeded[len("magnet:?xt=urn:btih:"):].startswith(btih)
        assert "ws=" in seeded
        assert urllib.parse.quote("https://pub-abc.r2.dev/bucket/u1/f1/clip.webm", safe="") in seeded
        assert seeded.count("ws=") == 1

    def test_with_webseed_rejects_non_http_and_is_idempotent(self):
        """Only http(s) URLs are valid webseeds (webtorrent rejects anything
        else at addWebSeed time — `!/^https?:\\/\\//`); anything else leaves
        the magnet untouched. A magnet that already carries ws= (e.g. a dedup'd
        copy's stored magnet) is not double-annotated."""
        from app.torrent_builder import (
            build_magnet,
            with_webseed,
        )

        pieces = bytes(range(256)) * 64
        magnet = build_magnet("clip.webm", pieces, len(pieces))

        # Non-http(s): unchanged.
        assert with_webseed(magnet, "ftp://pub-abc.r2.dev/file") == magnet
        assert with_webseed(magnet, "wss://tracker.webtorrent.dev") == magnet
        assert with_webseed(magnet, "not-a-url") == magnet
        assert with_webseed(magnet, "") == magnet

        # Idempotent: a magnet that already has ws= is not annotated twice.
        seeded = with_webseed(magnet, "https://pub-abc.r2.dev/bucket/u1/f1/clip.webm")
        assert with_webseed(seeded, "https://pub-abc.r2.dev/bucket/u1/f1/clip.webm") == seeded


class TestUpload:
    """Tests for POST /upload."""

    UPLOAD_URL = "/upload"

    def test_upload_success(self, client, auth_headers, mock_conn, mock_s3_client):
        """Should upload a valid file and return file metadata."""
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},
            None,
            None,  # content-dedup: no existing copy
            {"id": UUID("22222222-2222-4222-8222-222222222222")},
        ]

        file_content = b"\x00\x00\x00\x20ftypmp42"
        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test-video.mp4", BytesIO(file_content), "video/mp4")},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "file_id" in data
        assert data["filename"] == "test-video.mp4"
        assert "magnet_link" in data
        assert "embed_url" in data

    def test_upload_magnet_carries_webseed_of_final_dedup_url(self, client, auth_headers, mock_conn, mock_s3_client):
        """End-to-end through the upload route: the stored magnet's ws= must be
        the POST-dedup minio_url. A dedup hit (identical bytes already stored)
        swaps minio_http_url to the EXISTING copy's URL — the magnet must point
        at that surviving object, never the freshly-written one that dedup just
        deleted (a pre-dedup webseed would 404 for every viewer)."""
        import urllib.parse

        EXISTING_URL = "https://pub-abc.r2.dev/bucket/existing/file.webm"
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},
            None,
            {"minio_url": EXISTING_URL},  # content-dedup hit: reuse existing copy
            {"id": UUID("22222222-2222-4222-8222-222222222222")},
        ]

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("clip.webm", b"\x00\x00\x00\x20ftypmp42", "video/webm")},
        )
        assert resp.status_code == 200
        magnet = resp.json()["magnet_link"]
        assert "ws=" in magnet
        assert urllib.parse.quote(EXISTING_URL, safe="") in magnet
        assert "ws=https%3A%2F%2Fpub-abc.r2.dev%2Fbucket%2Fu1%2Ff1%2Fclip.webm" not in magnet

    def test_upload_no_file(self, client, auth_headers):
        """Should reject upload without a file (422 validation)."""
        resp = client.post(self.UPLOAD_URL, headers=auth_headers)
        assert resp.status_code == 422

    def test_upload_unsupported_type(self, client, auth_headers):
        """Should reject upload with unsupported file extension."""
        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("malware.exe", BytesIO(b"fake"), "application/x-msdownload")},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Unsupported file type"

    def test_upload_no_auth(self, client):
        """Should reject upload without auth token (401)."""
        resp = client.post(
            self.UPLOAD_URL,
            files={"file": ("test.mp4", BytesIO(b"test"), "video/mp4")},
        )
        assert resp.status_code == 401

    def test_upload_sanitized_filename(self, client, auth_headers, mock_conn, mock_s3_client):
        """Should sanitize dangerous characters in filenames."""
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},
            None,
            None,  # content-dedup: no existing copy
            {"id": UUID("22222222-2222-4222-8222-222222222222")},
        ]

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("../../../etc/passwd.mp4", BytesIO(b"test"), "video/mp4")},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "/" not in data["filename"]
        assert ".." not in data["filename"]

    def test_upload_minio_failure(self, client, auth_headers, mock_conn, mock_s3_client):
        """Should return 500 if MinIO upload fails."""
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},
            None,  # no usage record
        ]
        mock_s3_client.create_multipart_upload.side_effect = Exception("MinIO connection refused")

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test.mp4", BytesIO(b"test"), "video/mp4")},
        )
        assert resp.status_code == 500
        assert "Storage upload failed" in resp.json()["detail"]

    def test_upload_user_not_found(self, client, auth_headers, mock_conn):
        """Should reject upload if authenticated user doesn't exist in DB."""
        mock_conn.fetchrow.return_value = None

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test.mp4", BytesIO(b"test"), "video/mp4")},
        )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "User not found"

    def test_upload_content_dedup_deletes_duplicate_and_points_at_existing(self, client, auth_headers, mock_conn, mock_s3_client):
        """Byte-identical content stores ONCE: the fresh duplicate object is
        deleted and the row points at the existing copy's URL (no second object
        in storage, no double storage bill)."""
        existing_url = "https://storage.example/bucket/other-user/other-file/original.mp4"
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},  # user
            None,  # usage record
            {"minio_url": existing_url},  # content-dedup HIT
            {"id": UUID("22222222-2222-4222-8222-222222222222")},  # INSERT ... RETURNING id
        ]

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test-video.mp4", BytesIO(b"\x00\x00\x00\x20ftypmp42"), "video/mp4")},
        )
        assert resp.status_code == 200
        data = resp.json()
        # The row points at the EXISTING copy — not a second stored object.
        assert data["minio_url"] == existing_url
        # The fresh duplicate object was deleted from storage.
        delete_calls = [c.kwargs["Key"] for c in mock_s3_client.delete_object.call_args_list]
        assert len(delete_calls) == 1
        assert delete_calls[0].endswith("/test-video.mp4")
        # R-01/C3: the key leads with 160 random bits and never names the owner.
        key_parts = delete_calls[0].split("/")
        assert len(key_parts) == 3, delete_calls[0]
        assert len(key_parts[0]) == 40 and int(key_parts[0], 16) >= 0
        assert str(UUID("11111111-1111-4111-8111-111111111111")) not in delete_calls[0]
        # The INSERT persisted the existing URL and the content hash (args[0]
        # is the SQL, so params are offset by one: $4=minio_url, $9=content_hash).
        insert_args = mock_conn.fetchrow.call_args_list[-1].args
        assert insert_args[4] == existing_url  # minio_url param
        assert len(insert_args[9]) == 64  # content_hash param

    def test_upload_content_dedup_db_hit_fails_open(self, client, auth_headers, mock_conn, mock_s3_client):
        """A dedup lookup failure must never fail the upload — the fresh object
        is kept and the row points at its own URL (fail-open)."""
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},
            None,
            Exception("connection reset"),  # dedup query blows up
            {"id": UUID("22222222-2222-4222-8222-222222222222")},
        ]

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test-video.mp4", BytesIO(b"\x00\x00\x00\x20ftypmp42"), "video/mp4")},
        )
        assert resp.status_code == 200
        # The upload's OWN object is kept (nothing deleted) and the row points
        # at its own fresh URL, not a dedup'd copy.
        mock_s3_client.delete_object.assert_not_called()
        own = resp.json()["minio_url"]
        # R-01/C3: the owner's UUID is no longer part of the public URL.
        assert str(UUID("11111111-1111-4111-8111-111111111111")) not in own
        assert own.endswith("/test-video.mp4")

    def test_upload_content_dedup_delete_failure_keeps_own_object(self, client, auth_headers, mock_conn, mock_s3_client):
        """If deleting the duplicate object fails, the upload keeps its OWN
        object (the row references it) instead of pointing at the existing copy
        and leaving a permanent orphan in the bucket."""
        existing_url = "https://storage.example/bucket/other-user/other-file/original.mp4"
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},
            None,
            {"minio_url": existing_url},  # content-dedup HIT
            {"id": UUID("22222222-2222-4222-8222-222222222222")},
        ]
        mock_s3_client.delete_object.side_effect = Exception("storage down")

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test-video.mp4", BytesIO(b"\x00\x00\x00\x20ftypmp42"), "video/mp4")},
        )
        assert resp.status_code == 200
        # The row points at the upload's OWN fresh object, not the dedup copy.
        own = resp.json()["minio_url"]
        assert own != existing_url
        assert own.endswith("/test-video.mp4")
        insert_call = next(
            c for c in mock_conn.fetchrow.call_args_list
            if "INSERT INTO uploads" in str(c.args[0])
        )
        assert insert_call.args[4] == own  # minio_url param

    def test_upload_idempotent_retry_returns_existing(self, client, auth_headers, mock_conn, mock_s3_client):
        """A retry with the same idempotency key returns the original upload — no duplicate."""
        existing_id = UUID("33333333-3333-4333-8333-333333333333")
        mock_conn.fetchrow.return_value = {
            "id": existing_id,
            "filename": "test-video.mp4",
            "minio_url": "https://storage.example/bucket/user/test-video.mp4",
            "torrent_magnet": "magnet:?xt=urn:btih:testhash",
            "file_size_mb": 0.001,
            "thumbnail_url": None,
        }

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test-video.mp4", BytesIO(b"\x00\x00\x00\x20ftypmp42"), "video/mp4")},
            data={"idempotency_key": "retry-key-1"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["file_id"] == str(existing_id)
        assert data["filename"] == "test-video.mp4"
        assert data["magnet_link"] == "magnet:?xt=urn:btih:testhash"
        assert data["embed_url"].endswith(f"/embed/{existing_id}")
        # The retry must not re-run storage, re-insert, or re-account usage —
        # no new file, no duplicate, no double-counted bandwidth
        mock_s3_client.create_multipart_upload.assert_not_called()
        mock_conn.execute.assert_not_called()

    def test_upload_with_idempotency_key_records_key(self, client, auth_headers, mock_conn, mock_s3_client):
        """A fresh idempotency key uploads normally and stores the key on the record."""
        mock_conn.fetchrow.side_effect = [
            None,  # dedup check — nothing stored for this key yet
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},  # user
            None,  # usage record
            None,  # content-dedup: no existing copy
            {"id": UUID("22222222-2222-4222-8222-222222222222")},  # INSERT ... RETURNING id
        ]

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test-video.mp4", BytesIO(b"\x00\x00\x00\x20ftypmp42"), "video/mp4")},
            data={"idempotency_key": "fresh-key-1"},
        )
        assert resp.status_code == 200
        # The INSERT carries the idempotency key and then the content hash.
        insert_args = mock_conn.fetchrow.call_args_list[4].args
        assert insert_args[-3] == "fresh-key-1"
        assert len(insert_args[-2]) == 64  # SHA-256 hex (-1 is visibility)

    def test_upload_idempotency_race_returns_winner(self, client, auth_headers, mock_conn, mock_s3_client):
        """If a concurrent same-key upload wins the insert, return its result — no duplicate."""
        from asyncpg.exceptions import UniqueViolationError

        winner_id = UUID("33333333-3333-4333-8333-333333333333")
        mock_conn.fetchrow.side_effect = [
            None,  # dedup check
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},  # user
            None,  # usage
            None,  # content-dedup: no existing copy
            UniqueViolationError("duplicate key value violates unique constraint"),  # insert loses the race
            {  # re-fetch: the concurrent winner's completed record
                "id": winner_id,
                "filename": "test-video.mp4",
                "minio_url": "https://storage.example/bucket/user/file.mp4",
                "torrent_magnet": "magnet:?xt=urn:btih:winnerhash",
                "file_size_mb": 0.001,
                "thumbnail_url": None,
            },
        ]

        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test-video.mp4", BytesIO(b"\x00\x00\x00\x20ftypmp42"), "video/mp4")},
            data={"idempotency_key": "race-key-1"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["file_id"] == str(winner_id)
        assert data["magnet_link"] == "magnet:?xt=urn:btih:winnerhash"

    def test_upload_rejects_oversized_idempotency_key(self, client, auth_headers):
        """An idempotency key longer than 64 chars is rejected (400)."""
        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test.mp4", BytesIO(b"test"), "video/mp4")},
            data={"idempotency_key": "k" * 65},
        )
        assert resp.status_code == 400
        assert "idempotency_key too long" in resp.json()["detail"]

    def test_upload_exceeds_usage_limit(self, client, auth_headers, mock_conn):
        """Should reject upload when user exceeds their plan's usage limit."""
        mock_conn.fetchrow.side_effect = [
            {"id": UUID("11111111-1111-4111-8111-111111111111"), "plan": "free"},
            {"total_gb_used": 100.0},
        ]

        file_content = b"x" * (1024 * 1024)  # 1MB (0.001 GB) -> 100.0 + 0.001 = 100.001 > 100
        resp = client.post(
            self.UPLOAD_URL,
            headers=auth_headers,
            files={"file": ("test.mp4", BytesIO(file_content), "video/mp4")},
        )
        assert resp.status_code == 402
        assert "Usage limit exceeded" in resp.json()["detail"]
