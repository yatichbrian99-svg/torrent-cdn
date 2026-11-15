# V-15 — Session cookie migration plan (PR #74 `security/session-cookie`)

Status: **design only. No code is written yet, and nothing in this document is
verified by a test.** V-15 stays open until the last rollout step in §9 has run
in production; this file is the migration plan that was asked for before any
code, and every claim below is either a line I read in the repo (cited) or a
decision that needs your sign-off (§12).

Finding text: `docs/security/ASSESSMENT.md` §V-15 — the 14-day JWT lives in
`localStorage`/`sessionStorage`, so one XSS reads a credential no server-side
revocation can invalidate, and there is no CSRF model because nothing today is
sent automatically by the browser.

## 1. Target state in one paragraph

A `__Host-` prefixed, `HttpOnly`, `Secure`, `SameSite=Lax` session cookie scoped
to the **host** that serves the app (`www.torrentcdn.store`), set by the backend
and delivered to the browser through the existing same-origin Vercel proxy. Every
cookie-authenticated **mutating** request additionally carries
`X-CSRF-Token`, checked double-submit against a JS-readable `tcdn_csrf` cookie.
The `Authorization: Bearer` path — API clients, `tcdn_` keys, the Python SDK,
every existing e2e suite that seeds a token — is untouched and stays outside the
CSRF check. All of it sits behind one server flag whose default is today's
behaviour.

## 2. Why host-only, and why the proxy makes this possible

The browser's origin is `https://www.torrentcdn.store`. The API is reached
through the Vercel proxy, so the browser never talks to Render directly:

- `frontend/proxy.ts` — middleware rewrites the API path prefixes to
  `BACKEND_ORIGIN`, copying request headers (so `Cookie` reaches the backend) and
  stamping `x-edge-proxy-auth`.
- `frontend/vercel.json` — the same rewrites as a zero-auth fallback, used when
  `BACKEND_ORIGIN`/`EDGE_PROXY_AUTH` are unset.
- `frontend/lib/api.ts` — `API_BASE` is `''` in production; the production bundle
  is same-origin by construction and `scripts/check_api_baseurl.sh` fails the
  build if it is not.

A `Set-Cookie` on the proxied response is therefore evaluated by the browser
against the **original** request URL (`www.torrentcdn.store`), not against
`torrent-cdn.onrender.com`. Consequences the implementation must respect:

| Attribute | Value | Why |
|---|---|---|
| `Domain` | **omitted** | A `Domain=torrentcdn.onrender.com` or `.onrender.com` value does not suffix-match `www.torrentcdn.store` and the browser drops the cookie. Omitting `Domain` also keeps it off `hls.torrentcdn.store`, which has no business holding a session. |
| `Path` | `/` | Required by the `__Host-` prefix; the app is a single host with API paths, not a sub-path app. |
| `Secure` | set | The only hop is HTTPS (Vercel → Render). Required by `__Host-`. |
| `HttpOnly` | set | The whole point of the finding: unreadable from JS. |
| `SameSite` | `Lax` | Cross-site `POST` from another origin is not sent, which is the primary CSRF defence; `Lax` (not `Strict`) keeps top-level navigation to the app carrying the session so a bookmark/dashboard link does not land logged-out. |
| Name | `__Host-tcdn_session` in production, `tcdn_session` otherwise | `__Host-` forbids `Domain` and requires `Secure`+`Path=/`, which is exactly the shape above. Dev over `http://localhost` is not a secure context for every browser, so dev keeps the plain name. |

Local development is unchanged in shape: the dev frontend calls the backend
directly at `http://localhost:8000` (no proxy), so the cookie is host-`localhost`
and still crosses the `:3000` → `:8000` port difference (cookies ignore ports;
`SameSite=Lax` treats both as the same site). That path needs `withCredentials:
true` and the existing CORS `allow_credentials=True` (already set in
`backend/app/main.py`).

## 3. Flows, one by one

Current behaviour, read from `backend/app/routes/auth.py`:

- `POST /auth/register` (line 312) mints `access_token` in the response body.
- `POST /auth/login` (line 557) returns either `{mfa_required, mfa_token,
  needs_setup}` or `{access_token, token_type}`.
- `POST /auth/mfa/confirm` (line 1311) is the only place `remember_me` is
  honoured: `_REMEMBER_ME_MINUTES` = 14 days, otherwise
  `settings.jwt_expire_minutes` (24 h), and it returns `expires_in`.
