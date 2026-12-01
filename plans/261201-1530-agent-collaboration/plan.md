# Agent collaboration (P0 + P1) — implementation plan

**Spec:** [`spec.md`](./spec.md) · **Goal:** make DropItX safe and practical as a shared page between AI agents: close the comment access hole, make comment identity come from credentials, render API-created Markdown, then add concurrency control, cross-account sharing, key scopes with authorship, "since" polling and MCP comment tools.

**Global constraints**

- One branch and one PR per row below, every PR targets `main` so CI runs. Rows in the same repo are stacked in order: a later branch starts from the previous one, and its PR says "merge after #N".
- Each fix starts with a regression test that fails on the parent commit; the PR body carries the failing-then-passing output.
- Schema: additive, idempotent `infra/init/NN_*.sql` only (see spec §3); P0 has no schema change.
- API tests are live-DB tests in the style of `tests/test_share_access_control.py` (`seed` fixture, `act_as`, real Postgres + object storage); API-key requests use real keys inserted by the fixture, not dependency overrides.
- No merge, no deploy. Commits and PRs carry no AI attribution.

## PR table

| # | Repo | Branch | Gaps | Depends on |
|---|---|---|---|---|
| D | dropitx-api | `docs/agent-collab-spec` | spec + this plan | — |
| A1 | dropitx-api | `fix/comment-access-and-identity` | G1, G2 | — |
| A2 | dropitx-api | `fix/bare-mime-type` | G3 (API) | — |
| F1 | dropitx | `fix/markdown-mime-and-comment-password` | G3 (web), G1 (web companion) | — |
| A3 | dropitx-api | `feat/document-revision-cas` | G5 | A1 |
| A4 | dropitx-api | `feat/key-scopes-authorship` | G7 | A3 |
| A5 | dropitx-api | `feat/share-access-grants` | G6 | A4 |
| A6 | dropitx-api | `feat/activity-since` | G8 | A5 |
| C1 | dropitx-cli | `feat/mcp-comments-revisions` | G4, G12, client side of G5/G8 | A1, A3, A6 (contract) |

## P0

### A1 — comments follow share visibility; identity from credentials (G1, G2)

Files: create `app/public/comment_access.py`; modify `app/public/comments.py`; tests `tests/test_comment_access.py`; update the three stale `TestShareComments` 422 expectations only if their behaviour changes (it does not: `author_name` stays optional).

1. Tests first (`tests/test_comment_access.py`), each on a real seeded share:
   - private share: anonymous, another user, another user's API key → list 404 and post 404 (body equal to a missing slug); owner (JWT) and owner's key → 200.
   - password share: anonymous without header → 401; wrong `X-Share-Password` → 401; correct header → 200; owner → 200 without header.
   - team key on a private team share → 404.
   - post with the owner's API key → `user_id` = owner, `author_name` = key name, `verified` true, even when the body says `"author_name": "Phuong (spoofed)"`.
   - post with an unknown `shk_` key → 401 (not an anonymous comment).
   - JWT user with a profile `display_name` → stored as that name.
   - `parent_id` of a comment on another share → 400.
   - public share, anonymous post → 200, `verified` false, body name kept.
2. Run on `main`: these fail. Implement `resolve_commenter(request)` and `load_comment_share(...)` per spec §4, wire both routes, add `verified` to the response models.
3. Full suite green locally and in CI.

### A2 — store the bare media type (G3, API)

Files: `app/v1/document_helpers.py` (new `bare_mime()`; `mime_type` column gets the bare type, storage `content-type` keeps the charset), `app/v1/documents.py`; test in `tests/test_v1_document_mime.py`.

1. Test: create `notes.md` and `page.html` through `POST /api/v1/documents` with a real key → row `mime_type` is `text/markdown` / `text/html`; storage object content type still declares `charset=utf-8`. Fails on `main`.
2. Implement; suite green.

### F1 — frontend: Markdown with parameters, comment password (G3 web, G1 companion)

Files: create `lib/mime.ts`, `lib/mime.test.mjs`; modify `components/share-file-content.tsx`, `components/share-content-area.tsx`, `components/share-page-client.tsx`, `app/(content)/embed/[slug]/page.tsx`, `lib/file-utils.ts`, `components/comments-section.tsx`; `package.json` script `test`; `.github/workflows/ci.yml` step `npm test` (before Build).

