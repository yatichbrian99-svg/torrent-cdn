# Backups and disaster recovery — Posta mail data

TorrentCDN's CDN backups cover **public assets**. They do not cover any of this.
Mail data has three separate homes with three separate recovery stories.

## 1. What exists and where it lives

| Data | Location | Loss impact | Recoverable from |
|---|---|---|---|
| Email metadata (queue, status, bounce state) | Posta Postgres (`posta_db_data` volume) | in-flight/scheduled mail is lost; `sent` history is lost | `pg_dump` only |
| Inbound messages (headers, body, raw `.eml`) | Posta Postgres + blob storage | customer mail is lost, irrecoverably | dump + blob copy |
| Attachments | blob bucket `torrentcdn-mail` (or the Posta volume if no S3) | attachments 404 | blob versioning / copy |
| SMTP server rows, domains, templates | Posta Postgres, passwords encrypted with `POSTA_ENCRYPTION_KEY` | relay config lost; must be re-entered | dump **and** the encryption key |
| `deploy/posta/.env` | host file, git-ignored | total rebuild needs new secrets (fine) but the *old* encrypted rows become undecryptable | secret store, **not** this repo |

**Back up `POSTA_ENCRYPTION_KEY` separately from the dump.** A dump restored
without the key gives you rows you cannot decrypt — SMTP passwords become
garbage and delivery stops until every relay is re-entered by hand.

## 2. Frequency and retention

| What | Frequency | Retention | Rationale |
|---|---|---|---|
| Postgres dump | daily | 14 days | a bad migration or an accidental delete is a same-week discovery |
| Postgres dump | weekly | 8 weeks | slower-burning corruption |
| blob bucket | provider-side versioning + daily sync | 30 days | attachments are not re-creatable |
| `.env` / secrets | on every change | as long as the stack exists | see the encryption-key warning above |
| pre-upgrade dump | before every version change | until the next successful upgrade | `docs/posta/version.md` §3 |

Postgres WAL archiving (PITR) is **not** configured by this integration. Daily
dumps give a recovery point of up to 24h. If inbound mail becomes
business-critical, add PITR before claiming tighter RPO.

## 3. Backup commands

```bash
cd deploy/posta

# database (custom format: allows selective restore)
docker compose exec -T posta-db \
  pg_dump -U "${POSTA_DB_USER:-posta}" -d "${POSTA_DB_NAME:-posta}" -Fc \
  > "posta-$(date +%F).dump"

# verify the dump is readable before trusting it
docker compose exec -T posta-db \
  pg_restore -l - < "posta-$(date +%F).dump" | head

# blob bucket (if S3-compatible; adjust to your provider's CLI)
aws s3 sync "s3://torrentcdn-mail" "./backup/torrentcdn-mail" --delete
```

Store dumps off the mail host. A backup on the same disk as the volume is a
backup of the failure, not of the data.

## 4. Restore

```bash
cd deploy/posta
docker compose stop posta posta-worker            # stop writers first

# restore into the running db container
docker compose exec -T posta-db \
  pg_restore -U "${POSTA_DB_USER:-posta}" -d "${POSTA_DB_NAME:-posta}" \
  --clean --if-exists - < "posta-YYYY-MM-DD.dump"

docker compose up -d posta posta-worker
docker compose ps                                  # all healthy
curl -fsS http://127.0.0.1:9000/healthz
```

Then prove it, do not assume it:

1. Log in to the dashboard — the email list and domains are present.
2. Send one message through the relay and confirm it reaches the sink/mailbox
   (`docs/posta/smtp.md` §7). This also proves `POSTA_ENCRYPTION_KEY` was the
   right one, because the stored relay password had to decrypt.
3. Send one message to `support@torrentcdn.store` and confirm it appears (this
   needs MX already pointing at Posta).

## 5. Disaster recovery scenarios

| Scenario | Recovery | Expected RTO |
|---|---|---|
| Posta container corrupt/won't start | `docker compose up -d --force-recreate posta posta-worker`; volumes intact | minutes |
| Postgres volume lost | recreate volume, restore latest dump, blobs unchanged | < 1h |
| Host lost entirely | rebuild stack, restore dump + blobs + `.env`/encryption key, re-point DNS | hours, **and mail sent meanwhile is lost at the sender side unless it retries** |
| Blob bucket lost | attachments gone, message bodies intact in Postgres; restore from provider versioning | depends on provider |
| Encryption key lost | relay passwords undecryptable → delete and re-add each SMTP server | < 1h of operator work |

**What a mail outage looks like while Posta is down:** senders queue and retry
(typically 4–24h depending on the sender), so a short outage is usually invisible
except for delayed mail. Inbound mail is *not* accepted during the outage — there
is no queue in front of Posta unless a second MX exists, which §8 of
`dns-records.md` explains is not a safe default.

## 6. Restore drill

Run this once before you rely on the system, and record the date here:

| Date | Dump restored | Relay password decrypted | Test mail delivered | Notes |
|---|---|---|---|---|
| ☐ not yet performed | | | | |