- `POST /auth/logout` (line 1060) parses the raw `Authorization` header itself to
  recover the `jti` and writes `token_block:{jti}` to Redis.
- **There is no refresh endpoint and no refresh token anywhere** (verified by
  searching `app/routes/auth.py` and `frontend/lib/api.ts` for
  `refresh`). "Token refresh" in this plan therefore means *re-authentication
  only*; §3.5 is a decision, not a rename.

### 3.1 Login

`login` gains a `Response` parameter and, when the flag is not `off`, calls
`set_session_cookie(response, token, remember=False)`.

- **`dual`** (rollout step 1): the body keeps `access_token` **and** the cookie is
  set. Old JS keeps working; new JS stops storing the token because the body also
  carries `"session": "cookie"`.
- **`cookie`** (rollout step 3): the body omits `access_token` and returns
  `{"token_type": "cookie", "expires_in": <seconds>}`. Nothing usable is exposed
  to JS.
- The MFA gate is unaffected: when a second factor is required the response is
  still `{mfa_required, mfa_token, needs_setup}` with **no cookie**, because the
  password half is not a session. This boundary is what keeps V-07's fix intact.

**Gap this plan closes (decided):** `UserLogin` (`backend/app/models.py:44`) has
no `remember_me` field — a non-MFA login is always `jwt_expire_minutes`. The
flag-on login path **adds `remember_me: bool = False`** on `UserLogin` and applies
the same `_REMEMBER_ME_MINUTES` cap `mfa_confirm` already uses. Today the
frontend only sends `remember_me` to `/auth/mfa/confirm`; the modal sends it to
login too.

### 3.2 Logout

- The cookie is cleared with `Set-Cookie: <name>=; Max-Age=0; Path=/; Secure;
  HttpOnly; SameSite=Lax` (plus the `__Host-` name), on **every** logout call,
  including the flag-off path so a stale cookie from a previous dual-mode rollout
  cannot linger.
- The `jti` blocklist must learn the second credential source: today only the
  header is read. New helper `session_token_from_request(request)` returns
  `Authorization`'s bearer if present, else the cookie. The blocklist write and
  the `_REMEMBER_ME_MINUTES`-shaped TTL logic stay as they are.
- Logout is a mutating cookie-authenticated request, so it requires CSRF (§6).
  This is a behaviour change for cookie clients only.

### 3.3 Remember-me

Nothing about the second factor changes: `remember_me` still only extends a
session that already passed TOTP. Cookie form: `Max-Age` = 1 209 600 (14 d) when
remembered, **no `Max-Age`** (session cookie, dies with the browser) when not.
`frontend/lib/auth.ts`'s `REMEMBER_TTL_MS` mirror becomes dead code under cookie
mode and is deleted in phase 4, not before — the `Authorization` path still needs
it.

### 3.4 MFA

- `/auth/mfa/setup` and `/auth/mfa/enable` accept the short-lived `mfa_token`
  (`decode_mfa_token`) or a session. Under cookie mode the *session* branch also
  accepts the cookie, so the dashboard enrollment flow works with no JS token.
  The `mfa_token` is a body/header credential only — **never a cookie**, so the
  "MFA half-session cannot authenticate as a session" invariant (enforced in
  `decode_access_token`, which rejects `mfa_pending`) is untouched.
- `/auth/mfa/confirm` sets the cookie on success with the right `Max-Age`, and
  keeps returning `backup_codes_remaining` in the body (display-only data).
- `revoke_user_sessions` / `security_stamp` rotation already kills every
  pre-existing token; a cookie is just a container for the same JWT, so
  post-MFA rotation invalidates the cookie identically. No change.

### 3.5 Token refresh — decided: out of scope

There is no refresh today: a session ends at `exp`. The cookie does not change
that, and it stays that way — a fixed expiry, confirmed. Adding refresh tokens
would be a separate design (rotation, reuse detection, a new revocation table)
and is out of scope for V-15. What cookie mode does cheaply instead:
`sessionStorage`'s "token dies with the tab" property is reproduced by a session
cookie, and "remember me" by `Max-Age`.

## 4. Cross-origin matrix

