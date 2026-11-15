"""IPv6 forms that carry an IPv4 address must be judged by that address.

The import-by-URL guard used a local list of private networks, which covered the
plain literals but none of the IPv6 encodings of them. ``http://[2002:7f00:1::]/``
is 6to4 for 127.0.0.1; ``http://[64:ff9b::7f00:1]/`` is NAT64 for the same host.
Both reached loopback.

The classifier now lives in one place (``app.ai.ssrf``) and unwraps IPv4-mapped,
NAT64, 6to4 and Teredo before deciding, and the import guard imports it instead
of keeping a second, weaker list.
"""

from __future__ import annotations

import asyncio
import ipaddress

import pytest
from fastapi import HTTPException

from app.ai.ssrf import address_allowed


def _ip(value: str):
    return ipaddress.ip_address(value)


class TestEmbeddedAddresses:
    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",
            "::ffff:127.0.0.1",  # IPv4-mapped loopback
            "::ffff:169.254.169.254",  # IPv4-mapped cloud metadata
            "64:ff9b::7f00:1",  # NAT64 -> 127.0.0.1
            "64:ff9b::a9fe:a9fe",  # NAT64 -> 169.254.169.254
            "2002:7f00:0001::",  # 6to4 -> 127.0.0.1
            "2002:a9fe:a9fe::",  # 6to4 -> 169.254.169.254
            "2001:0000:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
            "fd00:ec2::254",  # AWS IMDS over IPv6
            # Transitional prefixes are refused wholesale: even when the
            # embedded IPv4 is public, the outer prefix is not globally
            # routable, and a server has no business fetching through it.
            "64:ff9b::808:808",  # NAT64 of 8.8.8.8
            "2002:0808:0808::",  # 6to4 of 8.8.8.8
        ],
    )
    def test_embedded_or_internal_forms_are_refused(self, address):
        assert address_allowed(_ip(address)) is False, address

    @pytest.mark.parametrize(
        "address",
        [
            "8.8.8.8",
            "1.1.1.1",
            "2001:4860:4860::8888",
            "2606:4700:4700::1111",
        ],
    )
    def test_public_addresses_are_allowed(self, address):
        assert address_allowed(_ip(address)) is True, address


class TestImportGuardUsesTheSharedClassifier:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/x",
            "http://[::1]/x",
            "http://[::ffff:127.0.0.1]/x",
            "http://[64:ff9b::7f00:1]/x",
            "http://[2002:7f00:0001::]/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost/x",
            "http://metadata/x",
        ],
    )
    def test_blocked_import_urls(self, url):
        from app.routes.upload import _import_url_is_safe

        assert _import_url_is_safe(url) is False, url

    def test_a_public_literal_is_still_allowed(self):
        from app.routes.upload import _import_url_is_safe

        assert _import_url_is_safe("https://8.8.8.8/x") is True


class TestImportConcurrency:
    def test_one_account_cannot_run_unlimited_imports(self):
        from app.routes import upload as upload_mod

        user = "11111111-1111-4111-8111-111111111111"
        upload_mod._import_inflight.clear()

        async def run():
            for _ in range(upload_mod.IMPORT_MAX_CONCURRENT_PER_USER):
                await upload_mod._acquire_import_slot(user)
            with pytest.raises(HTTPException) as exc:
                await upload_mod._acquire_import_slot(user)
            assert exc.value.status_code == 429
            # Releasing one slot lets the next import in.
            await upload_mod._release_import_slot(user)
            await upload_mod._acquire_import_slot(user)
            for _ in range(upload_mod.IMPORT_MAX_CONCURRENT_PER_USER):
                await upload_mod._release_import_slot(user)
            assert upload_mod._import_inflight.get(user) is None

        asyncio.run(run())
