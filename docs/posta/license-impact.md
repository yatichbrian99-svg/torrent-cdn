# Posta licence-impact note (technical, not legal advice)

Read 2026-11-14 from the upstream repository. Sources:

- `LICENSE` — GNU AGPL v3
- `LICENSING.md` — open-core split, quoted below
- `internal/enterprise/LICENSE.md` — commercial terms
- SPDX identifiers in every source file

**This is a technical analysis for engineers and operators, not a legal
conclusion. Counsel must review anything that reaches a customer.**

## What Posta is licensed under

Posta is **open-core**:

| Part | Licence |
|---|---|
| Everything except `internal/enterprise/**` | **AGPL-3.0-or-later** |
| `internal/enterprise/**` + files carrying the Enterprise header | Posta Enterprise License (commercial) |

Upstream states the split plainly:

> Posta is licensed under the GNU Affero General Public License, version 3 or
> (at your option) any later version. [...] The AGPL's network clause
> (section 13) applies: if you run a modified Posta and let people use it over
> a network, you must offer them the complete source of your modified version
> under the AGPL. Running Posta unmodified, or for your own internal use,
> imposes nothing beyond the usual AGPL terms.

The published `jkaninda/posta` images are built with the `enterprise` tag: they
run as **Posta Community** until a licence is installed (`POSTA_LICENSE` /
`POSTA_LICENSE_FILE`, or Admin → License). Licence verification is offline — no
phone-home. With no licence, Enterprise features are locked; sending and
receiving mail are explicitly **not** gated on a licence. Our stack installs no
licence, so it runs Community-only, which is what this integration relies on.

## How the five scenarios map to this deployment

| Scenario | What TorrentCDN is doing | Obligation (technical reading) |
|---|---|---|
| **Unmodified self-hosted use** | Running `jkaninda/posta` as published, no source changes, no Enterprise licence | AGPL §13 is not triggered — we are not distributing or modifying. Keep the stack's `LICENSE`/`NOTICE` available in `deploy/posta/` for completeness. |
| **Modified deployment** | Any patch to Posta source, or a custom image build | AGPL §13 applies as soon as **network users** interact with the modified program: the complete corresponding source of *our modified version* must be offered to those users. This is the boundary to watch — a one-line patch to a compiled Go binary is still a modification. |
| **Internal use only** | Posta serves TorrentCDN's own mailboxes and transactional mail; no customer logs into Posta | Internal use is the reason the AGPL is workable here. If only our staff ever touch the dashboard, §13's "users interacting over a network" is arguably not engaged. **Flagged for legal review**: "internal" is doing work in that sentence, and the definition of *user* is not ours to make. |
| **Offering the functionality to customers** | A customer-facing mail API or support inbox, i.e. TorrentCDN resells Posta's capability | This is the highest-risk case: it looks like offering the modified program's functionality over a network, which pulls in §13 for the whole combined work. **Must be reviewed before shipping.** Today's design avoids it: no customer calls Posta, and the backend only uses Posta as an outbound transport. |
| **Distributing modified binaries or source** | Shipping a Posta image or fork to customers/partners | AGPL §4–§6: full corresponding source, notices preserved, licence text included, and no additional restrictions on the covered code. |

## What this integration deliberately does to keep obligations small

1. **No Posta source is vendored.** `deploy/posta/` holds only compose and

   ```
   .env.example`; the image is pulled from upstream. No fork, no patch, no
   custom Dockerfile — the "modified deployment" row stays empty.
   ```

2. **No customer touches Posta.** The dashboard is loopback-published and
   staff-only. TorrentCDN's users get email *from* the platform; they never
   interact with Posta itself.
3. **TorrentCDN's own code stays clean-room.** `backend/app/mail/` is our code
   talking to a documented HTTP API. It contains no Posta source, so linking is
   never in question — the two programs are separate works communicating over a
   network (Posta's API), which is the standard AGPL boundary.
4. **Enterprise features are unused.** We install no licence and call none of
   the Enterprise endpoints, so the commercial terms do not apply.

## Flagged for legal review (do not treat as settled)

- **"Internal use" boundaries.** Whether staff-only dashboard access keeps §13
  dormant.
- **Network separation sufficiency.** Whether an AGPL programme behind a
  loopback port, driven only by our backend, is a separate work — the common
  reading is yes; it is still a judgement call.
- **Future support-portal plans.** If `support@` ever becomes a customer-facing
  ticket UI rendered from Posta data, re-run this analysis first.
- **Enterprise features.** Enabling any licensed feature needs a commercial
  conversation with the Posta maintainers, not just a config change.

## Operational record

- Posta version deployed: pin it in `POSTA_IMAGE` (currently `latest`) and
  record the digest here when it is first deployed in production.
- No modifications: keep it true. Any local patch invalidates the "unmodified"
  row above and must be recorded, with its source offered per §13.
- Licence files to keep alongside the deployment: `LICENSE` and `NOTICE` from
  the pinned release.