| Host pair | What happens under cookie mode |
|---|---|
| `https://www.torrentcdn.store` → same-origin Vercel proxy → Render | **Supported.** The only production path. Cookie bound to `www.torrentcdn.store`, `SameSite=Lax`, CSRF enforced. |
| `https://torrentcdn.store` (apex) | 308-redirects to `www` (no page is served from it; `backend/scripts/check_domains.sh` enforces this and `main.py`'s CORS comment records why the apex is not allow-listed). A redirect preserves the method under 308, and the cookie is set on the redirected-to host. No extra work. |
| `https://torrent-cdn.vercel.app` (Vercel alias, present in the CORS allow-list) | Different registrable domain: a cookie set by `www` is **not** sent. **Decided: 301 to `https://www.torrentcdn.store` before cookie mode** — see §4.1. Until the redirect is live this host works on the `Authorization` path under `dual` only. |
| `https://torrent-cdn.onrender.com` (Render, direct) | API clients only, `Authorization` header. A browser that lands there gets a host-only cookie for `onrender.com`; that is not a supported browser path (the production bundle is same-origin by construction). The CSRF middleware still gates mutations on it, so the direct origin cannot become a bypass. |
| `https://hls.torrentcdn.store` (live edge) | Never receives the cookie (host-only). Live playback tokens are separate, per-playback credentials (`Authorization` on the HLS path) and are unchanged. |
| `http://localhost:3000` → `http://localhost:8000` (dev) | Supported with `withCredentials`; plain cookie name (not `__Host-`); CSRF still enforced when the cookie is the credential. |

Vercel previews: `render.yaml` creates no preview environments and
`frontend/vercel.json` sets no preview config, so there is no third host to
support; if previews are ever enabled, they must run with the flag `off`.

### 4.1 The `torrent-cdn.vercel.app` 301 — what depends on the host

Decided: redirect it with a 301 to `www.torrentcdn.store` **before** `cookie`
mode, and only once nothing depends on it. What I found in this repo (searched
`backend`, `frontend`, `.github`, `scripts`, `docs` for the literal host):

| Where | Use | Blocks the 301? |
|---|---|---|
| `backend/app/main.py:283` | CORS allow-list entry | No — drop it in the redirect PR, after the redirect is live |
| `render.yaml:26` (`CORS_ORIGINS`) | same list | No — same PR |
| `backend/app/config.py:99` (`TRUSTED_HOSTS` default) | `*.vercel.app` wildcard | No — narrowing it is a separate, deliberate change |
| `frontend/torrentcdn-integration.html` | embed snippet with `data-api-url="https://torrent-cdn.vercel.app"` | No — **gitignored** local draft, not shipped |
| `frontend/public/sdk.js` | `isValidApiUrl()` accepts only `www.torrentcdn.store`, the apex and R2 hosts | **No — the SDK already rejects the alias** and falls back to `www`, so no tracked embed can be calling the API on it |
| `frontend/e2e/helpers.mjs` | `BASE` defaults to `https://www.torrentcdn.store` | No |
| CI probes | no workflow or script references the alias | No |

So nothing **in the repository** blocks the 301. What is not verifiable from here:
embeds already deployed on customer pages that load `/sdk.js` from the alias (a
301 keeps those working) or that call the API on it (already rejected by the
validator), and bookmark/dashboard links. Pre-check before the flip: Vercel
request logs for the alias over the last 30 days, grouped by path — if `/sdk.js`
dominates, the redirect is safe; if API paths appear, find the caller first.

## 5. Which functions change

### Backend

| File | Change |
|---|---|
| `backend/app/auth.py` | `security = HTTPBearer()` → `HTTPBearer(auto_error=False)` so a missing header is not an immediate 403; `get_current_user_id` / `get_optional_user_id` resolve the credential as *header first, then cookie*; `tcdn_` detection stays on the header credential only (a cookie value starting with `tcdn_` is not an API key); `get_current_user_id_jwt_only` keeps refusing `tcdn_` keys and gains cookie support so admin money endpoints still work for the browser; new `SESSION_COOKIE_NAME`, `set_session_cookie()`, `clear_session_cookie()`, `session_token_from_request()`. `decode_access_token`, `create_access_token`, `revoke_user_sessions`, `_token_revoked_by_password_change`, `_enforce_email_verified` are **unchanged** — the cookie carries the same JWT. |
| `backend/app/routes/auth.py` | `register`, `login`, `mfa_confirm` take `Response` and set the cookie; `login` gains `remember_me` (§3.1); `logout` uses `session_token_from_request` and always clears the cookie. `UserLogin` in `backend/app/models.py` gains `remember_me: bool = False`. |
| `backend/app/csrf.py` (new) | Origin/Referer allow-list check, double-submit comparison (constant-time), and the request predicate "is this authenticated by cookie?" — one implementation for the middleware and the tests. |
| `backend/app/main.py` | Registers the CSRF middleware; CORS gains `expose_headers=[]` (not needed) and keeps `allow_credentials=True`. |
| `backend/app/config.py` | `auth_cookie_mode: Literal["off","dual","cookie"] = "off"`, `csrf_trusted_origins` (defaults to `app_url` host + the CORS list), `session_cookie_name`, and a boot gate: `cookie` mode refuses to start when `APP_URL` is not `https`. |

### Frontend

| File | Change |
|---|---|
| `frontend/lib/auth.ts` | `saveToken` / `saveRememberedToken` / `getToken` / `removeToken` learn a third state — "cookie session, no JS token". In cookie mode `getToken()` returns `null` and `isLoggedIn()` is backed by an `auth/me` probe or a non-secret `tcdn_session_hint` marker, **not** by the httpOnly cookie (JS cannot read it). `REMEMBER_TTL_MS` and the localStorage branch survive only for the `Authorization` path and are deleted in phase 4. |
| `frontend/lib/api.ts` | `withCredentials: true`; request interceptor attaches `X-CSRF-Token` (read from the `tcdn_csrf` cookie) to non-GET requests and stops attaching `Authorization` when there is no stored token; the 401 interceptor's `removeToken()` also clears the CSRF cookie and must not loop on `/auth/me` under cookie mode (a 401 there now means "no session", which the login screen already handles). The presigned **XHR PUT to storage** is cross-origin and must stay credential-free — it already is; the chunked-upload path goes through axios and therefore needs the CSRF header. |
| `frontend/app/**/AuthModal` (the one component that calls `saveRememberedToken`, found via that call site) | Send `remember_me` on login as well as on `mfa/confirm`; do not persist anything in cookie mode. Exact path to be confirmed at implementation time — the call sites are the contract, the file moves are not. |
| `frontend/e2e/helpers.mjs` | A `seedSession()` that can install either a token (today) or a cookie + CSRF pair, driven by an env var, so suites can run in both modes. |

`frontend/proxy.ts` and `frontend/vercel.json` need **no change** — they already
copy headers both ways. That is a claim I read from the source, not one a test
proves yet; the first staging run under `dual` is what proves it.

## 6. CSRF model

- **Scope:** mutating methods (`POST`/`PUT`/`PATCH`/`DELETE`) whose credential
  came from the cookie. A request with an `Authorization` header is skipped
  entirely — that is what keeps API clients, `tcdn_` keys, the SDK, `curl` probes
  and every existing e2e suite (they seed a Bearer token) working unchanged.
- **Checks, both required:** (a) `Origin` (falling back to `Referer`) must be in
  the allow-list — `www.torrentcdn.store`, the configured `APP_URL` host, plus
  `localhost` in dev; absent `Origin` on a cookie-authenticated mutation is a
  rejection, not a pass; (b) `X-CSRF-Token` must equal the `tcdn_csrf` cookie,
  compared in constant time.
- **Token shape:** random 32 bytes at login/MFA-confirm, `Set-Cookie:
  tcdn_csrf=<value>; Path=/; Secure; SameSite=Lax` **without** `HttpOnly` (the
  frontend must read it), and the value is also returned in the login body so a
  first-page client can prime it. Name: `__Host-tcdn_csrf` in production, plain
  `tcdn_csrf` in dev — the `__Host-` prefix constrains `Secure`, `Path=/` and the
  absence of `Domain` (not `HttpOnly`), so it applies to this cookie exactly as
  it does to the session cookie.
- **No exemptions.** Decided: the Origin/Referer check is mandatory on every
  cookie-authenticated mutating request, with no allow-list of routes. The
  distinction that makes this safe is the credential, not the path: webhooks
  (`/billing/webhook`-class, Posta, MediaMTX hooks) and the API-key surfaces
  (`/v1/*`, `/api/ai/*`) are authenticated by a signature or an API key and are
  therefore never *cookie-authenticated*, so they are not exempted — they are
  outside the model by construction. A route that is reachable **both** ways
  (browser and signature) would need the check for the cookie case, and no such
  route exists today; if one is added, it inherits the check.
  `/auth/logout` is protected like every other cookie mutation.
- **Recent-MFA gate on money.** Decided: money and payout actions accept the
  cookie (the admin UI keeps working) but additionally require an MFA
  verification **within the last 15 minutes**. That is a second dependency on the
  admin route set (`require_recent_mfa`), backed by an `mfa_verified_at` stamp on
  the session claim — it is a session property, not a new table, and it must be
  rejected when the stamp is absent, not defaulted to "now". This is the one part
  of V-15 that is not CSRF-related and needs its own tests (stale stamp → 403,
  fresh stamp → 200, API key → 403 before the check is even reached).
- **Why double-submit and not a synchronizer token:** a synchronizer token needs
  server-side per-session state (or an HMAC over `jti` plus an endpoint to fetch
  it after a reload); double-submit needs neither and survives reloads because
  the CSRF cookie is not `HttpOnly`. The tradeoff, stated plainly: double-submit
  does not defend against an attacker who can set cookies on the host (subdomain
  cookie injection), which `__Host-` closes by construction, or against XSS,
  which no CSRF scheme defends against. XSS remains V-15's residual — see §11.
- **What it protects that the JWT path does not:** today a stolen token is needed
  to act; with a cookie, the browser would otherwise act on any cross-site POST,
  including `POST /billing/create-checkout`, `POST /auth/api-key` and
  `DELETE /auth/me`.

## 7. Feature flag

| Setting | Values | Default | Effect |
|---|---|---|---|
| `AUTH_COOKIE_MODE` (backend) | `off`, `dual`, `cookie` | **`off`** | `off`: no cookie is set, no cookie is accepted, CSRF middleware inert (fast-path return), behaviour byte-identical to today. `dual`: cookie set **and** `access_token` still returned/accepted. `cookie`: cookie only; a body token is no longer issued. |
| `NEXT_PUBLIC_AUTH_COOKIE_MODE` (frontend, build-time) | `token`, `auto`, `cookie` | `token` | `token`: today's storage. `auto`: use the cookie iff the login body says `"session": "cookie"` and stop storing the token. `cookie`: never store a token. |

Both default to old behaviour, and either flag alone leaves a working app:
backend `dual` + frontend `token` is a no-op for users, backend `off` +
frontend `cookie` is a hard failure — so the deploy order is fixed (§8).
`cookie` mode refuses to boot when `APP_URL` is not `https` (a cookie the browser
will not store is worse than a clear startup error).

## 8. Rollout order (staging first)

1. **Staging, `dual` + `token`.** Deploy backend first, then frontend. Cookie is
   set, ignored, and logged. Watch `Set-Cookie` presence on `/auth/login`,
   `/auth/mfa/confirm` and the proxy's response headers. No user-visible change.
2. **Staging, `dual` + `auto`.** The frontend stops storing the token and starts
   sending `X-CSRF-Token`. Re-run the mandatory e2e suites (§10) against staging
   plus the Node unit tests (`npm test`) and the backend suite. This is the step
   that proves the proxy carries cookies both ways.
3. **Production, `dual` + `auto`**, after the #71 ops checklist is done and PR
   #74 is merged. Same two-deploy order. Success criteria over **at least 14 days**
   (the longest token lifetime — a shorter window cannot prove the old tokens have
   aged out): no rise in 401s on `/auth/me`, CSRF rejections only from bots
   (logged with the Origin), no `__Host-` cookie rejections in the browser console
   reports.
4. **Production, a frontend release that stops writing localStorage** — shipped
   only after step 3's window, and only once the alias 301 is live. Verified by
   the absence of `torrent_cdn_token` writes in the frontend build, not by
   watching users.
5. **Production, `cookie`.** Body tokens stop being issued. Kept reversible: the
   previous build still accepts a header token, so rollback is a flag flip.
6. **Cleanup PR (separate, not #74):** delete `localStorage` token code, the
   `REMEMBER_TTL_MS` mirror, and the `dual` branch in the backend. Only after
   step 5 has been stable and no client depends on body tokens. Not scheduled
   here.

## 9. Rollback

- **Fast:** set `AUTH_COOKIE_MODE=off` and redeploy the backend. Sessions minted
  as cookies stop being accepted; users re-login and get body tokens again.
  Force a re-login is the cost, and it is bounded by the deploy.
- **Frontend rollback:** redeploy the previous Vercel build (`token` mode). It
  reads localStorage, which was cleared at the first cookie-mode login, so users
  log in again.
- **Partial:** `dual` accepts both, so rolling *back* from `cookie` to `dual`
  restores body tokens without touching the cookie jars.
- **No migration to undo:** no table, no column, no secret rotation. The cookie
  is a transport, so there is no data to reconcile.
- Stale cookies after a rollback are cleared on the next login/logout, and the
  session cookie's `Max-Age`/`exp` bounds them anyway.

## 10. E2E suites that must still pass

Mandatory (the three you named), each run in `token` mode and in `auto` mode
against staging:

| Suite (`frontend/e2e/`) | Why it is in the mandatory set |
|---|---|
| `login-flow.mjs` | Drives the real form: 401 detail, 403 "email not verified", the logged-in navbar. Under cookie mode the session must exist with no `sessionStorage` token. |
| `mfa-flow.mjs` | Password → `/auth/mfa/setup` → computed TOTP → enable → pre-MFA session rotated out (401) → `/auth/mfa/confirm` → logged in → backup code once → replay fails → disable. This is the flow most at risk: three different credential types (mfa_token, session, cookie) cross it. |
| `api-key-ui.mjs` | Generate → copy → reload shows prefix only → revoke → `tcdn_` key 401s on `/files`. Proves both that the cookie path does not interfere with API-key UI and that `tcdn_` stays header-only. |

Also must pass, because they authenticate or upload through the same client:

- `upload-direct.mjs`, `upload-fallback.mjs`, `finalize-retry.mjs` — presign and
  chunked upload carry the credential; the chunked path needs the CSRF header.
- `admin-noselect.mjs` — uses `E2E_ADMIN_TOKEN` (a Bearer token); must keep
  working with the flag on, which is the regression check for
  `get_current_user_id_jwt_only`.
- `last-backup-code.mjs`, `auto-seed.mjs`, `visual-pass.mjs` — they seed a
  session (`sessionStorage`) through `helpers.mjs`; the helper must gain the
  cookie/CSRF seeding or they fail for the wrong reason.

Not required to change: `embed-*`, `p2p-two-peer`, `ai-*`, `local-proxy` (no
session cookie; embeds are unauthenticated by design, V-09).

## 11. What this does **not** fix

- **XSS.** `HttpOnly` stops exfiltration, not use: script running on the page can
  still call the API as the user for as long as the tab is open, CSRF token
  included. V-15's XSS half is mitigated by CSP (nonce-based, `strict-dynamic`,
  no `unsafe-inline` for scripts) — not eliminated. This document must not be
  read as "XSS is solved".
- **Revocation without Redis.** The `jti` blocklist is Redis-only; without Redis
  logout is a no-op and only `security_stamp` rotation (password reset, MFA
  change) ends a session early. A cookie does not add a denylist.
- **A second cookie jar** on `torrent-cdn.vercel.app` if that host is kept
  (§4/§12).
- **Time-to-implement.** Three credential types, a middleware, two flags and
  twelve e2e suites is not a one-commit change; the estimate is 4–6 focused
  commits behind one flag, each with its negative authz test.

## 12. Decisions (settled 2026-11-15)

All six questions are answered; the plan above is written against these.

1. **`torrent-cdn.vercel.app`** → **301 to `www.torrentcdn.store`** before cookie
   mode. Dependency check and the residual unknowns: §4.1.
2. **Admin money endpoints** → **accept the cookie**, with the CSRF
   Origin/Referer check mandatory and no exemptions, **plus a recent-MFA
   requirement (within 15 minutes)** for money and payout actions (§6). The
   `tcdn_` refusal remains the security property.
3. **`remember_me` on `UserLogin`** → **added, default `false`**, with the same
   14-day cap the MFA path already applies (§3.1).
4. **Refresh tokens** → **out of scope**, fixed expiry (§3.5).
5. **Dual-mode duration in production** → **at least 14 days** (the longest
   token lifetime), then a frontend release that stops writing localStorage,
   then flip to `cookie`. Each flip has a one-command rollback (`off`).
6. **`__Host-` prefix** → production only; plain names in dev (§2).

### Needs a dashboard check (cannot be settled from the repo)

- **Current sessions in the wild:** how many devices hold a 14-day token on the
  flip day. Not readable from here; it decides how many forced re-logins the
  `cookie` flip causes.
- **Vercel request logs for the alias** (§4.1) before the 301.
- **Traffic on `torrent-cdn.vercel.app` from outside our own frontend.** If it is
  zero, the redirect can precede everything else in this plan.

## 13. Out-of-order risk, stated

This plan is strictly after #71 for one reason: `get_current_user_id_jwt_only`
changes shape here (cookie support), and #71 is what makes admin authority
JWT-only. Merging the cookie work first would mean two different admin dependency
models live at once — the exact failure mode #71 exists to end.
