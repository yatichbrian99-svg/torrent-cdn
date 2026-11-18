# Hop probe — measuring `TRUSTED_PROXY_HOPS` instead of guessing it

`TRUSTED_PROXY_HOPS` decides which `X-Forwarded-For` position every per-IP limit
keys on. A wrong value fails silently: the limits keep working, they just key on
the wrong proxy, so traffic from every user collapses into a few shared buckets
(or one). This is the one-time measurement that settles it, on a **disposable
deployment**, before the value is trusted anywhere else.

The route is `GET /api/internal/hop-probe` (served by the backend) and
`GET /internal/hop-probe` (what the same request arrives as after the frontend
proxy strips `/api`). It is mounted **only** while `TRUSTED_PROXY_HOPS_PROBE=true`,
and `config.get_settings()` **refuses to boot** with that flag outside
`STAGING_DEPLOYMENT=true`. On production the path does not exist and the flag is a
boot failure, not a warning.

## 1. Environment — staging service

| Variable | Value | Why |
|---|---|---|
| `TRUSTED_PROXY_HOPS_PROBE` | `true` | mounts the route; anything else and it 404s |
| `STAGING_DEPLOYMENT` | `true` | required, or the boot gate trips |
| `TRUSTED_PROXY_HOPS` | `2` | the value under test |
| `EDGE_PROXY_AUTH` | the same secret as the frontend project | lets the extra hop be measured at all |
| `APP_ENV` | `production` | staging runs production parity on purpose (the gate allows it via `STAGING_DEPLOYMENT`) |

Frontend (Vercel project pointed at staging):

| Variable | Value |
|---|---|
| `BACKEND_ORIGIN` | `https://<staging-service>.onrender.com` — **without it the middleware does not proxy**, `vercel.json` rewrites take over, and no `x-edge-proxy-auth` is ever added |
| `EDGE_PROXY_AUTH` | the same secret |

Turn `TRUSTED_PROXY_HOPS_PROBE` back off and remove `STAGING_DEPLOYMENT` after the
measurement; the next deploy of that service should not carry either.

## 2. The four requests

Run each once. `IP` below is your own connection's public address — check it on
the same connection, from a "what is my IP" page.

```bash
# (a) direct to the backend (staging only)
curl -s https://<staging-service>.onrender.com/api/internal/hop-probe | jq

# (b) direct, claiming the frontend hop by hand (the Render-side secret)
curl -s https://<staging-service>.onrender.com/api/internal/hop-probe \
  -H "x-edge-proxy-auth: $EDGE_PROXY_AUTH" | jq

# (c) through the frontend proxy as a browser would
curl -s https://<staging-frontend>/api/internal/hop-probe | jq

# (d) through the frontend proxy with a deliberately WRONG secret
curl -s https://<staging-frontend>/api/internal/hop-probe \
  -H "x-edge-proxy-auth: wrong-$RANDOM" | jq
```

For (c) the frontend answers with whatever *it* injected — do not send the secret
yourself, or you are measuring the wrong thing. (d) exists to prove a wrong header
cannot buy the extra hop: `edge_authenticated` must stay `false`.

## 3. Reading the answer

```json
{
  "entries": 3,
  "entries_shape": ["public", "public", "cloudflare"],
  "hops_configured": 2,
  "edge_authenticated": false,
  "effective_hops": 2,
  "resolved_from": "xff[-2]",
  "resolved_ip": "18.192.26.40",
  "socket_peer_private": true
}
```

| Field | Meaning |
|---|---|
| `entries` | how many `X-Forwarded-For` positions actually arrived |
| `entries_shape` | one label per position, left→right: `public`, `private`, `loopback`, `cloudflare`, `unparseable`. **No addresses** |
| `resolved_from` | which position the production resolver took: `xff[-N]` or `socket-peer` |
| `resolved_ip` | the address the process would key rate limits on |
| `edge_authenticated` | whether the caller's `x-edge-proxy-auth` matched the backend's secret |

Expected shapes:

| Request | `entries` | `entries_shape` | `resolved_from` | `resolved_ip` |
|---|---|---|---|---|
| (a) direct | 2 | `public, cloudflare` | `xff[-2]` | **your IP** |
| (b) direct + secret | 2 | `public, cloudflare` | `xff[-3]` → falls back to peer if the header is shorter | your IP only if a real extra entry exists |
| (c) through the frontend | 3 | `public, public, cloudflare` | `xff[-3]` **and** `edge_authenticated: true` | **your IP** |
| (c) with the secret missing | 3 | `public, public, cloudflare` | `xff[-2]` | the **frontend egress** address — the bug |
| (d) wrong secret | — | — | `xff[-2]` or `xff[-3]` as injected | unchanged by the wrong header |

`socket_peer_private: true` with `resolved_from: "socket-peer"` means the header
was shorter than the hop count (or unparseable) — that is the "too high" symptom,
and the fix is a smaller count, not a bigger one.

## 4. What to change based on it

- (a) shows 2 entries and `resolved_ip` = your IP → `TRUSTED_PROXY_HOPS=2` is right
  for the direct path. If it shows 1, something is stripping a hop: set `1`.
- (c) shows `edge_authenticated: false` → the secret is missing or different on
  the Vercel side (`EDGE_PROXY_AUTH`, and `BACKEND_ORIGIN` must be set or the
  middleware never runs). This is a frontend-env fix, never a hop-count change.
- (c) shows 3 entries and `true` → `2 + EDGE_PROXY_AUTH_HOPS(=1)` resolves the
  browser correctly. Done.
- Anything with 4+ entries means a proxy nobody accounted for is appending; do not
  paper over it with a higher count — find it first.

Finally, remove the probe: `TRUSTED_PROXY_HOPS_PROBE` unset, `STAGING_DEPLOYMENT`
unset if the service is not staging, and confirm `/internal/hop-probe` 404s.
