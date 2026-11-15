# What a share link actually protects

**Status:** honest-limits note. Written 2026-11-14 as part of the audit fix pass.
The full "private by default with short-lived signed URLs" redesign is **not**
implemented yet; this page exists so nobody relies on protection that is not
there.

## What is enforced

| Control | Enforced? | Where |
|---|---|---|
| Token must be exactly 32 url-safe chars | yes | `routes/files.py` `access_share_link` |
| Revoked link stops resolving | yes | `revoked_at` checked in the resolve query |
| Expired link stops resolving | yes | `expires_at` checked in the resolve query |
| `max_downloads` cap | yes, atomically | one `UPDATE ... WHERE download_count < max_downloads RETURNING` |
| Password-protected links require the password | yes | bcrypt verify before the claim |
| Per-IP rate limit on resolution | yes (in-memory + Redis) | `SHARE_ACCESS_LIMIT` |
| Plaintext token never stored or logged | yes | only `token_hash` is stored |

The quota claim is a single statement, so two concurrent requests cannot both
take the last remaining download. A losing request gets `410`, the same answer
as an exhausted link.

## What is *not* enforced — read this before promising a customer anything

1. **Revoking a link does not revoke access to the bytes.** The resolve endpoint
   returns the file's `minio_url`, which is a storage URL the recipient fetches
   **directly from object storage**. Once someone has that URL, revoking the
   link or letting it expire changes nothing for them. Revocation stops *new*
   resolvers; it does not stop an existing holder.
2. **`max_downloads` counts resolutions, not downloads.** The counter increments
   when the link is resolved. A recipient who resolves once can download the
   object repeatedly, and several people sharing one resolved URL are counted
   once.
3. **`/files/public/{file_id}` serves any file by id without authentication.**
   There is no per-file "public" flag; possession of the UUID is the only
   requirement. Share links are a convenience on top of that, not a gate in
   front of it.
4. **Object paths contain the owner's user id** for uploads created before this
   note, so the URL itself discloses an account identifier.

## Wording to use

Say: *"Revoking stops the link from being resolved. Anyone who already has the
file URL can still use it."* Do not say: *"Revoke to cut off access"*, *"this
link is private"*, or *"downloads are limited to N"*.

## Follow-up work (tracked)

The redesign is deliberately deferred — it changes the public/embed model and
needs a product decision, not just a patch:

1. Add `uploads.is_public BOOLEAN NOT NULL DEFAULT FALSE`; migrate existing rows
   to `TRUE` so current embeds keep working, new uploads start private.
2. `GET /files/public/{id}` and `POST /files/share/{token}` return a
   **short-lived signed URL** (or proxy the bytes) instead of `minio_url`.
3. Store objects under an opaque key (`u/<random>`), not `<user_id>/...`.
4. Count downloads on the byte-serving path, not on resolution.
