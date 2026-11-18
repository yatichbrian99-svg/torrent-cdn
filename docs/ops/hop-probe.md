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

## 2. What the production logs already say (2026-11-18)

Two facts are already established, and they change what the measurement is
looking for. Both are DNS-level, so neither depends on trusting a log line.

```
$ dig +short torrent-cdn.onrender.com
gcp-us-west1-1.origin.onrender.com.
gcp-us-west1-1.origin.onrender.com.cdn.cloudflare.net.   ← Cloudflare IN FRONT of Render
216.24.57.18

$ dig +short www.torrentcdn.store
51a84a601d9a057c.vercel-dns-017.com.                    ← Vercel anycast, no Cloudflare
216.198.79.1
```

So the Cloudflare hop is in front of **Render**, not in front of Vercel. Every
path to the backend passes it, including a direct one:

```
direct:  client ─→ Cloudflare (104.22.x) ─→ Render ─→ app
via www: browser ─→ Vercel edge ─→ Vercel egress (3.72.x / 18.192.x) ─→ Cloudflare ─→ Render ─→ app
```

Cloudflare **appends** the address it saw, so it does not destroy what Vercel
wrote: on the www path the entries are `browser, vercel-egress, cloudflare`, and
`entries[-2]` is Vercel's egress address. That is exactly the reading production
produced (`3.72.10.206`, then `18.192.26.40` five seconds later) — and it proves
the extra edge hop was **not** honoured on that path, because `hops=2+1=3` would
have selected the browser.

The CI e2e login that resolved to `104.22.72.42` went the direct route — the
workflow posts to the local proxy on `:3000` (`ci-e2e.yml:265`,
`local-proxy.mjs:13` → `https://torrent-cdn.onrender.com`), so no Vercel hop and
no secret. Its shape should have been `runner, cloudflare` with `entries[-2]` =
runner. It resolved to Cloudflare instead, which means **one more entry arrived
on the direct path than the two-proxy model predicts** (or that request was not
as direct as it looks). That is the single question this probe answers.

## 3. The requests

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

**A request through `www` cannot inject the secret from outside.**
`frontend/proxy.ts:106-107` does `headers.set('x-edge-proxy-auth', …)`, which
*overwrites* a client-supplied value — but only when `EDGE_PROXY_AUTH` is set on
the Vercel project. So there are two different tests, and they are not
interchangeable:

- *Vercel has the secret:* (c) is the only way to exercise a match; a (d)-style
  header is discarded and (c) and (d) return identical answers. That identity is
  itself the proof the overwrite works.
- *Vercel does not have the secret:* (c) adds no header at all, while (d) passes
the client's header through untouched. Sending the **real** secret by hand then
returns `edge_authenticated: true` — and that is the case production is
currently in, which is why www resolves to the Vercel egress.

## 4. Reading the answer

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
| (a) direct, if the CI reading is explained by a Render double-append | 3 | `public, cloudflare, public` | `xff[-2]` | the **Cloudflare** edge — the fault |
| (b) direct + secret | same as (a) | same as (a) | `xff[-3]` → falls back to peer if the header is shorter | your IP only if a real extra entry exists |
| (c) through the frontend | 3 | `public, public, cloudflare` | `xff[-3]` **and** `edge_authenticated: true` | **your IP** |
| (c) with the secret missing | 3 | `public, public, cloudflare` | `xff[-2]` | the **frontend egress** address — today's production |
| (d) wrong secret | — | — | `xff[-2]` or `xff[-3]` as injected | unchanged by the wrong header |

`socket_peer_private: true` with `resolved_from: "socket-peer"` means the header
was shorter than the hop count (or unparseable) — that is the "too high" symptom,
and the fix is a smaller count, not a bigger one.

`entries` is the whole answer to the open question: if (a) shows **3** entries,
Render (or Cloudflare in front of it) appends twice and the direct path needs a
higher count; if it shows **2**, the direct path is right at 2 and the CI reading
came from somewhere that is not the direct path. `entries_shape` tells you what
each position is without revealing anyone's address, and `resolved_ip` — the
caller's own address — is the cross-check, because you already know what it must
be.

## 5. What to change based on it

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

## 6. After rotating `EDGE_PROXY_AUTH` — the acceptance test per path

Rotation order matters: **Render first, then Vercel, then redeploy.** Between the
first and last step the two sides hold different secrets, so www traffic resolves
to the Vercel egress exactly as it does now. That window is expected; do not
"fix" it by changing the hop count.

Each check is one deliberately failed login, then the `Login failed for … from IP`
line it produces:

```bash
# 1. direct — must be YOUR OWN address, unchanged from before the rotation
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://torrent-cdn.onrender.com/auth/login \
  -H 'content-type: application/json' \
  -d '{"email":"hopcheck@torrentcdn.store","password":"definitely-wrong"}'

# 2. through www — must be the SAME address as (1), i.e. your browser's
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://www.torrentcdn.store/auth/login \
  -H 'content-type: application/json' \
  -d '{"email":"hopcheck@torrentcdn.store","password":"definitely-wrong"}'

# 3. through www with a forged secret — must be identical to (2)
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://www.torrentcdn.store/auth/login \
  -H 'content-type: application/json' -H 'x-edge-proxy-auth: forged' \
  -d '{"email":"hopcheck@torrentcdn.store","password":"definitely-wrong"}'
```

Expect `401` from all three (a failure is the point — it is what gets logged).

| Result on (2) | What it means | What to do |
|---|---|---|
| your own address, same as (1) | rotation complete, extra hop honoured | done; keep the secrets identical |
| a `3.72.x` / `18.192.x` address | Vercel has no secret, the wrong secret, or was not redeployed — `proxy.ts:106` never ran | check `EDGE_PROXY_AUTH` **and** `BACKEND_ORIGIN` in the Production scope, then redeploy; `vercel.json` rewrites silently take over when `BACKEND_ORIGIN` is unset |
| a `104.22.x` / other Cloudflare address | one hop more than hops=2 assumes on this path — the count is wrong, not the secret | run the probe (§3); do not raise the count blind |
| a `10.x` / private address | too many hops claimed: the secret matched but no browser entry existed (Vercel replaced `X-Forwarded-For`) | lower `EDGE_PROXY_AUTH_HOPS`, or accept the egress address |
| `429` instead of `401` | not a hop problem — the account or the address is out of login budget | use a fresh address, wait out the window |

If (3) differs from (2) while the secret is set on Vercel, the overwrite is not
running — treat it as the same fault as the `3.72.x` row.

Note the shared-bucket consequence while any path resolves to a proxy address:
`RATE_LIMIT_LOGIN_FAILURES_PER_IP` (100/15 min) then counts every user behind
that proxy together, so raise it for the duration (see the R-02 note in the PR)
and rely on the per-account budget to bound guessing against any one account.
