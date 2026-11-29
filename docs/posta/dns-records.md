# DNS for torrentcdn.store — Posta email infrastructure

**Nothing in this file has been applied.** No DNS record was changed by this
integration. Every value below is either a literal from Posta's own domain API
response or an explicit `<placeholder>` that must be read from a dashboard after
deployment. **Do not invent a DKIM value or a verification token.**

Provider of record: **Namecheap** (`dns1/dns2.registrar-servers.com`).
DNS does not need to move; Posta does not require Cloudflare, and nothing here
uses Cloudflare-specific records.

---

## 1. Read this first: three different things use DNS

| | What it does | Records involved |
|---|---|---|
| **Inbound mail** | Lets the world deliver `support@`, `hello@`, `billing@`, `security@`, `partnerships@`, `abuse@` **to us** | `MX` (+ `A`/`AAAA` for the mail host) |
| **Outbound mail** | Lets our mail **leave** and be trusted rather than spam-foldered | `SPF` (TXT), `DKIM` (TXT or CNAME), `DMARC` (TXT) |
| **Domain verification** | Tells Posta's database that we own the domain, and that its SPF/DKIM/DMARC checks pass | Ownership `TXT` + the same SPF/DKIM/DMARC records |

They are independent: a domain can receive perfectly while its outbound mail
fails DMARC (that was this domain's state — see §5). Posta's console shows four
separate ticks (`ownership_verified`, `spf_verified`, `dkim_verified`,
`dmarc_verified`), which is why "domain verified" alone proves nothing about
delivery.

## 2. Current live state (verified 2026-10-20, recorded in `docs/email-setup.md`)

| Record | Value now | Consequence |
|---|---|---|
| `MX @` | `10 mx1.improvmx.com`, `20 mx2.improvmx.com` | Inbound goes to **ImprovMX** (forwarding only, no storage) |
| `TXT @` | `v=spf1 include:spf.improvmx.com ~all` | Only ImprovMX may send as the apex |
| `TXT resend._domainkey` | `p=MIGfMA0GCSq…` | Resend DKIM is live → transactional mail signs correctly |
| `TXT send.torrentcdn.store` | `v=spf1 include:amazonses.com ~all` | Resend's return-path domain |
| `MX send.torrentcdn.store` | `10 feedback-smtp.eu-west-1.amazonses.com` | Resend bounce handling |
| `TXT _dmarc` | `v=DMARC1; p=none;` | Monitor only, **no `rua=`** → no reports collected |

## 3. Records to add — exact shapes

Posta returns these four from `POST /api/v1/workspaces/current/domains` after you
register the domain. The **values are placeholders until that call is made**; the
records' *shape* is fixed by Posta and is reproduced here verbatim from its
documentation.

### 3.1 Ownership verification — proves you control the zone

| Type | Host | Value | TTL |
|---|---|---|---|
| TXT | `@` (`torrentcdn.store`) | `posta-verification=<verification_token>` | 300 |

`<verification_token>` is generated per domain by Posta and shown in
**Domains → your domain → DNS records**. Never guess it.

### 3.2 Inbound — MX to the Posta listener

| Type | Host | Value | Priority | TTL |
|---|---|---|---|---|
| A | `mail.torrentcdn.store` | `<public IP of the Posta host>` | — | 300 |
| MX | `@` | `mail.torrentcdn.store` | 10 | 300 |

- `mail.torrentcdn.store` is a **proposal** (matching `WEB_INBOUND_HOSTNAME` in
  `deploy/posta/.env.example`). It is not configured today; create the A record
  when the host exists.
- Port 25 must reach Posta's SMTP listener: publish `2525` and forward
  `25 → 2525` at the firewall, or run the listener on 25 directly. This is an
  **edge decision**, not a compose change, and it is why the stack publishes
  only loopback ports.
- **The existing ImprovMX MX records must be removed** — a domain has exactly
  one inbound destination, and MX priority does not merge providers; it
  degrades to whichever answers first. Removing them stops ImprovMX forwarding
  to Gmail. If forwarding must continue in parallel, keep ImprovMX as a
  *lower-priority* MX (e.g. Posta at 10, ImprovMX at 50) and accept that mail is
  only stored in Posta when its host is up. **Decide this before touching MX.**

### 3.3 SPF — one record, and only one

| Type | Host | Value | TTL |
|---|---|---|---|
| TXT | `@` | see merged value below | 300 |

A domain must have **exactly one** `v=spf1` TXT record. Two records = permerror
and both senders fail. So the existing apex record is **edited, not added to**:

```
; if ImprovMX still sends (dual-MX plan above)
v=spf1 include:_spf.posta include:spf.improvmx.com ~all

; if Posta replaces ImprovMX entirely
v=spf1 include:_spf.posta ~all
```

`include:_spf.posta` is Posta's documented value. Keep `~all` (soft-fail) until
both senders are confirmed, then consider `-all`.

> Outbound path note: Posta delivers by handing the message to a configured
> SMTP relay (`POSTA_SYSTEM_SMTP_*`, or a workspace SMTP server added in the
> dashboard). If that relay is Resend's SMTP endpoint, Resend's own return-path
> domain (`send.torrentcdn.store`, already `include:amazonses.com`) continues to
> carry SPF alignment, and the apex record can stay as it is today. Confirm which
> component signs DKIM before assuming either.

### 3.4 DKIM — Posta-managed key via CNAME

| Type | Host | Value | TTL |
|---|---|---|---|
| CNAME | `posta._domainkey` | `posta._domainkey.posta` | 300 |

This is Posta's documented managed-DKIM layout: the key is rotated on Posta's
side, so there is **no key material for us to write down or invent**. If the
outbound relay signs instead (e.g. Resend), publish *that* provider's TXT record
at its own selector and keep the existing `resend._domainkey` untouched.

**A DKIM record is only proven by a signed message.** After the first real
send, check `DKIM: PASS` with `d=torrentcdn.store` (Gmail → Show original, or
mail-tester.com). A `dkim_verified: true` tick in Posta means the *record*
resolves, not that mail is signed.

### 3.5 DMARC — add reporting

| Type | Host | Value | TTL |
|---|---|---|---|
| TXT | `_dmarc` | `v=DMARC1; p=none; rua=mailto:dmarc@torrentcdn.store; adkim=r; aspf=r; pct=100` | 300 |

Replace the existing `p=none;` record. `rua=` is the only way to learn that
something broke. Stay at `p=none` for at least a week of real traffic, then
`p=quarantine`, then `p=reject`. Jumping to `p=reject` first is how legitimate
mail starts bouncing.

`dmarc@torrentcdn.store` must exist as a mailbox/alias, or reports are dropped.

## 4. Records that must NOT be touched

| Record | Why |
|---|---|
| `resend._domainkey` | Live DKIM for the transactional path |
| `send.torrentcdn.store` (TXT + MX) | Resend return-path; deleting it breaks bounces |
| `A @`, `CNAME www` | The Vercel site |
| `google-site-verification` | Search console |
| `_dmarc` without `rua=` → replaced in §3.5 | ⚠ the only intentional edit to an existing record |

## 5. Order of operations (safe sequence)

1. Deploy Posta, log in, create the API key — **no DNS yet**.
2. Register `torrentcdn.store` in Posta → copy `verification_token` → add the
   ownership TXT → verify ownership only.
3. Add/merge **SPF** (§3.3) and add **DKIM** (§3.4). Verify both in Posta.
4. Add **DMARC** with `rua=` (§3.5). Verify.
5. Send a real message through Posta and confirm `SPF/DKIM/DMARC: PASS` at the
   receiver **before** changing MX. Outbound and inbound fail independently —
   fixing MX first hides outbound problems behind a successful inbound test.
6. Only then change **MX** (§3.2), and confirm a real message to
   `support@torrentcdn.store` lands in Posta's Inbound view.
7. Confirm the backend received the `email.inbound` webhook (`202`, log line,
   admin notification) and that `GET /api/internal/mail/health` is healthy.

## 6. Verification commands

```bash
dig +short MX torrentcdn.store
dig +short TXT torrentcdn.store            # exactly ONE v=spf1 record
dig +short CNAME posta._domainkey.torrentcdn.store
dig +short TXT _dmarc.torrentcdn.store
dig +short A mail.torrentcdn.store
```

Then a real round trip (the only proof that matters):

```bash
# outbound: from the Posta dashboard to an external mailbox, then inspect headers
# inbound:  from an external account to support@torrentcdn.store
```

## 7. Rollback

DNS rollback is per-record and independent:

| Broken | Rollback |
|---|---|
| Outbound authentication | Restore the previous SPF/DKIM/DMARC values; Resend's records are untouched throughout |
| Inbound | Re-add the ImprovMX MX records (keep a copy before editing) |
| Everything | Point `MAIL_PROVIDER=resend` on the backend — transactional mail returns to Resend with no DNS change needed |

Keep the pre-change zone export (`Advanced DNS → Export`) next to this file
before the first edit.

---

## 8. MX: ImprovMX vs Posta — the two architectures, and what each costs

Today: `MX @ → mx1/mx2.improvmx.com` (forwarding only, no storage, no auth of
its own). TorrentCDN has **exactly one** inbound destination per domain; MX
priority is a failover order, not load balancing and not a merge.

### Option A — Posta becomes the inbound server

```
sender → MX(10) mail.torrentcdn.store → Posta inbound listener (:2525 behind :25)
       → stored in Posta (raw .eml + attachments)
       → email.inbound webhook (HMAC) → TorrentCDN backend → admin notification
```

- **Gains:** mail is stored and readable, six addresses work without per-address
  accounts, delivery is verified end-to-end, and the webhook gives the app a
  single, signature-checked intake.
- **Costs:** you now operate the inbound path. Port 25 must be reachable, the
  host must be up, and mail sent while it is down is retried (or bounced) by the
  sender — ImprovMX at least queued for you.
- **Loses:** ImprovMX's forwarding to Gmail stops working the moment its MX
  records are removed. If that forwarding is part of daily operations, this is
  the real cost, not the DNS edit.

### Option B — ImprovMX stays primary

```
sender → MX(10) mx1.improvmx.com → your existing forwarding destination
```

- **Gains:** nothing changes; inbound survives any Posta outage.
- **Costs:** Posta's inbound is unused, so `support@` etc. never reach the
  backend, the HMAC webhook path is dead code in production, and there is no
  stored copy of inbound mail.

### Dual-MX — why it is not a free lunch

Running Posta at 10 and ImprovMX at 50 does **not** duplicate mail. A sender
picks by priority and will normally only fall through if the higher-priority
host is unreachable at connect time. The result is that mail lands in one place
or the other depending on transient conditions — some messages stored in Posta,
some forwarded, none reliably in both. If both are configured, expect
inconsistent intake and no clean audit trail.

**Recommendation:** run Option B until outbound authentication is proven (§5
steps 2–5), then switch fully to Option A in one step, keeping the ImprovMX
records in the pre-change zone export so rollback is a paste. Do not run dual-MX
for this workload. If Gmail forwarding must survive, replace it deliberately
with a Posta-side forwarding rule rather than a second MX.

## 9. SPF: the 10-lookup budget

SPF allows at most **10 DNS lookups** (`include`, `a`, `mx`, `ptr`, `exists`,
`redirect`) per evaluation. Exceeding it returns `permerror` and the message
fails SPF entirely — worse than having no record at all.

| Sender in the chain | Lookups consumed |
|---|---|
| `include:spf.improvmx.com` | 1 for the include + whatever ImprovMX's own record contains |
| `include:_spf.posta` | 1 for the include + Posta's own record |
| `include:amazonses.com` (if ever merged into the apex) | 1 + Amazon's nested includes |

Rules to keep this safe:

1. **One `v=spf1` record at the apex.** Editing is the only correct operation;
   adding a second record is a guaranteed `permerror`.
2. **Drop senders you no longer use** instead of stacking includes. After the
   migration, if Posta relays through a provider that already authorises the
   apex, do not also keep the old include "just in case".
3. **Count before editing:** `dig +short TXT torrentcdn.store`, then walk each
   include by hand and total the lookups. If the total would exceed 10, remove a
   sender or move one to a subdomain.
4. **Prefer a subdomain for extra senders.** `send.torrentcdn.store` already
   carries Resend's return-path with its own SPF — that is the pattern to reuse.
5. `~all` while migrating, `-all` only once every legitimate sender is covered
   and has been observed passing for a week.

## 10. DMARC: staged rollout with a stopping condition

| Stage | Record | Exit condition |
|---|---|---|
| 0 (today) | `v=DMARC1; p=none;` | no `rua=` → you are collecting nothing |
| 1 | `p=none; rua=mailto:dmarc@torrentcdn.store; adkim=r; aspf=r; pct=100` | 7 consecutive days of reports with **zero** legitimate failures |
| 2 | `p=quarantine; pct=25` → `pct=100` | reports show only known-bad senders failing |
| 3 | `p=reject` | a full week at `p=quarantine; pct=100` with no legitimate mail quarantined |

Alignment matters more than the policy: SPF passes only if the *envelope*
domain aligns with the From header (`aspf=r` = relaxed, subdomains count); DKIM
passes only if `d=` aligns (`adkim=r`). A message can pass SPF and still fail
DMARC if the envelope domain is a provider's bounce domain that does not align —
this is exactly why a relay's return-path domain must be a subdomain you
control (`send.torrentcdn.store`), not a shared provider domain.

**Never jump to `p=reject`** on a domain with existing senders you have not
inventoried; a `p=none` week with `rua=` is the only way to learn what is
actually sending as the apex.

## 11. What the live test observed (2026-11-14)

Recorded from a real Posta 0.20.1 send through a local STARTTLS sink, so these
are observations, not documentation claims:

- The delivered message carried `Return-Path`, `Message-ID`, `Date`,
  `MIME-Version`, `multipart/alternative` and `X-Mailer: Posta/0.20.1`.
- It did **not** carry a `DKIM-Signature` header — because no domain was
  registered/verified yet. Posta signs only when it has a key for the sending
  domain. This is why §3.4 is a prerequisite for `DKIM: PASS`, not a formality.
- The message was addressed `From: TorrentCDN <notifications@torrentcdn.store>`
  while the envelope sender was `notifications@torrentcdn.store` — aligned, so
  once DKIM exists this configuration satisfies DMARC relaxed alignment.
- Posta's own transactional notifications were delivered through the *platform*
  workspace relay, while API sends from the admin workspace used the relay
  attached to that workspace (see `docs/posta/smtp.md` §3). Both arrived, which
  is why the workspace relay must be configured and not just the env defaults.

