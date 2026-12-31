<!-- generated-by: gsd-doc-writer -->
# DropItX API — API Reference

This is the canonical HTTP contract for the DropItX FastAPI backend (`app/main.py`, app version `0.3.0`). It is consumed by the Next.js frontend (`dropitx/`), and the CLI + MCP server (`dropitx-cli/`, a separate repository). Every endpoint listed here is verified against the router source under `app/v1/`, `app/dashboard/`, `app/public/`, and `app/internal/`; nothing is inferred or invented.

The live OpenAPI spec is also served by the app at `/docs` (Swagger UI) and `/redoc` (ReDoc).

## How routers are mounted

All routes are aggregated in `app/main.py:150-154`:

| Mount prefix | Router | Source | Auth domain |
|---|---|---|---|
| `/api/v1` | `v1_router` | `app/v1/router.py` | API key + JWT (keys) |
| `/api/dashboard` | `dashboard_router` | `app/dashboard/router.py` | JWT |
| `/api` | `invite_actions` | `app/dashboard/invitations.py` (`invite_actions_router`) | JWT |
| `/api` | `public_router` | `app/public/router.py` | Public / optional JWT |
| `/api` | `internal_router` | `app/internal/router.py` | Mixed (JWT, optional, API-key) |
| `/api` | `billing_router` | `app/billing/router.py` | Public plans, JWT checkout, PayPal webhook |
| _(root)_ | inline `@app.get` | `app/main.py:171,177` | Public |

The `/api` prefix is shared by `invite_actions`, `public_router`, and `internal_router`; paths are disambiguated by their route strings (e.g. `/invite/*`, `/shares/*`, `/publish`).

## Authentication

Two credential mechanisms are injected as FastAPI dependencies in `app/dependencies.py`. Both are transported via `Authorization: Bearer <token>` unless noted.

- **JWT (Firebase Auth)** — `get_current_user` (`app/dependencies.py:56`) verifies the Firebase ID token against Google's certs and returns a `User(id, email)`, requiring the user be provisioned (else `401 user_not_provisioned`). `get_optional_user` (`app/dependencies.py:84`) returns `User | None` without raising, for endpoints that associate content with a user when logged in but remain usable anonymously. Missing/invalid token → `401`.
- **API Key** — `get_api_key` (`app/dependencies.py:70`) accepts raw keys with the `shk_` (personal) or `sht_` (team) prefix, looks up the SHA-256 hash in the `api_keys` table, rejects revoked keys and team keys whose owner is no longer a member, and returns `ApiKeyAuth(user_id, key_id, team_id)`. The raw key is returned **once** at creation; only the hash is stored. A fire-and-forget task updates `last_used_at`.

Per-endpoint auth is labelled in the tables below as:

- **Public** — no credential required.
- **JWT** — valid Firebase ID token required, and the user must be provisioned (`get_current_user`).
- **JWT optional** — `get_optional_user`; works anonymously, enriches when authenticated.
- **API key** — `get_api_key` (Bearer `shk_…` / `sht_…`).
- **API key optional** — header-accepted key (e.g. `X-API-Key`) that links the upload to a user when present.
- **Owner token** — owner JWT **or** a `delete_token` in the request body (share self-service delete/burn/set-password links).

Production base URL: `https://api.dropitx.site`.

## Error responses

All unhandled exceptions are normalized by the handlers in `app/main.py:92-139` into the `ErrorResponse` envelope (`core/exceptions.py:8`):

```json
{
  "error": "not_found",
  "detail": "Share not found",
  "request_id": "req_abc123"
}
```

| HTTP status | `error` code | Produced by |
|---|---|---|
| 401 | _(FastAPI default)_ | `get_current_user` / `get_api_key` on missing/invalid credentials |
| 403 | `password_required` | `SharePasswordRequired` — password-protected share accessed without unlock |
| 404 | `not_found` | `ShareNotFoundError` |
| 429 | `rate_limit_exceeded` | `RateLimitError` — includes `Retry-After` header |

Every 429 a rate limit produces (`core.rate_limit.rate_limit_exceeded`) carries `Retry-After` as whole seconds until the window resets, at least 1. CORS lists it in `Access-Control-Expose-Headers`, so browser code can read it.
| 500 | `internal_error` | Catch-all `Exception` handler |

`request_id` is propagated by `RequestTrackingMiddleware` and the `request_id_var` context variable from `core/logging_config.py`.

## Request body limits

Every request body has a limit, counted while it is read; a larger body is **413**.

| Routes | Limit |
|---|---|
| Every route not listed below | 64 KB (`DefaultBodyLimit` in `app/internal/upload_body.py`) |
| `POST /api/webhooks/paypal` | 256 KB |
| `POST` / `PATCH /api/v1/documents`, `POST` / `PUT /api/publish` | 64 MB; the caller is authenticated before the body is read |
| Vault routes | see "Encrypted vaults and sync" |
| Upload routes (`/api/upload*`, `/api/images/upload`, `/api/cli/upload*`, `/api/requests/{slug}/upload`, `/api/encrypted*`) | the size each one accepts (see its section) |

A new route gets the 64 KB default. A route that needs more declares it with `bounded_body` on an `UploadRoute` router.

## Plans and storage limits

Every byte an account stores is counted once by the SQL function `account_storage_used` (`infra/init/09_plans_storage.sql`) at **17 call sites** (the 15 rows below; two name two paths): owned shares (multi-file shares count their member files only, which the share row's `file_size` already sums; a burned share or a consumed one-time download — a row whose content `_retire_share_content` retired — counts **0**, and writers refuse it with **410**; a write that races the retire loses too: its guarded row write matches nothing, so the answer is 410 and nothing is stored. The two v1 writers are the exception: when `PATCH /api/v1/documents/{slug}` or `POST /api/v1/documents/{slug}/revisions/{r}/restore` landed its revision claim before the retire completed, the answer stays **200** — the object it wrote after the claim is removed afterwards (best effort), and the next read answers 410), version snapshots (a legacy row without `file_size` counts its `content_text` bytes), revision snapshots, editor images (`image_uploads`; an image retired by the plain → encrypted step of `PUT /api/encrypted/{slug}` or of an encrypted-version restore stops counting with its row) and files uploaded to the account's file requests. The account's plan gives the limit — `plans`: Free 1,000,000,000 bytes, Pro 5,000,000,000 (decimal, as the FAQ's "1 GB"); `account_plans` holds the assignment and **no row means Free**. A plan changes through PayPal's webhooks only: `apply_paypal_event` (`infra/init/11_paypal_billing.sql`) is the one writer of `account_plans` (see _Billing_ below). By hand, SQL still sets a plan:

```sql
INSERT INTO account_plans (user_id, plan_id) VALUES ('<uid>', 'pro')
ON CONFLICT (user_id) DO UPDATE SET plan_id = EXCLUDED.plan_id;
```

Every path below answers **413 `storage_limit`** with `used_bytes` and `limit_bytes` when the write would take the account over its limit (`used − replaced + incoming > limit`); at the limit exactly the write succeeds. Anonymous uploads (no session, no API key) are not checked.

| Path | Counted against | Incoming bytes |
|---|---|---|
| `POST /api/publish` | session user | the content's UTF-8 length |
| `PUT /api/publish/{slug}` | session user | the new content (the old stays counted, as a version snapshot) |
| `POST /api/upload` | session user (optional JWT) | the file's size |
| `POST /api/upload/batch` | session user (optional JWT) | the sum of all files, checked once before the first upload |
| `POST /api/cli/upload`, `POST /api/cli/upload/text` | the API key's `user_id` | the file's / content's size |
| `POST /api/upload/multi` | session user (optional JWT) | the sum of the members, checked once before the first upload |
| `POST /api/encrypted` | session/key owner | the container's length |
| `PUT /api/encrypted/{slug}` | session/key owner | the container's length (encrypted update: the previous container stays counted, as a version; plain → encrypted: `replaced` = the plain row's `file_size`) |
| `POST /api/v1/documents` | the API key's `user_id` | the content's length |
| `PATCH /api/v1/documents/{slug}` | the share owner's account (a caller who is not the owner gets the 413 **without numbers**: `"The owner of this document has no storage left for this change"`) | the new content (the old content moves into the revision snapshot, staying counted) |
| `POST /api/v1/documents/{slug}/revisions/{r}/restore` | the share owner's account (a caller who is not the owner gets the 413 **without numbers**, same message) | the restored content (the current content moves into the revision snapshot, staying counted) |
| `POST /api/shares/{slug}/versions/{v}/restore` | the share's owner | the restored content (the current stays counted, as the snapshot saved first) |
| `POST /api/shares/{slug}/encrypt`, `POST /api/shares/{slug}/reencrypt` | the share's owner | the ciphertext (`replaced` = the plaintext / the previous ciphertext) |
| `POST /api/images/upload` | session user | the image's size |
| `PUT /api/vaults/{vault_id}/items/{item_id}` | the vault owner (session/key) | the container's length + 512 bytes for a new item row (a replace counts the new size in place of the old; checked only when it grows the account) |
| `POST /api/requests/{slug}/upload` | the request owner | the file's size — **the answer carries no numbers** (`"This request cannot accept more files right now"`): a stranger must not learn the owner's usage |

Thumbnails are derived assets of an already-accepted share, stored under `public/thumbnails/`, and are not counted.

## Rate limits

