"""Staging-only diagnostic: how many X-Forwarded-For entries actually arrive?

``TRUSTED_PROXY_HOPS`` is a guess about network topology, and a wrong guess is
silent: every per-IP limit keeps working, it just keys on the wrong hop. The only
way to set it honestly is to observe what reaches the app, on the deployment in
question, on each path in front of it. This route is that observation.

Two independent gates, because this is an ops tool and must never be reachable on
a deployment that serves users:

1. ``TRUSTED_PROXY_HOPS_PROBE`` must be on for the router to be mounted at all.
   Off (the default) the path is not routed, so it 404s like any unknown path and
   there is no handler to reach.
2. ``config.get_settings()`` REFUSES TO BOOT with the flag on unless
   ``STAGING_DEPLOYMENT=true``. Staging runs ``APP_ENV=production`` on purpose, so
   "not production" would be the wrong test; the staging marker is the one that
   actually means "a disposable deployment".

What the response may contain: counts, booleans, one classification per entry,
and the caller's own resolved address. What it must never contain: the raw
header, or any other party's address. A diagnostic that echoes the chain turns
into a header-reflection oracle for whoever can reach it, and the operator only
needs to know *which position* is which kind of proxy.
"""

from __future__ import annotations

import hmac
import ipaddress

from fastapi import APIRouter, Request, Response, status

from ..config import get_settings
from ..security import get_client_ip

router = APIRouter(tags=["internal-ops"])

#: Cloudflare's published edge ranges (https://www.cloudflare.com/ips/). Used
#: only to LABEL an entry; nothing in the request path consults this list.
_CLOUDFLARE_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "173.245.48.0/20",
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "141.101.64.0/18",
        "108.162.192.0/18",
        "190.93.240.0/20",
        "188.114.96.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "162.158.0.0/15",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "172.64.0.0/13",
        "131.0.72.0/22",
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)


def _classify(entry: str) -> str:
    """Label one XFF position without revealing it.

    ``private`` and ``loopback`` are what Render's internal hops look like;
    ``cloudflare`` is an edge; ``public`` is anything else — the client, a
    frontend egress address, or the operator's own connection. The public test is
    ``is_global`` rather than ``not is_private``: Python also reports the
    documentation and reserved ranges as private, and calling one of those a
    private hop would point an operator at the wrong proxy.
    """
    try:
        addr = ipaddress.ip_address(entry)
    except ValueError:
        return "unparseable"
    if addr.is_loopback:
        return "loopback"
    for net in _CLOUDFLARE_NETWORKS:
        if net.version == addr.version and addr in net:
            return "cloudflare"
    if addr.is_global:
        return "public"
    return "private"


def _resolved_from(request: Request, entries: list[str], hops: int) -> str:
    """Which position the resolver would take — the same rules as security.py."""
    if hops < 1 or not entries:
        return "socket-peer"
    if len(entries) < hops:
        return "socket-peer (xff shorter than hop count)"
    try:
        ipaddress.ip_address(entries[-hops])
    except ValueError:
        return "socket-peer (selected entry unparseable)"
    return f"xff[-{hops}]"


# Two paths on purpose. The proxy strips `/api` when it forwards to the backend
# (frontend/proxy.ts: only /api/live, /api/ai and /v1 keep their prefix), so the
# request the operator makes through the frontend arrives as
# `/internal/hop-probe`. Serving both means one URL per path under test, and the
# measurement does not depend on remembering which prefix survives the proxy.
@router.get("/internal/hop-probe", include_in_schema=False)
@router.get("/api/internal/hop-probe", include_in_schema=False)
async def hop_probe(request: Request, response: Response) -> dict:
    settings = get_settings()
    if not settings.trusted_proxy_hops_probe:
        # The router is only mounted while the flag is on, so this is defence in
        # depth: if the mount and the flag ever drift, answer as an unmounted
        # path would.
        response.status_code = status.HTTP_404_NOT_FOUND
        return {"detail": "Not Found"}
    response.headers["cache-control"] = "no-store"

    raw_xff = (request.headers.get("x-forwarded-for") or "").strip()
    entries = [part.strip() for part in raw_xff.split(",")] if raw_xff else []

    configured = settings.trusted_proxy_hops
    edge_secret = (settings.edge_proxy_auth or "").strip()
    edge_authenticated = bool(edge_secret) and hmac.compare_digest(
        (request.headers.get("x-edge-proxy-auth") or "").strip(), edge_secret
    )
    edge_hops = max(settings.edge_proxy_auth_hops, 0)
    effective_hops = configured + (edge_hops if edge_authenticated else 0)

    peer = request.client.host if request.client and request.client.host else "unknown"
    peer_private = _classify(peer) in {"private", "loopback"}

    return {
        "probe": "trusted-proxy-hops",
        "xff_present": bool(entries),
        "entries": len(entries),
        # Left-to-right, one label per position. No addresses.
        "entries_shape": [_classify(entry) for entry in entries],
        "hops_configured": configured,
        "edge_proxy_auth_configured": bool(edge_secret),
        "edge_authenticated": edge_authenticated,
        "edge_hops": edge_hops,
        "effective_hops": effective_hops,
        "resolved_from": _resolved_from(request, entries, effective_hops),
        # The address this process would key rate limits on. It is the caller's
        # own address as the production resolver computes it — the only address
        # this route returns.
        "resolved_ip": get_client_ip(request),
        "socket_peer_private": peer_private,
        "note": (
            "counts and labels only; no header value other than the caller's own "
            "resolved_ip is returned"
        ),
    }