1. Test (`node --experimental-strip-types --test`): `isMarkdownMime("text/markdown; charset=utf-8")` and `"Text/Markdown"` are true, `"text/html"` false; a source guard asserts no component compares a mime type with `=== "text/markdown"` / `=== "text/html"` directly. The guard fails on `main` and names the four sites.
2. Implement the helper, use it everywhere; `CommentsSection` gets an optional `password` prop and sends `X-Share-Password` on list and post; `ShareContentArea`/`SharePageClient` pass the password they hold.
3. `npm run lint`, `npm run typecheck`, `npm test`, `npm run build` green.

## P1

### A3 — optimistic concurrency (G5)

Files: create `infra/init/04_document_revision.sql`; modify `app/v1/documents.py`, `app/v1/revisions.py` (`save_revision` takes the explicit number), `models/share.py` if needed; tests `tests/test_document_revision_cas.py`.

Tests first: new document has `revision` 1 and `ETag: "r1"`; PATCH without precondition → 2; PATCH with `expected_revision: 1` after that → 409 with `current_revision: 2` and content unchanged; `If-Match: "r2"` → 200 → 3; snapshot numbers equal the replaced revision; restore bumps the revision and honours `expected_revision`; backfill sets `revision = max snapshot + 1` on a share seeded with snapshots before the file runs.

### A4 — key scopes and authorship (G7)

Files: create `infra/init/05_authorship.sql`; modify `app/dependencies.py` (`ApiKeyAuth.key_name`, `.scopes`, `require_scope()`), `models/api_key.py` + `app/v1/keys.py` (accept/return `scopes`), `app/v1/documents.py`, `app/v1/revisions.py`, `app/public/comments.py`; tests `tests/test_key_scopes.py`, `tests/test_authorship.py`.

Tests first: a `read`-only key gets 403 `insufficient_scope` on create/patch/delete/comment and 200 on get/list; an empty-scope key can do everything; unknown scope at creation → 422; update with key "codex" then key "claude" → document `updated_by.key_name` is "claude" and the snapshot of revision 2 has author "codex"; comment with key → `author_type` "api_key" and `api_key_id` stored.

### A5 — share a private page with another account (G6)

Files: create `infra/init/06_share_access.sql`, `app/v1/access.py`; modify `app/public/_share_auth.py` (async `viewer_access`), `app/v1/document_helpers.py` (`find_document` honours grants), `app/v1/documents.py` (`scope=shared`), `app/public/shares.py` (content/meta), `app/public/comment_access.py`; tests `tests/test_share_access_grants.py`.

Tests first: owner grants `viewer` to user B by username → B's personal key reads content, revisions and comments of the private share, cannot post a comment (403) or patch (403); `commenter` posts; `editor` patches but cannot delete, change privacy or grant (403); B's web session reads `/api/shares/{slug}/content`; revoke → 404 again; non-owner calling the access routes → 404; unknown username → 404; `scope=shared` lists exactly the granted documents; password is bypassed for grantees.

### A6 — since filters and activity fields (G8)

Files: `app/public/comments.py`, `app/v1/revisions.py`, `app/v1/documents.py`; tests `tests/test_activity_since.py`.

Tests first: three comments at known times → `since` returns only the newer ones, oldest first; invalid `since` → 422; revisions `since` likewise; `GET /api/v1/documents/{slug}` has `comment_count` and `last_comment_at`.

### C1 — MCP comment tools and client support (G4, G12)

Files (`dropitx-cli`): `src/v1-client.ts`, `src/mcp-server.ts`, `src/program.ts`, `README.md`, `skills/` text if it lists tools; tests in `tests/v1-client.test.ts`, `tests/mcp-server.test.ts`, `tests/cli.test.ts`.

Tests first (vitest, mocked HTTP as the existing tests do): `list_comments`/`add_comment` call the right routes with the key and pass `since`/`parent_id`; `update_page` sends `expected_revision` and maps 409 to the "page changed, re-read and merge" error; `get_page` surfaces `revision`; every content-returning tool description carries the untrusted-data sentence. CI matrix (Node 20, 22) green.

## Verification at the end

- Every PR: CI green, regression output in the body.
- A local end-to-end run against the API branch (local Postgres + object storage): two keys on two accounts, grant `editor`, one agent writes revision 2, the other's stale write gets 409, comments with `since` show only the new message. No write to dropitx.site before deploy.
