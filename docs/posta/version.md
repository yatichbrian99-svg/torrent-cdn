# Posta version pinning, upgrades and rollback

## 1. What is pinned

| Component | Pinned value | Why |
|---|---|---|
| Posta | `jkaninda/posta:0.20.1@sha256:dad937819b5828ef5f1ee8a8dc54e6932e36111681da4d850522c7790d0b493b` | the exact build the integration was verified against |
| Postgres | `postgres:17-alpine` | upstream minor updates only; see §5 for digest policy |
| Redis | `redis:7-alpine` | same |

**Verified:** 2026-11-14. The digest above is *both* the `0.20.1` manifest and
what `latest` resolved to on that date — which is precisely why the tag alone is
not acceptable: the next upstream publish moves `latest` and a `docker compose
pull` would silently change the mail pipeline.

Recorded evidence from that run:

- `X-Mailer: Posta/0.20.1` and `X-Posta-ID` in a delivered message header
- all four services healthy (`posta`, `posta-worker`, `posta-db`, `posta-redis`)
- admin login, API-key creation, `POST /api/v1/emails/send` and inbound
  ingestion all answered as documented for this version

## 2. Why digest + tag

`jkaninda/posta:0.20.1` is a mutable tag: it can be re-pushed. The `@sha256:…`
suffix is content-addressed and cannot. Keeping both means:

- humans and tooling can read the release (`0.20.1`)
- Docker resolves the immutable content (`sha256:dad9378…`)

`POSTA_IMAGE` is a single variable, so overriding it in a per-environment `.env`
is enough to change the pin without editing the compose file.

## 3. Upgrade procedure

Never upgrade production directly from `latest`.

```bash
# 1. read the release notes for the target version
#    https://github.com/goposta/posta/releases

# 2. resolve the tag's immutable digest (do not guess it)
TOKEN=$(curl -s "https://auth.docker.io/token?service=registry.docker.io&scope=repository:jkaninda/posta:pull" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')
curl -sI -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/vnd.oci.image.index.v1+json" \
  -H "Accept: application/vnd.docker.distribution.manifest.list.v2+json" \
  "https://registry-1.docker.io/v2/jkaninda/posta/manifests/<TAG>" \
  | grep -i docker-content-digest

# 3. try it on a copy of the stack, with a COPY of the database volume
docker compose -f docker-compose.yml stop posta posta-worker
POSTA_IMAGE="jkaninda/posta:<TAG>@sha256:<DIGEST>" \
  docker compose -f docker-compose.yml up -d
docker compose -f docker-compose.yml ps
#    → send one test message through the new version, check it in the sink
#    → confirm an inbound ingestion still answers as before

# 4. only then update deploy/posta/.env and docs/posta/version.md
```

A release that runs its own migrations is not "just a container": take a database
backup first (`docs/posta/backups.md`). Posta applies upstream migrations at
startup, so downgrading across a migration is **not** guaranteed to work.

## 4. Rollback procedure

```bash
# 1. stop the stack
docker compose -f deploy/posta/docker-compose.yml stop posta posta-worker

# 2. pin back to the previous verified image
#    (edit deploy/posta/.env, or override for one run)
POSTA_IMAGE="jkaninda/posta:0.20.1@sha256:dad937819b5828ef5f1ee8a8dc54e6932e36111681da4d850522c7790d0b493b" \
  docker compose -f deploy/posta/docker-compose.yml up -d

# 3. verify
docker compose -f deploy/posta/docker-compose.yml ps         # all healthy
curl -fsS http://127.0.0.1:9000/healthz                     # 200
```

If the failed version **already migrated the database**, roll the image back and
restore the database from the pre-upgrade dump — the older binary will not
understand a newer schema. Test this on a copy, not on production, at least once
before you need it.

Rollback does not touch DNS, the TorrentCDN backend, or `MAIL_PROVIDER`. The
backend keeps working against the older Posta because the API surface
(`/api/v1/emails/send`, `/healthz`, the webhook) is stable across these
releases.

## 5. Dependency pinning policy

- **Posta: digest-pinned.** It is the component whose behaviour directly changes
  what mail the product sends.
- **Postgres / Redis: major-version pinned, minor floating.** `17-alpine` gets
  security rebuilds; a major bump must be a deliberate, tested change (a Postgres
  major upgrade needs `pg_upgrade` or a dump/restore — never just a new tag on the
  existing volume).
- Do not pull during a deploy. `docker compose up -d` only reconciles; run
  `docker compose pull` as a separate, deliberate step so a restart is not also
  an upgrade.

## 6. Change log for this integration

| Date | Change | Evidence |
|---|---|---|
| 2026-11-14 | first pinned version: Posta 0.20.1 | container healthy ×4, message delivered through STARTTLS to a local sink with `X-Mailer: Posta/0.20.1` |
