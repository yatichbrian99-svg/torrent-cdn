"""Staging-only diagnostic: how many X-Forwarded-For entries actually arrive?

SECURITY ASSESSMENT §O.3 asks for one observation before a deployment trusts
``TRUSTED_PROXY_HOPS=2``: count the entries that really reach the app, direct
and through the frontend rewrite. Until now that required a throwaway print in
the code; this is the same measurement behind a flag.

Two independent gates, because the route is a measurement tool and must never
be reachable on a deployment that serves users:

1. ``TRUSTED_PROXY_HOPS_PROBE`` must be on for the router to be mounted. Off
   (the default) the path is not routed at all, so it 404s exactly like any
   unknown path and there is no handler to reach.
2. ``config.get_settings()`` REFUSES TO START when the flag is on without
   ``STAGING_DEPLOYMENT=true``. Staging runs ``APP_ENV=production`` on purpose,
   so \"not production\" would be the wrong test; the staging marker is the one
   that actually means \"a disposable deployment\".

What the response may contain: the client's resolved IP (which the caller
supplied as themselves) and counts/booleans. What it must never contain: any
other header value. The Cloudflare edge address, the Render load-balancer
address and the raw header are all deliberately absent — a diagnostic that
echoes them turns into an open proxy-header reflection for anyone who reaches
it.
"""

from __future__ import annotations

import hmac
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..config import get_settings
from ..security import get_client_ip
from .admin import require_admin_jwt

router = APIRouter(prefix="/api/internal", tags=["internal-ops"])


@router.get("/hop-probe")
async def hop_probe(
    request: Request,
    _: Annotated[UUID, Depends(require_admin_jwt)],
) -> dict:
    """Report the shape of this request's proxy chain, without its values."""
    settings = get_settings()
    if not settings.trusted_proxy_hops_probe:
        # The router is only mounted while the flag is on, so this is defence in
        # depth: if the mount and the flag ever drift, the answer is the same as
        # an unmounted path.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

    raw_xff = (request.headers.get("x-forwarded-for") or "").strip()
    entries = [part.strip() for part in raw_xff.split(",")] if raw_xff else []

    configured = settings.trusted_proxy_hops
    edge_secret = (settings.edge_proxy_auth or "").strip()
    edge_authenticated = bool(edge_secret) and hmac.compare_digest(
        (request.headers.get("x-edge-proxy-auth") or "").strip(), edge_secret
    )
    effective_hops = configured + (
        max(settings.edge_proxy_auth_hops, 0) if edge_authenticated else 0
    )

    socket_peer = "unknown"
    if request.client and request.client.host:
        socket_peer = request.client.host

    # The observation §O.3 wants: a direct request to Render carries
    # `<client>, <cloudflare edge>`; the same request through our Vercel rewrite
    # carries one more entry. Reporting both numbers plus the one the resolver
    # would use lets the operator compare a guess against reality.
    expected_direct = 2
    expected_via_frontend = expected_direct + max(settings.edge_proxy_auth_hops, 0)
    expected = expected_via_frontend if edge_authenticated else expected_direct

    return {
        "probe": "trusted-proxy-hops",
        "xff_present": bool(entries),
        "entries": len(entries),
        "hops_configured": configured,
        "edge_proxy_auth_present": bool(edge_secret),
        "edge_authenticated": edge_authenticated,
        "edge_hops": max(settings.edge_proxy_auth_hops, 0),
        "effective_hops": effective_hops,
        "expected_hops": expected,
        # The address the app would key rate limits on. This is the caller's own
        # address as resolved by the production code path, not a copy of the
        # header.
        "resolved_ip": get_client_ip(request),
        "socket_is_private": _is_private(socket_peer),
        "matches_expected": len(entries) == expected,
        "note": (
            "entries counts X-Forwarded-For positions only; no header value other "
            "than resolved_ip is returned"
        ),
    }


def _is_private(ip: str) -> bool:
    import ipaddress

    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False