Rate limiting is delegated to the Postgres RPC `check_rate_limit` via the helpers in `core/rate_limit.py`. Buckets are per-IP (and per-slug for password unlock; a share-grant write also counts per account). The function counts calls that arrive at the same moment one after another (`infra/init/14_share_grant_rules.sql`), so a burst cannot pass a limit. `get_client_ip` (`app/dependencies.py`) trusts only the `CF-Connecting-IP` header, and falls back to the socket peer (`request.client.host`) when it is absent. `X-Forwarded-For` and `X-Real-IP` are ignored because any client can set them.

- Server-side callers (such as the frontend's SSR requests) share their own IP unless they forward the visitor's `CF-Connecting-IP` header with each request.
- The origin must accept traffic only from Cloudflare's IP ranges. Otherwise a client can reach it directly and set `CF-Connecting-IP` to any value, which defeats per-IP rate limiting.

| Scope | Limit | Window | Fail mode | Source |
|---|---|---|---|---|
| Upload / publish / multi-upload / batch / CLI upload / comments | 10 requests | 1 minute | fail-open | `check_upload_rate_limit` (`core/rate_limit.py:82`) |
| Analytics tracking | 60 requests | 1 minute | fail-open | `check_analytics_rate_limit` (`core/rate_limit.py:97`) |
| oEmbed | 60 requests | 1 minute | fail-open | `check_oembed_rate_limit` (`core/rate_limit.py:92`) |
| Password unlock (`/shares/{slug}/unlock`) | 5 attempts | 10 minutes | fail-closed | `check_password_rate_limit` (`core/rate_limit.py:87`) |
| Share-grant write, per address (IPv6 per /64) and per account | 30 writes each | 1 minute | fail-closed | `check_grant_rate_limit`, `check_grant_user_rate_limit` (`core/rate_limit.py`) |
| Share-key lookup, per address (IPv6 per /64) | 30 requests | 1 minute | fail-open | `check_share_key_rate_limit` (`core/rate_limit.py`) |
| Subscription checkout (`POST /api/billing/subscriptions`) | 5 requests | 1 minute | fail-open | `check_billing_create_rate_limit` (`core/rate_limit.py`) |
| PayPal webhook (`POST /api/webhooks/paypal`), per address | 120 posts | 1 minute | fail-open | `check_webhook_rate_limit` (`core/rate_limit.py`); over it 429 with `Retry-After` |
| PayPal webhook, all addresses together | `PAYPAL_WEBHOOK_POSTS_PER_MINUTE` posts (600) | 1 minute | fail-open | `check_webhook_rate_limit_all` (`core/rate_limit.py`); over it 503 `webhook_busy` with `Retry-After`, so PayPal sends the event again |

---

## Health

Defined inline on the app in `app/main.py`. No prefix.

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/health` | Public | Liveness probe — `{"status":"ok","service":"dropitx-api"}` (`app/main.py:171`). |
| GET | `/health/deep` | Public | Deep probe — verifies Supabase DB connectivity + latency. Returns `status:"ok"\|"degraded"` and a `checks.database` block (`app/main.py:177`). |

---

## v1 — Documents (API key)

Source: `app/v1/documents.py` (router prefix `/documents`, mounted under `/api/v1`). All routes require an API key via `get_api_key`. Documents are stored in the `shares` Supabase Storage bucket. Models `DocumentCreate` / `DocumentUpdate` / `DocumentResponse` are defined inline at `app/v1/documents.py:32,49,59`.

| Method | Path | Description |
|---|---|---|
| POST | `/api/v1/documents` | Create document owned by the API-key holder. Body `DocumentCreate`. Returns `DocumentResponse` (201). |
| GET | `/api/v1/documents` | List documents — filtered to the user, or to the team when a `sht_` key is used. Query: `page`, `limit` (≤100). |
| GET | `/api/v1/documents/{slug}` | Get a single document by slug. A DXE1-encrypted row (`enc_version` set) returns `encrypted: true`, `enc_version` and **no content** (`content: ""`) — the container is opaque and the v1 API never hands its bytes out. |
| PATCH | `/api/v1/documents/{slug}` | Update document; saves a revision first. Body `DocumentUpdate`. On a DXE1-encrypted row (`enc_version` set) a request carrying any content-bearing field (`content`, `filename`, `title`, `encryption_iv`, `encryption_salt`) answers **409 `encrypted_conflict`** before any write (the row's CHECK constraints refuse content columns — work on the container through the Encrypted shares endpoints instead). A share with member files in `share_files` is refused **409 `multipart_share_unsupported`** before anything is read, uploaded or written (Stage 1 writes single-page shares only). A privacy-only request (only `is_private`, optionally `expected_revision`) is allowed and writes `is_private` alone: no revision claim, no authorship columns, no content column, and the answer carries no content. |
| DELETE | `/api/v1/documents/{slug}` | Delete document and its storage object (204). |

Team keys (`sht_`): a private or password-protected team share gives the same 404 as a missing document on every route that reads or writes its content (GET, PATCH, revisions, restore), and the listing leaves it out. A team key cannot change a share's privacy: a PATCH that sets `is_private` is refused with 403. PATCH never changes a password. Personal keys (`shk_`) are unchanged.

`DocumentCreate` fields: `content` (1–5 MB), `filename?`, `title?`, `is_private`, `encrypted`, `encryption_iv?`, `encryption_salt?`, `burn_after_reading`, `one_time_download`, `expires_in?` (seconds).

## v1 — API Keys (JWT)

Source: `app/v1/keys.py` (router prefix `/keys`, mounted under `/api/v1`). All routes require a JWT. Models from `models/api_key.py`.

| Method | Path | Description |
|---|---|---|
| POST | `/api/v1/keys` | Create API key. Body `ApiKeyCreate(name, team_id?)`. Team keys (`sht_`) require editor+ membership. Returns `ApiKeyCreateResponse` including the **raw key once** (201). |
| GET | `/api/v1/keys` | List the caller's non-revoked keys; optional `?team_id=` filter. Returns `ApiKeyResponse[]`. |
| DELETE | `/api/v1/keys/{key_id}` | Soft-delete (revoke) a key owned by the caller (204). |

## v1 — Profile (JWT)

Source: `app/v1/profile.py`. Authenticates with a Firebase token, not an API key.

| Method | Path | Description |
|---|---|---|
| PUT | `/api/v1/profile` | Set the caller's display name, and optionally username and visibility. Body `ProfileUpdate {display_name, username?, is_public?}`: `display_name` trimmed, 1-100 characters; `username` trimmed and lowercased, then 3-30 of `a-z 0-9 -` starting and ending with a letter or digit and not reserved (`admin api dashboard auth s u embed`) — 422 otherwise, 409 when another user has it. Omitted optional fields are unchanged. Creates the caller's `user_profiles` row when missing. Returns `ProfileResponse {display_name, avatar_url, username, is_public}` only. |

## v1 — Revisions (API key)

Source: `app/v1/revisions.py` (router prefix `/documents/{slug}/revisions`, mounted under `/api/v1`). All routes require an API key. Models from `models/share.py` (`ShareRevision`, `RevisionListResponse`) and inline `RestoreResponse`.

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/documents/{slug}/revisions` | List revisions newest-first. Query: `page`, `limit`. Returns `RevisionListResponse`. On a DXE1-encrypted row (`enc_version` set) this answers **409 `encrypted_conflict`** before any lookup. |
| GET | `/api/v1/documents/{slug}/revisions/{revision}` | Get a specific revision. Returns `ShareRevision`. On a DXE1-encrypted row this answers **409 `encrypted_conflict`** before any lookup (an existing plain revision row left by a racing write is not served either). |
| POST | `/api/v1/documents/{slug}/revisions/{revision}/restore` | Restore a revision; creates a new revision and overwrites storage. Returns `RestoreResponse`. A share with member files in `share_files` is refused **409 `multipart_share_unsupported`** before anything is read, uploaded or written (Stage 1 writes single-page shares only). On a DXE1-encrypted row this answers **409 `encrypted_conflict`** before any write (no snapshot of the ciphertext is taken either). |

---

## Dashboard — My shares and favorites (JWT)

Sources: `app/dashboard/shares.py`, `app/v1/favorites.py`. Both authenticate with a Firebase token (not an API key), although favorites sit under `/api/v1`. Items are `ShareMeta` (`models/share.py`), built field by field: no content, `password_hash` or `delete_token`; `has_password` instead.

| Method | Path | Description |
|---|---|---|
| GET | `/api/dashboard/shares?page=1&limit=20` | The caller's own shares, newest first, private and expired included. Shares of a batch upload are separate items, each with its `group_id` (groups are not collapsed). `page` >= 1, 1 <= `limit` <= 100 (422 otherwise). Returns `{items, total, page, limit}`. |
| GET | `/api/dashboard/analytics/top-shares?limit=10` | `{totals: {share_count, total_views, total_size, unique_views, shares_with_views}, top: [{share_id, slug, title, total_views, unique_views}]}`. `totals` cover all the caller's shares (private, expired and burned included; `total_views` sums `shares.view_count`, a missing size counts as 0; `unique_views` and `shares_with_views` count the last 30 calendar days (UTC) of views across all of them). `top` ranks unexpired shares by views in the last 30 days. 1 <= `limit` <= 50 (422 otherwise). Source: `app/dashboard/analytics.py`. |
| GET | `/api/dashboard/shares/{slug}/analytics?days=30` | Owner only; any other caller gets the same 404 as a missing slug. Returns `{share: {slug, title, filename}, days, summary, timeseries, referrers, geo}`: `summary` = `{total_views, unique_views, views_today, views_7d, avg_daily_views}`, `timeseries` = one `{date, views, unique_views}` per day, zero-filled, oldest first; `referrers` = top 10 `{referrer_source, views}`; `geo` = top 10 `{country_code, views}` (views with no country omitted). 1 <= `days` <= 365 (422 otherwise). |
| GET | `/api/v1/favorites` | The caller's favorites, newest first: `ShareMeta` plus `favorited_at`. Private shares the caller does not own, and burned or expired shares the caller does not own, are omitted. |
| GET | `/api/v1/favorites/{share_id}` | `{favorited: bool}`; `false` for a non-owned private, burned or expired share. |
| POST | `/api/v1/favorites/{share_id}` | Favorite a share. Idempotent; returns `{favorited: true}`. A missing share, a malformed id and a private share that is not the caller's all give the same 404. |
| DELETE | `/api/v1/favorites/{share_id}` | Unfavorite. Idempotent; returns `{favorited: false}`. |

---

## Dashboard — Teams (JWT)

Source: `app/dashboard/teams.py` (no router-level prefix, mounted under `/api/dashboard`). All routes require a JWT. Role enforcement (`owner` / `editor` / `viewer`) is centralized in `app/dashboard/team_helpers.py`. `CreateTeamInput` from `models/team.py`.

| Method | Path | Role | Description |
|---|---|---|---|
| GET | `/api/dashboard/teams` | member | List teams the caller belongs to. |
| POST | `/api/dashboard/teams` | any | Create team; caller becomes owner. Body `CreateTeamInput(name, slug?)` (201). |
| GET | `/api/dashboard/teams/{slug}` | member | Get team details plus the caller's `role`. |
| PATCH | `/api/dashboard/teams/{slug}` | owner | Update name/slug. Body: `{name?, slug?}`. |
| DELETE | `/api/dashboard/teams/{slug}` | owner | Delete team and associated data (204). |
| GET | `/api/dashboard/teams/{slug}/members` | member | List members (with display name + avatar). |
| PATCH | `/api/dashboard/teams/{slug}/members` | owner | Change member role via RPC `change_team_member_role`. Body: `{user_id, role}`. |
| DELETE | `/api/dashboard/teams/{slug}/members` | owner\* | Remove member (members can remove themselves). Body: `{user_id}`. |

## Dashboard — Team Invites (JWT)

Source: `app/dashboard/team_invites.py`. Routes are registered onto the `teams_router` via import side-effect (see `app/dashboard/router.py:6`) and thus also live under `/api/dashboard`. All require a JWT; invite mutations require editor+. Backed by RPCs `create_team_invite`.

| Method | Path | Role | Description |
|---|---|---|---|
| GET | `/api/dashboard/teams/{slug}/invites` | member | List pending invites. Rows carry `token` only when the caller's team role is `owner`; for any other role the `token` key is absent. |
| POST | `/api/dashboard/teams/{slug}/invites` | editor+ | Create invite. Body: `{email, role="viewer"}` (201). |
| DELETE | `/api/dashboard/teams/{slug}/invites` | editor+ | Revoke invite. Body: `{invite_id}`. |
| POST | `/api/dashboard/teams/{slug}/invites/bulk` | editor+ | Bulk invite up to 50 emails. Body: `{emails[], role}`. |
| POST | `/api/dashboard/teams/{slug}/invites/{invite_id}/resend` | editor+ | Resend (rotates token if expired). |
| GET | `/api/dashboard/teams/{slug}/events` | member | Team audit events, newest first: `{id, team_id, user_id, event_type, payload, created_at}`. Query: `limit` (≤200), `offset`. Event types and payloads: see README § Team events. |
| GET | `/api/dashboard/teams/{slug}/shares` | member | Shares attached to the team. Query: `limit` (≤200), `offset`. |

## Dashboard — Custom Domains (JWT)

Source: `app/dashboard/domains.py` (mounted under `/api/dashboard`). All routes require a JWT; domain mutations require owner. Verification works via TXT record `_dropitx-verify.<domain> → <token>`. Models from `models/domain.py` (`AddDomainInput`, `UpdateDomainBrandInput`, `DomainVerificationStatus`).

| Method | Path | Role | Description |
|---|---|---|---|
| POST | `/api/dashboard/teams/{slug}/domains` | owner | Add domain; returns record + verification token. Body `AddDomainInput(domain)` (201). |
| GET | `/api/dashboard/teams/{slug}/domains` | member | List team domains. |
| GET | `/api/dashboard/teams/{slug}/domains/{domain_id}` | member | Get one domain. |
| DELETE | `/api/dashboard/teams/{slug}/domains/{domain_id}` | owner | Remove domain (204). |
| POST | `/api/dashboard/teams/{slug}/domains/{domain_id}/verify` | owner | Trigger DNS verification; returns `DomainVerificationStatus`. |
| PATCH | `/api/dashboard/teams/{slug}/domains/{domain_id}/brand` | owner | Update brand (logo/color/favicon). Body `UpdateDomainBrandInput`. |
| GET | `/api/dashboard/domains/resolve/{domain}` | Public | Internal reverse-proxy lookup (`include_in_schema=False`); resolves a custom domain to its team config. |

## Dashboard — Invitations (JWT)

Source: `app/dashboard/invitations.py`. The `invitations_router` is mounted under `/api/dashboard`; the `invite_actions_router` is exported as `invite_actions` and mounted under `/api` (see `app/main.py:152`). Backed by RPCs `accept_team_invite` / `decline_team_invite`.

| Method | Path | Description |
|---|---|---|
| GET | `/api/dashboard/invitations` | List pending invites matching the caller's email. |
| GET | `/api/invites/{token}` | Look up an invite for the accept page: team name/slug, inviter name, role, status, expiry (public). Unknown token 404, pending past expiry 410. The invitee email is returned only when the caller's verified Firebase token email (`email_verified` true) matches; `email_matches` is `null` when anonymous, `false` for a non-match or unverified email. |
| POST | `/api/invite/accept` | Accept by token. Body: `{token}`. |
| POST | `/api/invite/decline` | Decline by token. Body: `{token}`. |

---

## Public — Shares

Source: `app/public/shares.py` (mounted under `/api`). Mixed auth.

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/api/shares/{slug}` | Public (optional auth) | Share metadata and access state (`ShareMeta`): `has_password`, `burned`, `one_time_download`, `is_owner`, `has_owner`, `group_files[]` (each item carries `has_password`, `burn_after_reading` and `one_time_download`, so a client can warn before revealing one; password siblings are listed; private, burned and expired ones hidden). Encrypted rows add `enc_version` and `dek_wrapped_owner` (the data key wrapped for the owner; useless without the owner's account key). Rate limited to 300/min per IP (429). No content, hash or delete token; never counts a view or burns. Private and not owner 404, expired 410. |
| GET | `/api/shares/{slug}/content` | Public (optional auth) | View content. Handles expiration (410), password protection, burn-after-reading, E2E metadata passthrough, and download-limit enforcement. A password-protected share returns `content: ""` and `password_protected: true` to everyone except its signed-in owner, who gets the real `content` (still with `password_protected: true`) and the same view-count, burn and one-time side effects as for an unprotected share. For an encrypted row (`enc_version` set) the container itself comes back as `content` with `encoding: "base64"`, plus `encrypted`, `enc_version` and `dek_wrapped_owner`; gating is unchanged. |
| DELETE | `/api/shares/{slug}` | Owner token | Delete share, its stored file, thumbnails, multi-file files (`share_files`) and version snapshots. Body `DeleteShareRequest?` with `delete_token`. A wrong token is 404 on a private share (same as a missing share) and 403 on a public one. |
| POST | `/api/shares/{slug}/set-password` | Owner token | Set or clear password. Body `SetPasswordRequest(password?, delete_token?)`. A wrong token is 404 on a private share (same as a missing share) and 403 on a public one. |
| POST | `/api/shares/{slug}/unlock` | Public | Verify password (rate-limited 5/10min). Body `UnlockRequest`. |
| POST | `/api/shares/{slug}/burn` | Owner token | Burn the share: deletes its content (file, thumbnails, multi-file files, version snapshots and v1 `share_revisions`) and keeps the row as a burned tombstone that answers 410; 410 if already burned, for authorised callers only. Body `BurnShareRequest?`. A wrong token is 404 on a private share (same as a missing share, burned or not) and 403 on a public one. |
| GET | `/api/shares/{slug}/download` | Public | Download as file attachment, served with the share's `mime_type` and `Cache-Control: no-transform` (a CDN must not rewrite the bytes). Supports `?password=` for protected shares. |
| GET | `/api/shares/{slug}/download-status` | Public | Availability, `max_downloads`, `download_count`, `burn_after_reading`, `expired`, `consumed`. |

## Public — Search / Analytics / oEmbed / QR / Languages

Sources: `app/public/search.py`, `app/public/analytics.py`, `app/public/oembed.py`, `app/public/qrcode.py`, `app/public/languages.py` (all mounted under `/api`). All public.

| Method | Path | Description |
|---|---|---|
| GET | `/api/search` | Full-text search via RPC `search_shares`. Query: `q` (2–200 chars), `page`, `limit` (≤100). |
| POST | `/api/analytics/track` | Record one view of a share page as a `share_views` row; does not change `view_count` (the content route counts views). Rate-limited in its own bucket (60/min per IP, separate from content reads; 429 when exceeded). Body `AnalyticsTrack(slug, referrer?, is_embed?)`. Returns **204** whether or not a view was recorded (private and unknown slugs record nothing). |
| GET | `/api/oembed` | oEmbed discovery for a share URL. Query: `url`, `maxwidth?`, `maxheight?`. Rate-limited 60/min. |
| GET | `/api/qr/{slug}` | QR code image for a share. |
| GET | `/api/languages` | Supported languages for syntax highlighting. |

## Public — Comments

Source: `app/public/comments.py`, included with `prefix="/shares"` (`app/public/router.py:28`) so the effective prefix is `/api/shares`. Models `CommentCreate` / `CommentResponse` / `CommentListResponse` inline.

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/api/shares/{slug}/comments` | Public | Paginated comments. Query: `page`, `per_page` (≤100). Returns `CommentListResponse`. |
| POST | `/api/shares/{slug}/comments` | JWT optional | Add comment (rate-limited via upload bucket). Body `CommentCreate(author_name?, content, parent_id?)`. Returns `CommentResponse`. |

## Public — Versions (JWT, owner only)

Source: `app/public/versions.py` (mounted under `/api`). All routes verify share ownership via the JWT. Models inline (`VersionItem`, `VersionListResponse`, `RestoreResponse`).

| Method | Path | Description |
|---|---|---|
| GET | `/api/shares/{slug}/versions` | List versions. Returns `VersionListResponse`. An encrypted version lists **without content** and with `encrypted`, `enc_version`, `dek_wrapped_owner` and `file_size`. On a DXE1-encrypted share only encrypted versions are listed: a plain version row (a raced leftover that survived a failed best-effort sweep) is never listed, so its `content_text` is not served. |
| GET | `/api/shares/{slug}/versions/{version_num}` | Get one version. Returns `VersionItem`. On a DXE1-encrypted share a plain version row answers **404** (never served, same reason as the listing). |
| GET | `/api/shares/{slug}/versions/{version_num}/content` | Read an **encrypted** version's DXE1 container: `{content (base64), encoding: "base64", encrypted: true, enc_version, dek_wrapped_owner}`. Plain versions answer 409 (their text lives in the version row). |
| POST | `/api/shares/{slug}/versions/{version_num}/restore` | Restore a version (creates a new version). Returns `RestoreResponse`. Restoring an encrypted version keeps the share encrypted. The row update is conditional on the state this request read (`enc_version` and `storage_path`): if an owner write changed the share in between, the request answers **409 `share_state_conflict`** and leaves no snapshot or object behind — the loser's snapshot object is removed when no version row names it. An encrypted version is restored to a fresh key `shares/<slug>/<token>.dxe` in every row state, and the superseded live object is removed after the row update in both directions. Restoring an encrypted version onto a **plain** row (the row was turned off) also removes that share's plain history the way the plain-to-encrypted transition does: every plain version row (the snapshot this restore itself saved included) with its snapshot object and thumbnail, the superseded plain live key in both buckets, every revision row, and every orphan plain snapshot under `versions/<slug>/` — encrypted version rows and `.dxe` snapshots stay. The plain → encrypted step also retires the page's uploaded editor images (`public/uploads/<uid>/<name>` recorded in `image_uploads`), best effort, after the row update: an image another live plain page of the same owner still references stays (every live plain share of the owner is read, in pages of 100 and within the same storage bounds as the transition), and a read failure of the page other than a missing page fails the restore before anything is removed. Clients inline a page's images before sealing it. Best effort after the row update: a failure in one part never fails the request. |

## Public — Encryption (LEGACY)

> **Legacy since the DXE1 E2EE stage.** These endpoints see the share password on the server, which client-side E2EE (`/api/encrypted`, DXE1) never does. They are kept for shares made before that stage and are **not** usable on a DXE1-encrypted row: `/encrypt`, `/reencrypt` and `/encryption-info` answer **409 `encrypted_share_conflict`** for any share with `enc_version`. Use the Account key + Encrypted shares endpoints (Internal — Account key, Internal — Encrypted shares) instead.

Source: `app/public/encryption.py` (mounted under `/api`). AES-256-GCM + PBKDF2, zero-knowledge (keys never leave the client/URL fragment). Models inline (`KeyBundleResponse`, `EncryptionInfoResponse`, `EncryptShareRequest`, `ReencryptShareRequest`, `EncryptResponse`).

| Method | Path | Auth | Description |
|---|---|---|---|
| POST | `/api/encryption/generate-key` | Public | Generate `{key, iv, salt}` bundle for client-side encryption. |
| GET | `/api/shares/{slug}/encryption-info` | Public | Encryption metadata (IV, salt, has_password) — never the key. Returns `EncryptionInfoResponse`. |
| POST | `/api/shares/{slug}/encrypt` | Owner token | Encrypt an existing plaintext share with a password. Body `EncryptShareRequest(password, delete_token?)`. Returns `EncryptResponse`. A share with member files in `share_files` is refused **409 `multipart_share_unsupported`** before anything is read, uploaded or written. The row is read again right before the upload, and the row write requires the `updated_at` the handler read to be unchanged (the trigger stamps every update): an owner write that landed in between answers **409 `share_state_conflict`** — before anything is stored when the re-read catches it; the 409 path cannot undo an object already overwritten in place at the row's own key. |
| POST | `/api/shares/{slug}/reencrypt` | Owner token | Re-encrypt with a new password; the signed-in owner or the delete token, plus `old_password`. 401 with neither; a wrong token is 404 on a private share and 403 on a public one. Body `ReencryptShareRequest(old_password, new_password, delete_token?)`. A share with member files in `share_files` is refused **409 `multipart_share_unsupported`** before anything is read, uploaded or written. The row is read again right before the upload, and the row write requires the `updated_at` the handler read to be unchanged: an owner write that landed in between answers **409 `share_state_conflict`** — before anything is stored when the re-read catches it; the 409 path cannot undo an object already overwritten in place at the row's own key. |

## Public — Preview

Source: `app/public/preview.py` (mounted under `/api`). Public. `PreviewType` is `image | pdf | code | markdown | video | audio | text | unsupported`.

| Method | Path | Description |
|---|---|---|
| GET | `/api/shares/{slug}/preview` | Structured preview without downloading. Query: `max_lines` (10–1000, default 100). Returns `PreviewResponse` (`preview_type`, `content_url`, optional `content`/`language`/`thumbnail_url`). |

## Public — Explore / Stars / Profiles

Sources: `app/public/explore.py`, `app/public/stars.py`, `app/public/profiles.py` (mounted under `/api`).

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/api/explore` | Public | Browse public shares. Query: `page`, `limit` (≤100), `tag?`, `sort` (`trending\|recent\|views\|stars`). |
| GET | `/api/explore/tags` | Public | All tags with counts. Query: `limit` (≤200). |
| GET | `/api/explore/trending` | Public | Top trending shares. Query: `limit` (≤50). |
| GET | `/api/shares/{slug}/star` | JWT optional | Star count + whether the caller has starred. |
| POST | `/api/shares/{slug}/star` | JWT | Star a share. |
| DELETE | `/api/shares/{slug}/star` | JWT | Unstar a share. |
| GET | `/api/u/{username}` | Public | Public profile `{username, display_name, avatar_url, bio, share_count, total_views, total_stars}`; the lookup ignores case. 404 unless the profile has `is_public`. Never the email or user id. |
| GET | `/api/u/{username}/shares` | Public | The profile's open shares (`{shares[{slug, filename, title, tags, view_count, star_count, created_at}], page, limit, has_more}`): private, password-protected, burned, expired, burn-after-reading and one-time-download shares are left out, and the stats above count the same set. Query: `page`, `limit` (≤100), `sort` (`recent\|views\|stars`). |

## Public — File Requests (uploader-facing)

Source: `app/public/file_requests.py` (mounted under `/api`). Public/anonymous — these are the endpoints uploaders hit via a request link.

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/api/requests/{slug}` | Public | Request info for uploaders (title, limits, expiry, `require_name/email`). |
| POST | `/api/requests/{slug}/upload` | Public (anonymous) | Upload a file to a request (rate-limited via upload bucket). Multipart: `file`, optional `uploader_name`, `uploader_email`. |

---

## Internal — Publish (JWT)

Source: `app/internal/publish.py` (mounted under `/api`). Both routes require a JWT and hit the upload rate-limit bucket. Models inline (`PublishRequest`, `UpdatePublishRequest`, `PublishResponse`).

| Method | Path | Description |
|---|---|---|
| POST | `/api/publish` | Publish editor content. Body `PublishRequest(content, …)`. Returns `PublishResponse(slug, url, …)`. Content type: `text/markdown` when `language` is `markdown` or `filename` ends `.md` (default filename `<slug>.md`), else `text/html` (`<slug>.html`). A `custom_slug` is used as given (no username prefix); 409 if taken. With `encrypted: true` no text is extracted or stored (`content_text` stays NULL). |
| PUT | `/api/publish/{slug}` | Update an existing share; saves previous version to history and keeps the share's content type (also on version restore). Body `UpdatePublishRequest`. Returns `PublishResponse`. A v1 document (a row whose `source` is `api`) is refused **409 `api_document_unsupported`** with the message `Edit this document through the v1 API`, before anything is stored. A share with member files in `share_files` is refused **409 `multipart_share_unsupported`** before anything is stored: no object, no version row, the row unchanged. On a DXE1-encrypted row (`enc_version` set) this answers **409 `encrypted_conflict`** unless the body says `encrypted: false` (the owner turning encryption off on purpose: the row becomes a plain `text/html` row again and the container moves to version history). The row update is conditional on the `enc_version` this request read: if the share changed in between (for example the encryption transition ran), the request answers **409 `share_state_conflict`** and leaves no snapshot or object behind. |

`PublishRequest` notable fields: `content` (1–10 MB), `filename?`, `title?`, `custom_slug?`, `max_downloads?`, `expires_in?` (`1h\|6h\|24h\|7d\|30d` or seconds), `encrypted`, `encryption_iv?`, `encryption_salt?`, `burn_after_reading`, `one_time_download`, `password?`, `language?`.

## Internal — Account key (JWT session or API key; write scope for PUT)

Source: `app/internal/e2ee.py` (mounted under `/api`). The server stores the two wrapped copies of the account's master key, the public KDF parameters (DXE1 §1), and the optional Stage 3 share key columns — `public_key`, `previous_public_key`, `share_privkey_wrapped` (`010_e2ee_account_keys_encrypted_items.sql`, applied by hand again before the deploy that ships them; every statement is idempotent); it never sees the passphrase, the recovery code or any key. GET needs a session or a key with `read`; PUT needs a session or a key with `write`; PUT hits the upload rate-limit bucket (GET is not rate-limited). **Team keys (`sht_`) are refused with 403 `team_key_not_allowed`** — their `user_id` is the key creator's, so a holder could otherwise read the creator's key material, replace it, or encrypt the creator's shares. Errors carry a stable `code` in `detail`. **Every answer carries `Cache-Control: no-store` — every status, errors included** (401/403/404/400/409/422/429 as much as 200/201): set by the middleware in `app/main.py` for exactly these two paths, so no cache can ever hold key material or a cacheable "no key yet" 404; an unhandled error answers the same bare 500 as every route, with the header added, and the header overwrites any value another component set on these two paths. The share key columns are pinned to the canonical base64url shape by a database CHECK as well (`account_keys_share_key_shape`): base64url alphabet, exact length, and for the two 32-byte keys a canonical last character — the same rule `decode_b64url` enforces at the API boundary. The log rule: the data layer's DEBUG lines print the SQL text and the number of parameters, never a parameter value (no wrap, no salt, no row value at any level); a failed row write appears as its class name and SQLSTATE in every line that carries it, the traceback of an unhandled exception included. The app's own lines and the lines of the server's error logger are JSON on stdout and stderr at the level `LOG_LEVEL` names (`core/config.py`, default INFO), and uvicorn's access lines stay.

| Method | Path | Description |
|---|---|---|
| GET | `/api/account/key` | `404 {"code": "account_key_missing"}` or `{v: 1, kdf: {id: "PBKDF2-SHA256", iterations}, salt, mk_wrapped_pass, mk_wrapped_recovery, public_key, previous_public_key, share_privkey_wrapped, updated_at}` (base64url strings; the three share key fields are `null` until the user sets them, Stage 3 sharing). |
| PUT | `/api/account/key` | Body: the same shape plus, for a replace, `prev_updated_at`. **201** on create, **200** on replace. Validation is strict, every violation **400**: canonical base64url (no padding, no wrong alphabet, no non-canonical trailing bits), salt 16 bytes, wraps 60 bytes, `kdf.iterations` an integer 600,000–10,000,000, `kdf.id` exactly `PBKDF2-SHA256`, `v` = 1. The share key fields (`public_key`, `share_privkey_wrapped`) are optional: absent or `null` keeps the stored value (an old client's rewrap changes nothing; the server never clears a share key), a present value must be canonical base64url — `public_key` exactly 32 bytes, `share_privkey_wrapped` exactly 60 bytes. A replace that changes `public_key` is a rotation: the old value moves to `previous_public_key` (server-managed; a body that carries it is ignored). `previous_public_key` rides the same read paths as `public_key`. Replace is a compare-and-swap on `updated_at` (S5): without `prev_updated_at`, with a stale or unparseable value, or lost to a concurrent replace → **409 `account_key_conflict`**. When the account has no row, **201 comes only without `prev_updated_at`** (a setup); a body that carries `prev_updated_at` (a replace) and finds no row answers **409 `account_key_conflict`** and stores nothing: a replace that finds no row means the record the caller saw is gone, and it is never created. |

## Internal — Share key lookup (JWT session or personal API key with read)

Source: `app/internal/share_keys.py` (mounted under `/api`). `GET /api/users/{username}/share-key` serves another user's share `public_key` and `previous_public_key` (Stage 3 sharing): a session or a personal API key with `read`; **team keys (`sht_`) are refused with 403 `team_key_not_allowed`**, like `/api/account/key`. **Every miss answers the same 404 `share_key_unavailable`** — an unknown or malformed username, a profile without a share key, and a stored key that is unusable for sharing — so the answer never reveals whether a username exists; setting a share key is the opt-in to receive shares. A stored key is unusable when it is a low-order X25519 point (every peer would compute the all-zero shared secret with it): the server probes with one exchange under the scalar 8 — 8·P is the identity exactly when P's order divides 8 — and the backend's refusal marks it, per RFC 7748 §6.1. The answer carries `v`, `username`, `public_key`, `previous_public_key` (so a sharer can tell that a cached key rotated) and never the recipient's `user_id`. **`previous_public_key` is for comparison only**: a client never runs a key agreement with it — it only tells the client that a cached key rotated, and a client wraps content only against `public_key` (the ruling on the PR #66 review, Low-1; the server therefore serves it as stored and does not low-order-check it — revisit the ruling before any client that might wrap against a previous key). The lookup limit folds IPv6 to its /64 like the anonymous quota (`core/anon_quota.py` `_bucket_address`, the PR #66 review Low-4): one /64 prefix is one address. 30 lookups per minute per address (429 `rate_limit_exceeded` shape). **Every answer carries `Cache-Control: no-store` — every status, errors included** — so no cache serves a key past its rotation.

## Internal — Share grants (JWT session or personal API key; write for grant/revoke, read for the rest)

Source: `app/internal/share_grants.py` (mounted under `/api`). Read-only grants of one vault item to one recipient: the sender's client fetches the recipient's key from the A2 lookup, wraps the item's data key for it locally, and posts the opaque wrap — the server stores it and nothing else. `POST /api/vaults/{vault_id}/items/{item_id}/shares` (JSON `{username, wrap}`) — the vault must belong to the caller and hold a live item (**404 `not_found`** otherwise, never 403), the recipient must resolve like the lookup (**404 `share_key_unavailable`** on any miss), sharing to yourself is **400 `self_share_not_allowed`**, the wrap must be canonical base64url of 60 bytes (**400 `invalid_base64url`, `non_canonical_base64url` or `invalid_length`** — the shared wrap validator's codes — otherwise), and a second active grant for the same vault+item+recipient is **409 `grant_exists`** (the unique active-grant index is per vault: item ids are client-made, so two vaults can hold the same id). A sharer may hold at most **1,000 active grants in total (409 `share_limit_total`)** and **100 active grants to one recipient (409 `share_limit_per_recipient`)**; revoked grants and grants ended by a delete do not count, and grants that already exist keep working. There is no limit on what one account receives. `GET /api/vaults/{vault_id}/items/{item_id}/shares` lists an item's grants (owner only, recipient usernames included). `DELETE /api/vaults/{vault_id}/items/{item_id}/shares/{grant_id}` revokes (owner only, idempotent **204**). `GET /api/share-grants/incoming` lists the caller's active grants. **Both lists are paged**, newest first (`created_at`, then `id`): `limit` (default 100, max 200; **400 `invalid_limit`** otherwise) and `before`, the `next_cursor` of the previous answer (**400 `invalid_cursor`** otherwise). The answer is `{grants, next_cursor}`, with `next_cursor` `null` on the last page. `GET /api/share-grants/{grant_id}/item` returns `{revision, wrap, blob}` (base64 DXE1 container) **only while the grant is active and the item is not deleted** — a revoke stops the next pull, and is advisory until a DEK rotation ships: a recipient may hold plaintext already read. **Ruling (23 Dec 2026): deleting a shared item ends its grants; restoring the item does not bring them back — the owner grants again.** The database enforces it: deleting an item revokes its grants in the same transaction, so they leave the incoming list; the owner's list answers 404 while the item is deleted and shows them as `revoked` after a restore. Grant writes hit two 30-per-minute buckets, per address (`grant:`) and per account (`grant-user:`), both fail-closed (**429 `rate_limit_exceeded`** when the call cannot be counted); the reads are scoped to the caller and unlimited. **Every answer carries `Cache-Control: no-store` — every status, errors included** (the middleware in `app/main.py` covers `/api/share-grants/*`; the vault-side routes ride the `/api/vaults` prefix). The log rule: requester `user_id`, grant id and outcome only — no username, no wrap, no note text.

## Internal — Account (JWT session or personal API key with read)

Source: `app/internal/account.py` (mounted under `/api`). The caller's plan, storage limit and usage, plus the per-request size caps the API enforces today (imported from the enforcing modules, never copied). **Team keys (`sht_`) are refused with 403 `team_key_not_allowed`**, as on `/api/account/key`; no credentials → 401; a key without `read` → 403 `insufficient_scope`. **Every answer carries `Cache-Control: no-store` — every status, errors included** (the same middleware in `app/main.py` as the account-key paths): the numbers are the account's billing surface, and an error answer must not become cacheable either; the header overwrites any value another component set on these two paths.

| Method | Path | Description |
|---|---|---|
| GET | `/api/account` | `{plan: "free"\|"pro", plan_name: "Free"\|"Pro", storage_limit_bytes, storage_used_bytes, billing: {available, status, period, since, manage_url}, caps: {publish_bytes_max, upload_text_bytes_max, upload_binary_bytes_max, multi_file_member_bytes_max, encrypted_container_bytes_max, image_bytes_max}}`. `storage_used_bytes` is `account_storage_used(user_id)`; a plan set on `account_plans` with no row means Free. `billing` is the account's latest PayPal subscription (see _Billing_ below): `available` is whether billing is configured, `status` is PayPal's status in lower case or `"none"` without a subscription, `period` and `since` (the row's `created_at`) are `null` without one, and `manage_url` (where the buyer cancels on PayPal) is set with a live subscription only. With billing not configured, `billing` is `{available: false, status: "none", period: null, since: null, manage_url: null}`, read from no table. |

## Billing — Pro plans, the PayPal checkout and PayPal's webhook

Source: `app/billing/router.py` (mounted under `/api`), schema `infra/init/11_paypal_billing.sql` (= `migrations/013_paypal_billing.sql`), prices in `app/billing/config.py`, the one place they are written. All PayPal calls run server to server: no PayPal script runs on our pages, and the browser only goes to PayPal's approve page and comes back. The API never sends PayPal the account's email or name. To create the PayPal product, plans and webhook: `python -m app.billing.setup --webhook-url <https url>` (see [`billing/sandbox-test.md`](billing/sandbox-test.md) and [`billing/paypal-go-live.md`](billing/paypal-go-live.md)).

Billing is configured when `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET` and both plan ids are set (`docs/CONFIGURATION.md`, PayPal billing). Errors have the usual shape `{"detail": {"code", "message"}}`. PayPal pages this contract rests on: [Create subscription](https://developer.paypal.com/api/subscriptions/v1/subscriptions-create) and its [`application_context`](https://developer.paypal.com/api/subscriptions/v1/definitions/application_context) (marked deprecated by PayPal, still accepted for server-to-server subscriptions), [subscription status](https://developer.paypal.com/api/subscriptions/v1/definitions/subscription_status), [webhook event names](https://developer.paypal.com/api/rest/webhooks/event-names), [webhooks guide](https://developer.paypal.com/api/webhooks/overview) and [postback check](https://developer.paypal.com/api/rest/webhooks/rest).

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/api/billing/plans` | Public | `{available, currency, plans: [{period, price, interval_unit, interval_count}]}` in the order `monthly`, `yearly`. `price` is a decimal string exactly as PayPal takes it, `interval_unit` is PayPal's (`MONTH`, `YEAR`). `Cache-Control: public, max-age=300`. `available` is `false` until billing is configured; the plans are listed either way, so the web shows no checkout until `available` is `true`. |
| POST | `/api/billing/subscriptions` | JWT (a Firebase session only: an API key answers 401) | Starts a Pro subscription. Body `{"period": "monthly" \| "yearly"}`; any other body is 400 `unknown_period`. Rate limited to 5 a minute per user (429 with `Retry-After`). **201** `{subscription_id, period, status: "APPROVAL_PENDING", approve_url}`: open `approve_url` in the browser; PayPal then sends the buyer to `{FRONTEND_URL}/dashboard/billing/welcome`, or to `{FRONTEND_URL}/dashboard/billing/cancelled` when the buyer cancels. `approve_url` is present only when PayPal's approve link is on `www.sandbox.paypal.com` (sandbox) or `www.paypal.com` (live); otherwise the key is absent. Nothing is active yet: the plan changes when PayPal's webhook says the subscription is `ACTIVE`. **409 `already_subscribed`** when the account already has a subscription in `APPROVED` or `ACTIVE`. A subscription still in `APPROVAL_PENDING` is answered again when the period is the same: 201 with that `subscription_id` and the approve link PayPal still holds for it, and nothing is cancelled or created. When PayPal already holds it as `APPROVED` or `ACTIVE`, the answer is 409 `already_subscribed`. For another period, or when PayPal gives no approve link on the right host, the pending one is cancelled at PayPal (best effort) and its row closed, then a new one is started. **503 `billing_not_configured`** when billing is off. **502 `paypal_unavailable`** when PayPal fails; no row is left behind. |
| POST | `/api/webhooks/paypal` | PayPal (the signature is checked by PayPal's own postback) | Receives one event. Nothing is stored or changed before PayPal's `verify-webhook-signature` answers `SUCCESS`: a `FAILURE` answer is 400, and PayPal unreachable is 503 (PayPal then sends the event again, up to 25 times over 3 days). A body over 256 KB is 413, invalid JSON 400, a missing `paypal-*` signature header or no configured webhook id 400. Rate limited to 120 posts a minute per IP (429 with `Retry-After`; PayPal then sends the event again). **200** `{result}` for every verified event, with `result` one of `applied`, `duplicate`, `unknown`, `stale`, `blocked` or `ignored` (an event type the API does not handle). Only `BILLING.SUBSCRIPTION.CREATED`, `ACTIVATED`, `UPDATED`, `CANCELLED`, `SUSPENDED`, `EXPIRED`, `BILLING.SUBSCRIPTION.PAYMENT.FAILED`, `PAYMENT.SALE.COMPLETED`, `PAYMENT.SALE.REFUNDED`, `PAYMENT.SALE.REVERSED`, `PAYMENT.CAPTURE.REFUNDED` and `PAYMENT.CAPTURE.REVERSED` are applied. |

How an event moves an account (`apply_paypal_event`, one transaction per event): an event id applies once (a replay is `duplicate`); per subscription, events apply in PayPal's `create_time` order (an older one is `stale`; a checkout that closes a pending subscription sets that time, so its `CREATED` event, which PayPal sends seconds later, is stale too); `ACTIVE`, or a completed sale, puts the account on Pro; after `SUSPENDED`, `CANCELLED` and `EXPIRED` the plan is written again from the account's rows, so the account is on Pro exactly while one of its subscriptions is `ACTIVE`; `APPROVAL_PENDING` and `APPROVED` change no plan. An account holds at most one live subscription (`APPROVAL_PENDING`, `APPROVED`, `ACTIVE`): a second one that would go live is `blocked`, and is then cancelled at PayPal (best effort); one error line names it and says that its first payment needs a refund by hand in the PayPal dashboard. No transition deletes or changes user content. After a downgrade everything stays and stays readable, and each new upload is refused with 413 `storage_limit` once the account is over the Free limit.

Every sale PayPal reports with `PAYMENT.SALE.COMPLETED` is on record first (`paypal_sales`: the sale id, the subscription id, the amount as PayPal writes it, the time of the sale), whatever `apply_paypal_event` then answers. A refund names that sale. The call decides the event: a v1 refund (`POST /v1/payments/sale/{id}/refund`) sends `PAYMENT.SALE.REFUNDED` and carries the sale id and PayPal's refunded total so far in its resource; a v2 refund (`POST /v2/payments/captures/{id}/refund`) sends `PAYMENT.CAPTURE.REFUNDED` and names the sale through its capture, the last path segment of the resource link with rel `up`, with the running total as `seller_payable_breakdown.total_refunded_amount`. Which of the two a refund made in PayPal's dashboard sends is not verified; both are handled. A **full refund** of the newest sale of a live subscription (PayPal's refunded total reaches the amount of the sale, so several partial refunds can add up to it) closes the subscription with the refund event itself: `applied`, the account is on Free, and the subscription is cancelled at PayPal (best effort). A **partial refund**, a full refund of an older sale, and a refund for a subscription that is already closed are `ignored`. `PAYMENT.SALE.REVERSED` (PayPal takes a sale back; a chargeback is one reason) and `PAYMENT.CAPTURE.REVERSED` (PayPal reverses a payment capture; its resource id is the capture id) are handled like a full refund of that sale. Both families stand under `PAYPAL_FULL_REFUND_ENDS_PRO` (default on): off, each of these events is `ignored`. A refund for a sale that is not on record is `ignored` with one warning; a capture event records no sale, it has no billing agreement id.

Stored PayPal data is ids, statuses, times and sale amounts: subscription id, plan id, period, status, event ids and times, and for each sale its amount and currency. No table has a payer, card or address column. The log holds ids, statuses and event types only: never a body, a header value, a payer email or name, the client secret or an access token (enforced by `tests/test_billing_paypal.py`). The two return URLs are fixed paths under `FRONTEND_URL`: `/dashboard/billing/welcome` and `/dashboard/billing/cancelled`.

## Internal — Encrypted shares (DXE1, JWT session or API key with write)

Source: `app/internal/e2ee.py` (mounted under `/api`). The server stores ciphertext only: the container object at `shares/<slug>/<token>.dxe` in the `html-files` bucket (`application/octet-stream`) is the content, exactly as uploaded — a fresh key per write, so a write never overwrites a live container and the wrapped key in the row and the object behind it always come from the same write. The server checks only the `DXE1` magic and the size cap — it never decrypts, extracts text, detects a language, or makes a thumbnail, and encrypted rows are left out of search, explore, trending, every public listing, preview, oEmbed and the OG image. Container cap: **54,067,216 bytes** (16 + 52,428,800 plaintext + 32 × 51,200 chunks at the 1 KiB minimum); larger → **413 `container_too_large`**, wrong magic → **400 `bad_container`**. `dek_wrapped_owner` must be canonical base64url of 60 bytes (400 otherwise). Rate limited like the other write endpoints.

| Method | Path | Description |
|---|---|---|
| POST | `/api/encrypted` | Multipart: `file` (the DXE1 container), `dek_wrapped_owner`, plus the publish-style options `is_private?`, `expires_in?`, `burn_after_reading?`, `one_time_download?`, `password?`, `max_downloads?`, `custom_slug?` (409 if taken). `password` must be 1–72 UTF-8 bytes (**400 `invalid_password`**, checked before anything is stored — bcrypt's own limit); `custom_slug` must be 1–100 characters of `a-z`, `0-9` and `-` with at least one letter or digit (**400 `invalid_slug`**). The row is inserted first — its unique slug is the atomic claim — and the container uploads second, to the fresh key the row already names; a failed upload removes the claim row and, best effort, whatever the failed upload left at that key. Returns the publish response shape plus `encrypted: true`, `enc_version: 1`. The row carries no title, no extracted text, no language; `filename` is `<slug>.dxe`. |
| PUT | `/api/encrypted/{slug}` | Owner only. Multipart: `file`, `dek_wrapped_owner`, optional `is_private?`, `expires_in?`, `max_downloads?`. A share with member files in `share_files` is refused **409 `multipart_share_unsupported`** before anything is read, uploaded or removed (Stage 1 encrypts single-container shares only). Encrypted → encrypted: the previous container becomes a version with its own `dek_wrapped_owner`, `enc_version` and `file_size`, the new container is uploaded to a fresh key `shares/<slug>/<token>.dxe`, and the row update is conditional on the `enc_version` and `storage_path` this request read — a second encrypted writer loses because the row's `storage_path` has moved to the other request's key, answers **409 `share_state_conflict`**, takes its snapshot row and uploaded container back down, and never overwrites a live container; the superseded key the row pointed at is removed after a won write. Plain → encrypted (S2): the earlier plain objects and history are removed in a fixed order — new container first, then the plain objects (a removal failure answers 500 with the share row untouched and the just-uploaded container dropped), then the version rows, the revision rows, and only then the share row; there is no multi-statement transaction, every partial state is still a plain share, and a retry completes the work. The share-row update is conditional on the plain state this request read: a competing owner write that made the row encrypted first (a raced restore) answers **409 `share_state_conflict`** and takes the just-uploaded container back down. After the row update the plain past is swept again best effort, in three independent blocks (revision rows, plain version rows with their snapshot objects, orphan plain snapshots): a failure in one block never skips the next and never fails the request. The plain → encrypted step also retires the page's uploaded editor images (`public/uploads/<uid>/<name>` recorded in `image_uploads`): the keys are collected twice — while the plain page can still be read (a read failure other than a missing page answers **500 `Failed to read the page before encrypting it; retry the request`** and removes nothing), and again just before the row write — and retired right after the plain objects are removed, so a failed attempt leaves no image for a retry to miss. An image another live plain page of the same owner still references stays: every live plain share of the owner is read in pages of 100 (objects are read whole, one at a time, at most 50 per request; an object larger than 4 MiB counts as referencing every undecided key, and a longer object list keeps the remaining keys — each keep says so in one log line with its reason). Burn, `DELETE /api/shares/{slug}`, an expired share's read and the expiry loop retire a plain page's images the same way, best effort. Clients inline a page's images before sealing it. |

Log rule: at the default level (INFO) no handler on these paths logs a body, a header value, a query string or any request field other than slug, sizes, ids and status (enforced by `tests/test_e2ee_log_rule.py`). At DEBUG the data layer's lines print the SQL text and the number of parameters, never a parameter value (no wrap, no page text, no row value at any level); a failed row write appears as its class name and SQLSTATE in every line that carries it, the traceback of an unhandled exception included. The app's own lines and the lines of the server's error logger are JSON on stdout and stderr at the level `LOG_LEVEL` names (`core/config.py`, default INFO); uvicorn's access lines stay.

## Internal — Encrypted vaults and sync (Stage 2, JWT session or personal API key)

Source: `app/internal/vaults.py` (mounted under `/api`), schema `infra/init/10_vaults.sql` (= `migrations/012_vaults_sync.sql`). The server stores and returns **ciphertext only**: an item is one DXE1 container plus its wrapped data key, a vault's name is a DXE1 container or absent. `vaults` and `vault_items` have no title, path, tag, link, type or preview column, and CHECK constraints (`vaults_e2ee_ciphertext_only`, `vault_items_e2ee_ciphertext_only`) refuse a row that is not ciphertext. Auth: a Firebase session, or a personal `shk_` key (`read` scope for GET, `write` for the rest); a team key is **403 `team_key_not_allowed`**, and a key without the needed scope is **403 `insufficient_scope`** `{required: "read"|"write"}` on any route. A vault is found only through its owner: another account's vault and an id that does not exist both answer **404 `vault_not_found`**; a path id that is not a UUID is a 404 too, never a 422. Every response is `Cache-Control: no-store`. Errors have the usual shape `{"detail": {"code", ...}}`.

**Bounded bodies.** On the vault routes a request is refused before its body is read: a declared `Content-Length` over the cap is **413** at once (`item_too_large {max_bytes}` for `PUT .../items/{id}`, cap = 10 MiB + 64 KiB of multipart overhead; `body_too_large {max_bytes}` for every other vault route, cap 64 KiB), a streamed (chunked) body is aborted with the same 413 when it passes the cap, and a writing request (POST / PUT / PATCH) is authenticated (401 / 403 above) before its body is read. Numbers (`expected_revision`, `since`, `limit`) are **ASCII digits only**: `+1`, `1_0`, ` 5 `, `-1` and digits of other scripts are 400.

**Write limit.** Every vault write (create, rename, delete a vault; push or delete an item) counts against **120 writes per minute per user** (session or key alike): over it is **429** with `Retry-After`, nothing written. Reads are not counted.

Sync model: each vault has a monotonic **cursor** (`change_seq`). Every create / replace / delete of an item takes the next number, so an item carries `seq` = the cursor of its latest change and a pull "since N" returns every item whose latest change is after N, oldest first, tombstones included. A push names the revision it is based on (`expected_revision`); the compare-and-set runs in one SQL function under the vault row's lock, so of two racing pushes exactly one wins and the other gets a 409 and writes nothing.

Item shape (`ItemMeta`): `{id, revision, seq, deleted, enc_version, size_bytes, created_at, updated_at}`. A full item (`Item`, in pulls, 409 bodies and `GET .../items/{id}`) adds `dek_wrapped` (80-char base64url) and `blob` (standard base64 of the DXE1 container), both `null` on a tombstone (`deleted: true`, `size_bytes: 0`, bytes freed). Vault shape: `{id, name (base64 DXE1 or null), name_dek_wrapped (or null), cursor, created_at, updated_at}`.

| Method | Path | Auth | Request | Success | Errors |
|---|---|---|---|---|---|
| POST | `/api/vaults` | write | JSON `{name?, name_dek_wrapped?}` (both or neither; `name` = standard base64 of a DXE1 container ≤ 4096 bytes) | 201 vault | 403 `vault_limit_reached` `{vault_limit, vault_count}` (Free 1, Pro 10); 400 `invalid_name`, `bad_container`, `invalid_body`, `invalid_base64url`, `non_canonical_base64url`, `invalid_length`; 413 `name_too_large`, `body_too_large`; 429 (upload limit 10/min/IP, write limit 120/min/user) |
| GET | `/api/vaults` | read | | 200 `{vaults: [vault], vault_limit}` oldest first | 401/403 |
| GET | `/api/vaults/{vault_id}` | read | | 200 vault | 404 `vault_not_found` |
| PATCH | `/api/vaults/{vault_id}` | write | JSON `{name, name_dek_wrapped}` (both null clears the name) | 200 vault | 400 as create; 404 `vault_not_found`; 413 `body_too_large`; 429 (write limit) |
| DELETE | `/api/vaults/{vault_id}` | write | | 204 (the vault, its items and their bytes are deleted for good) | 404 `vault_not_found`; 429 (write limit) |
| GET | `/api/vaults/{vault_id}/changes?since=<cursor>&limit=<1..200>` | read | `since` default 0, `limit` default 100 | 200 `{items: [Item], cursor, has_more}`: pass `cursor` back as `since` while `has_more`. A page ends at `limit` items or about 8 MiB of ciphertext (the first item is always returned); an item shows once, at its latest revision; tombstones are included; an empty page keeps `cursor` = `since` | 400 `invalid_cursor`, `invalid_limit`; 404 `vault_not_found` |
| GET | `/api/vaults/{vault_id}/items/{item_id}` | read | | 200 `Item` (a tombstone has `deleted: true`, no blob) | 404 `vault_not_found`, `item_not_found` |
| PUT | `/api/vaults/{vault_id}/items/{item_id}` | write | multipart: `file` (the DXE1 container, ≤ 10 MiB), `dek_wrapped`, `expected_revision?` | 201 `ItemMeta` for a create (`expected_revision` 0 or absent; the id must be new), 200 `ItemMeta` for a replace (`expected_revision` = the revision it is based on; a tombstone's revision restores the item) | 400 `bad_container`, `invalid_base64url`, `non_canonical_base64url` (a wrapped key whose last character carries stray bits: it must re-encode to itself), `invalid_length`, `invalid_expected_revision`; 403 **`item_limit_reached`** `{message, item_limit, item_count}` (a new item when the vault already holds 50,000 rows, tombstones included; nothing is written); 404 `vault_not_found`, `item_not_found` (expected > 0, id unknown); 429 (write limit); **409 `revision_conflict`** `{current_revision, current: Item}` (stale, or create of an existing id); 413 `item_too_large` `{max_bytes}`; 413 `storage_limit` `{message, used_bytes, limit_bytes}` (nothing is written) |
| DELETE | `/api/vaults/{vault_id}/items/{item_id}?expected_revision=N` | write | `expected_revision` ≥ 1 required | 200 `ItemMeta` of the tombstone (`deleted: true`, revision + 1, bytes freed); the same call on a tombstone at its revision answers 200 with no new change | 400 `invalid_expected_revision`; 404 `vault_not_found`, `item_not_found`; **409 `revision_conflict`** as above; 429 (write limit) |
| GET | `/api/vaults/{vault_id}/export` | read | | 200 `application/zip` (`Content-Disposition: attachment`): `manifest.json` `{format: "dropitx-vault-export", version: 1, vault: {id, name, name_dek_wrapped, cursor}, exported_at, items: [{id, revision, seq, deleted, size_bytes, updated_at, enc_version, dek_wrapped, path}]}` and `items/<id>.dxe` for every live item (`path` is null for a tombstone). The export ends at the vault's cursor when it started; an item changed after that is not in it (pull since `vault.cursor`). Nothing is decrypted. The zip is built page by page (the manifest is streamed through a scratch file, never held whole in memory) on a pool of 2 workers shared by all exports | 404 `vault_not_found`; 429 (bulk-download limit, 10/min/IP); 503 `export_busy` (`Retry-After: 5`; 2 building and 8 waiting already) |

Quota: item bytes count in `account_storage_used()` (rule g in `10_vaults.sql`, which redefines the function with `09_plans_storage.sql`'s rules a–f; apply the files in order). **Every vault item row also costs a fixed 512 bytes** (`vault_row_overhead_bytes()`), tombstones included: a new item pays blob + 512, a replace pays only the change in blob size, a delete frees the blob but keeps the row and its 512. A vault holds at most **50,000 item rows** (live + tombstones; 403 `item_limit_reached`); purging old tombstones is not built yet. A push is checked only when it grows the account (a shrink or a delete never fails), at the limit exactly is allowed, and a refused push (413 `storage_limit`) changes no row and no cursor. The vault count per plan is `plans.vault_limit` (Free 1, Pro 10; no row in `account_plans` means Free), counted under a per-account lock, so racing creates cannot pass the limit.

The quota gate of every other storing path (`ensure_storage_capacity`: shares, images, file requests, versions) reads the usage through `account_storage_used_locked()`, which takes the same per-account lock as the vault writes, so a check waits for a vault push in flight and sees its committed bytes. The lock covers the read, not the caller's following write: two storing requests can still pass the check together and overshoot by at most their own sizes. `GET /api/account` reads unlocked.

Log rule: no handler here logs a body, a header value, a query string or any request field other than ids, sizes, revisions and status; failed database calls are logged as exception class and SQLSTATE only (enforced by `tests/test_vaults_sync.py::test_plain_text_never_reaches_logs_or_database`). The server's own access log (uvicorn) does write each request's path and query string; on the vault routes those hold only ids, revisions, cursors and page sizes, never a name, title or ciphertext (those travel in bodies).

## Internal — Upload (JWT optional)

Source: `app/internal/upload.py` (mounted under `/api`). Optional JWT (associates file with the user when present). Both routes hit the upload rate-limit bucket.

| Method | Path | Description |
|---|---|---|
| POST | `/api/upload` | Upload a single file (multipart `file`). Query/form options include `encrypted`, `encryption_iv`, `encryption_salt`, `burn_after_reading`, `one_time_download`, `expires_in`, `max_downloads`, `password`, `language`. |
| POST | `/api/upload/batch` | Upload up to 20 files as a group; returns a group slug + per-file URLs. Multipart `files[]`, `max_downloads?`, `expires_in?`, `password?`. |

## Internal — Multi-file Upload (JWT optional)

Source: `app/internal/multi_upload.py` (mounted under `/api`). Model `MultiFileResponse` inline.

| Method | Path | Auth | Description |
|---|---|---|---|
| POST | `/api/upload/multi` | JWT optional | Upload up to 20 files (`_MAX_FILES`) as a single share. Multipart: `files[]`, `title?`, `custom_slug?`, `is_private?`, `password?`. Returns `MultiFileResponse(slug, url, delete_token, files[], file_count)`. |
| GET | `/api/shares/{slug}/files` | Public | List files attached to a multi-file share. A share with `enc_version` has no member-file list and answers **409 `encrypted_share_conflict`**. |

## Internal — Images (JWT)

Source: `app/internal/images.py` (mounted under `/api`).

| Method | Path | Description |
|---|---|---|
| POST | `/api/images/upload` | Upload an editor image. Max 5 MB; allowed types PNG/JPG/GIF/WebP. Requires JWT. |

## Internal — Download (Public)

Source: `app/internal/download.py` (mounted under `/api`).

| Method | Path | Description |
|---|---|---|
| GET | `/api/download/group/{slug}` | Stream all files in a share group as a single ZIP, with `Cache-Control: no-transform`. 404 if group has no files. |

## Internal — File Requests (owner, JWT)

Source: `app/internal/file_requests.py` (mounted under `/api`). Owner-side management of request links (the uploader-facing pair is under _Public — File Requests_ above). Note: although these are mounted via `internal_router` at `/api`, their paths carry the `/dashboard` segment, so the full paths are `/api/dashboard/requests…`. Models from `models/file_request.py`.

| Method | Path | Description |
|---|---|---|
| POST | `/api/requests` | Create a request link. Body `FileRequestCreate(title?, description?, max_files, max_file_size_mb, expires_in, require_name, require_email)`. |
| GET | `/api/dashboard/requests` | List the caller's file requests. |
| GET | `/api/dashboard/requests/{request_id}/uploads` | List uploads for one request (ownership-verified). |
| PATCH | `/api/dashboard/requests/{request_id}` | Update a request (title/description/limits/active). Body: JSON patch. |
| DELETE | `/api/dashboard/requests/{request_id}` | Delete a request and all its uploads. |

## Internal — CLI Upload (API key optional)

Source: `app/internal/cli_upload.py` (router prefix `/cli`, mounted under `/api`). Designed for `curl`-friendly CLI usage (multipart, raw body, or piped text). Optional `X-API-Key` header links the upload to a user. Both routes hit the upload rate-limit bucket and return the share URL in both the JSON body and `X-DropItX-URL` / `X-DropItX-Slug` headers.

| Method | Path | Description |
|---|---|---|
| POST | `/api/cli/upload` | Upload a file or raw body. Form/query: `file?`, `password?`, `expires?`, `burn?`, `slug?`, `X-API-Key?`. |
| POST | `/api/cli/upload/text` | Upload text directly (for pipes). Form: `content` (required), `filename?`, `password?`, `expires?`, `burn?`, `slug?`, `X-API-Key?`. |

---

## Representative request/response shapes

**Create a document (API key):**

```bash
curl -X POST https://api.dropitx.site/api/v1/documents \
  -H "Authorization: Bearer shk_xxx" \
  -H "Content-Type: application/json" \
  -d '{"content": "# hello", "filename": "readme.md"}'
```

```json
{
  "id": "uuid",
  "slug": "abc123",
  "filename": "readme.md",
  "content": "# hello",
  "is_private": false,
  "view_count": 0,
  "encrypted": false,
  "burn_after_reading": false,
  "one_time_download": false,
  "created_at": "2026-08-09T12:00:00Z",
  "updated_at": "2026-08-09T12:00:00Z"
  }
```

**Create an API key (JWT) — raw key returned once:**

```json
{
  "id": "uuid",
  "name": "CI key",
  "key_prefix": "shk_abc",
  "key": "shk_abcdefghijklmnopqrstuvwxyz0123456789",
  "team_id": null,
  "created_at": "2026-08-09T12:00:00Z"
}
```

**Publish from the editor (JWT)** returns `PublishResponse`:

```json
{
  "slug": "abc123",
  "url": "https://dropitx.com/s/abc123",
  "filename": null,
  "title": "My snippet",
  "encrypted": false,
  "burn_after_reading": false,
  "one_time_download": false,
  "expires_at": "2026-08-16T12:00:00Z",
  "password_protected": false
}
```

## OpenAPI / introspection

The full machine-readable contract is generated by FastAPI from the same decorators documented here:

- Swagger UI — `GET /docs`
- ReDoc — `GET /redoc`
- OpenAPI JSON — `GET /openapi.json`

Tag groupings (set in `app/main.py:28-51`) match the section headings above.
