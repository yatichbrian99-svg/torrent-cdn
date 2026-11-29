# Mailbox and address configuration (`@torrentcdn.store`)

## 1. What Posta actually models (verified in v0.20.1 source)

There are **no mailbox or alias objects** in this release. Grepping the source
tree for mailbox/alias models returns nothing; what exists is:

- `domains` — with independent flags `ownership_verified`, `spf_verified`,
  `dkim_verified`, `dmarc_verified`
- `inbound_emails` — every accepted message, one row each, tagged with the
  workspace and domain
- `smtp_servers` — *outbound* relay credentials only

The inbound service accepts a message if the **recipient's domain is verified**
(`resolveDomain`); an unverified domain is rejected with `recipient domain is not
verified`. It is therefore **capture-all per verified domain**: any local part
that reaches the listener on a verified domain is accepted and stored.

## 2. Consequence for the six addresses

```
support@hello@billing@security@partnerships@abuse@torrentcdn.store
        │
        └─ all land in Posta's inbound store (one inbox, one domain)
             │
             └─ email.inbound webhook → backend/app/mail/inbound.py
                  └─ allowlist: these six + @torrentcdn.store only
                       └─ category routing (CATEGORY_MAILBOXES) → admin notification
```

So the simplest secure model is the one already implemented:

- **one** verified domain,
- **zero** per-address accounts or aliases to create,
- routing decided in our backend, which is the only place that knows what
  `billing@` should do.

Creating a Posta user account per address would add accounts to secure, sessions
to manage, and no routing benefit — do not do it.

`dmarc@torrentcdn.store` (referenced by the `rua=` in
`docs/posta/dns-records.md` §3.5) needs **no** extra configuration for the same
reason: it is just another local part on the verified domain. Until the domain is
verified and MX points at Posta, reports sent there will bounce — so add `rua=`
only together with the MX switch (step 6 of the safe sequence), or point `rua=`
at a mailbox that exists today.

## 3. Per-address verification checklist

Do **not** mark an address as working until the row below is honestly filled in.
Until then the correct status is "configured in code, not yet proven".

| Address | Purpose | Category | Proven |
|---|---|---|---|
| `support@` | customer support intake | `support_acknowledgement` | ☐ |
| `hello@` | general enquiries | `system` | ☐ |
| `billing@` | invoices, payment questions | `billing` | ☐ |
| `security@` | vulnerability reports | `security` | ☐ |
| `partnerships@` | business development | `partnership` | ☐ |
| `abuse@` | abuse/DMCA | `abuse` | ☐ |

How to prove one address (repeat per address, from an external mailbox):

1. Send a plain message to the address.
2. Confirm the message appears in Posta → Inbound (this proves MX + listener +
   domain acceptance for that recipient).
3. Confirm the backend logged the webhook and created an admin notification
   (this proves HMAC, replay guard and routing for that address).
4. Confirm a reply sent to the sender's address leaves through the relay
   (this proves the outbound path is not sinkholed).

Steps 2–4 fail independently. A message stored in Posta with no notification
means the webhook path is broken, not the mailbox.

## 4. Addresses that must never be created

- No `noreply@` **mailbox** — the sender address `notifications@torrentcdn.store`
  is an outbound identity only; inbound to it is silently ignored by the
  allowlist, which is the intended behaviour.
- No catch-all that forwards to a personal Gmail address. If mail must reach a
  person, keep ImprovMX (Option B in `docs/posta/dns-records.md` §8) instead of
  building a hidden forward inside Posta.
