# Memos API reference

This is the endpoint catalogue for the Memos (usememos.com) REST API - both
the official cloud offering and any self-hosted instance (Docker, bare
binary, behind a reverse proxy, etc.). It's a companion to
`scripts/memos_client.py`; read `SKILL.md` first for the workflow, then come
here for exact request/response shapes, or when you need `raw` passthrough
because a wrapped subcommand doesn't cover what you need.

Everything here was verified against a live Memos v0.29.1 instance (the
`main`-branch API schema, current as of mid-2026), not just read off the
docs site - a few of the notes below (marked **gotcha**) contradict what
you'd assume from the OpenAPI spec alone.

## Table of contents

- [Fundamentals](#fundamentals)
- [Gotchas that will bite you](#gotchas-that-will-bite-you)
- [Auth service](#auth-service)
- [Instance service](#instance-service)
- [Memo service](#memo-service)
- [Attachment service](#attachment-service)
- [User service](#user-service)
- [Shortcut service](#shortcut-service)
- [Identity provider service](#identity-provider-service)
- [AI service](#ai-service)

## Fundamentals

- Base URL: `{server}/api/v1` (e.g. `https://memos.example.com/api/v1`, or
  `http://localhost:5230/api/v1` for a local instance).
- Auth: `Authorization: Bearer <token>` on every request except the very
  first bootstrap call and a few explicitly public ones (`GetMemoByShare`,
  `SignIn`). Two kinds of token work:
  - **Personal Access Token (PAT)** - long-lived, created via
    `user pat-create`, looks like `memos_pat_xxxx`. Use this for scripts and
    automation; it's what `scripts/memos_client.py` expects in `MEMOS_API_KEY`.
  - **Session access token** - short-lived JWT returned by `signin`, expires
    in about 15 minutes. Fine for one-off interactive testing, not for
    anything long-running.
- Resource names are paths, not opaque IDs: `memos/{id}`, `users/{username}`,
  `attachments/{id}`, `users/{username}/personalAccessTokens/{id}`,
  `users/{username}/shortcuts/{id}`, `identity-providers/{id}`,
  `instance/settings/{KEY}`. Most GET/PATCH/DELETE endpoints are literally
  `{server}/api/v1/{resource_name}` - so once you have a `name` field from a
  list or create response, you rarely need to build paths by hand.
- Pagination: list endpoints take `pageSize` and `pageToken` query params and
  return `nextPageToken` in the body; an empty `nextPageToken` means you're
  on the last page. `scripts/memos_client.py`'s `--all` flag on list
  subcommands follows this automatically.
- Filtering: several list endpoints take a `filter` query param using a CEL
  (Common Expression Language) grammar per Google AIP-160, e.g.
  `visibility == "PUBLIC"`, `tag_search.contains("work")`. Shortcuts
  (`shortcut create --filter ...`) are just named, saved versions of these
  filter strings - grab one with `shortcut list` and reuse its `filter`
  value directly in `memo list --filter`.
- Errors: non-2xx responses return `{"code": <grpc code>, "message": "...", "details": [...]}`.
  Common codes: `3` = INVALID_ARGUMENT, `5` = NOT_FOUND, `7` = PERMISSION_DENIED,
  `16` = UNAUTHENTICATED.

## Gotchas that will bite you

These are the details that are easy to get wrong by hand-crafting requests,
and that `scripts/memos_client.py` already handles for you. If you're using
`raw` passthrough or writing your own HTTP calls, read this section twice.

1. **Request bodies are "unwrapped" for many write endpoints.** The proto
   definitions map `CreateMemo`, `UpdateMemo`, `CreateUser`, `UpdateUser`,
   `CreateAttachment`, `UpdateAttachment`, `CreateShortcut`, `UpdateShortcut`,
   `CreateIdentityProvider`, `UpdateIdentityProvider`, and
   `UpdateInstanceSetting`/`UpdateUserSetting` with an HTTP body annotation
   like `body: "memo"` or `body: "user"`. That means the JSON body IS the
   sub-object directly - **do not** wrap it in `{"memo": {...}}` or
   `{"user": {...}}`. For example, creating the very first admin user is:
   ```
   POST /api/v1/users
   {"username": "alice", "password": "..."}
   ```
   NOT `{"user": {"username": "alice", "password": "..."}}` - the latter
   silently produces an empty username/password and a confusing
   `invalid username: ` error (the value after the colon is blank).
   Endpoints with `body: "*"` (e.g. `SignIn`, `CreatePersonalAccessToken`,
   `SetMemoAttachments`, `UpsertMemoReaction`) work the same way: the body is
   the whole request message minus whatever fields are already in the URL
   path, still flat/unwrapped.

2. **`updateMask` values must be snake_case proto field names, not the
   camelCase JSON field names used in the body.** The request body for a
   PATCH is camelCase JSON (`{"displayName": "Ada"}`), but the `updateMask`
   query parameter must reference the underlying proto field
   (`updateMask=display_name`), or you'll get
   `invalid update path: displayName`. For nested oneof fields the same
   rule applies at every path segment, e.g.
   `updateMask=general_setting.disallow_user_registration`.
   `scripts/memos_client.py`'s `--set key=value` flags handle this
   conversion for you automatically; if you use `raw` or curl directly,
   convert camelCase to snake_case yourself.

3. **Instance and user settings are oneof-wrapped, and updates currently
   *replace* the whole chosen variant rather than merging fields.** As of
   Memos 0.29.1, `UpdateInstanceSetting`'s handler has the update mask logic
   marked as a TODO and doesn't apply it - whatever you send for e.g.
   `generalSetting` becomes the entire new `GeneralSetting`, and any field
   you don't include reverts to its zero value. **Always `GET` the current
   setting first**, merge in just the field(s) you want to change, and PATCH
   the complete sub-object back. `UpdateUserSetting` behaves the same way.
   This is the single easiest way to accidentally wipe out instance
   configuration (e.g. clearing `additionalScript` while trying to flip
   `disallowUserRegistration`).

4. **`CreateMemo` only persists `content`, `visibility`, and optionally
   `createTime`/`updateTime`** - fields like `pinned` are silently ignored
   if you include them in the create body. To create a pinned memo, create
   it first, then send a follow-up `PATCH .../memos/{id}?updateMask=pinned`
   with `{"pinned": true}`. `memo create --pinned` in the client script
   already does this two-step dance for you.

5. **Attachment content is base64 in the create request, but is *never*
   returned by GET/List** (the proto field is `INPUT_ONLY` and always comes
   back empty). To fetch the actual file bytes, use the separate static
   route `GET /file/{attachment_name}/{filename}` (not under `/api/v1`),
   e.g. `GET /file/attachments/abc123/photo.png`. It takes the same Bearer
   auth header and follows the same visibility rules as the linked memo.

6. **The very first user ever created becomes admin automatically, even
   without authentication.** `POST /api/v1/users` with no `Authorization`
   header succeeds and grants `ADMIN` only when the instance has zero users;
   every subsequent unauthenticated call to that endpoint is rejected or
   creates a regular user depending on the `disallowUserRegistration`
   instance setting. This is how you bootstrap a fresh self-hosted instance
   without ever touching its web UI.

## Auth service

| RPC | HTTP | Notes |
|---|---|---|
| GetCurrentUser | `GET /api/v1/auth/me` | Like an OIDC `/userinfo` endpoint. |
| SignIn | `POST /api/v1/auth/signin` | Body: `{"passwordCredentials": {"username","password"}}` or `{"ssoCredentials": {"idpName","code","redirectUri","codeVerifier"}}`. Returns `{"user","accessToken","accessTokenExpiresAt"}` and sets a refresh-token cookie. |
| SignOut | `POST /api/v1/auth/signout` | Revokes the refresh token, clears the cookie. |
| RefreshToken | `POST /api/v1/auth/refresh` | Reads the refresh token from the cookie (so this only works in a stateful HTTP client that kept the cookie jar from `signin`). |

CLI: `whoami`, `signin`, `signout`, `refresh-token`.

## Instance service

Reading `GENERAL` is public; reading `STORAGE`/`NOTIFICATION`/`AI` requires
auth (and `AI` redacts model/language/prompt for non-admins). All writes
require the `ADMIN` role.

| RPC | HTTP | Notes |
|---|---|---|
| GetInstanceProfile | `GET /api/v1/instance/profile` | No auth needed. Returns `version`, `demo`, `admin` (may be `null`), `needsSetup` (true only when zero users exist - use this, not `admin == null`, to detect "needs first-run setup"). |
| GetInstanceSetting | `GET /api/v1/instance/settings/{KEY}` | `KEY` is one of `GENERAL`, `STORAGE`, `MEMO_RELATED`, `TAGS`, `NOTIFICATION`, `AI`. |
| BatchGetInstanceSettings | `POST /api/v1/instance/settings:batchGet` | Body `{"names": ["instance/settings/GENERAL", ...]}`. |
| UpdateInstanceSetting | `PATCH /api/v1/instance/settings/{KEY}?updateMask=...` | Body is the setting sub-object directly, e.g. `{"generalSetting": {...}}`. See gotcha #3 - this is a full replace of the chosen variant today. |
| TestInstanceEmailSetting | `POST /api/v1/instance/settings/notification:testEmail` | Body `{"email": {...}, "recipientEmail": "..."}`; both optional (falls back to stored SMTP settings / current user's email). |
| GetInstanceStats | `GET /api/v1/instance/stats` | Admin only. Database driver/size, local storage bytes. |

CLI: `profile`, `instance setting-get`, `instance setting-batch-get`,
`instance setting-update`, `instance test-email`, `instance stats`.

## Memo service

| RPC | HTTP | Notes |
|---|---|---|
| CreateMemo | `POST /api/v1/memos` | Body `{"content","visibility"}` (unwrapped - gotcha #1). Query `memoId` for a custom ID. Only content/visibility/timestamps persist (gotcha #4). |
| ListMemos | `GET /api/v1/memos` | Query: `pageSize`, `pageToken`, `state` (`NORMAL`/`ARCHIVED`), `orderBy` (e.g. `"pinned desc, create_time desc"`), `filter` (CEL), `showDeleted`. Unauthenticated calls succeed but only return `PUBLIC` memos. |
| GetMemo | `GET /api/v1/{name=memos/*}` | |
| UpdateMemo | `PATCH /api/v1/{memo.name=memos/*}?updateMask=...` | Body is the memo fields to change, unwrapped. |
| DeleteMemo | `DELETE /api/v1/{name=memos/*}` | Query `force=true` to delete even with associated data. |
| SetMemoAttachments | `PATCH /api/v1/{name=memos/*}/attachments` | Body `{"attachments": [{"name": "attachments/xyz"}, ...]}` - only `name` is needed to link an existing attachment. This *replaces* the full attachment list for the memo. |
| ListMemoAttachments | `GET /api/v1/{name=memos/*}/attachments` | |
| SetMemoRelations | `PATCH /api/v1/{name=memos/*}/relations` | Body `{"relations": [{"memo":{"name":...},"relatedMemo":{"name":...},"type":"REFERENCE"|"COMMENT"}]}`. |
| ListMemoRelations | `GET /api/v1/{name=memos/*}/relations` | |
| CreateMemoComment | `POST /api/v1/{name=memos/*}/comments` | Body `{"content": "..."}`; creates a memo that is itself linked back via a `COMMENT` relation. |
| ListMemoComments | `GET /api/v1/{name=memos/*}/comments` | |
| ListMemoReactions | `GET /api/v1/{name=memos/*}/reactions` | |
| UpsertMemoReaction | `POST /api/v1/{name=memos/*}/reactions` | Body `{"reaction": {"contentId": "memos/xyz", "reactionType": "👍"}}`. |
| DeleteMemoReaction | `DELETE /api/v1/{name=memos/*/reactions/*}` | |
| CreateMemoShare | `POST /api/v1/{parent=memos/*}/shares` | Body `{"expireTime": "<RFC3339>"}` (optional - omit for a link that never expires). Requires being the memo's creator. |
| ListMemoShares | `GET /api/v1/{parent=memos/*}/shares` | |
| DeleteMemoShare | `DELETE /api/v1/{name=memos/*/shares/*}` | |
| GetMemoByShare | `GET /api/v1/shares/{share_id}` | No auth needed - resolves a share token to its memo, `NOT_FOUND` if invalid/expired. |
| GetLinkMetadata | `GET /api/v1/memos/-/linkMetadata?url=...` | OpenGraph-style metadata (title/description/image) for a URL. |
| BatchGetLinkMetadata | `POST /api/v1/memos/-/linkMetadata:batchGet` | Body `{"urls": [...]}`. |

CLI: `memo create`, `memo list`, `memo get`, `memo update`, `memo delete`,
`memo set-attachments`, `memo list-attachments`, `memo set-relations`,
`memo list-relations`, `memo comment-create`, `memo comment-list`,
`memo reaction-list`, `memo reaction-add`, `memo reaction-delete`,
`memo share-create`, `memo share-list`, `memo share-delete`,
`memo get-by-share`, `memo link-metadata`, `memo batch-link-metadata`.

## Attachment service

| RPC | HTTP | Notes |
|---|---|---|
| CreateAttachment | `POST /api/v1/attachments` | Body `{"filename","type","content"(base64),"memo"(optional)}`, unwrapped. Server auto-detects MIME type from the filename/content if `type` is omitted, and strips EXIF from JPEG/TIFF/WebP/HEIC/HEIF images for privacy. |
| ListAttachments | `GET /api/v1/attachments` | Query `pageSize`, `pageToken`, `filter` (e.g. `mime_type=="image/png"`, `filename.contains("test")`), `orderBy`. Only lists the caller's own attachments. |
| GetAttachment | `GET /api/v1/{name=attachments/*}` | Metadata only - `content` is always empty in the response (gotcha #5). |
| UpdateAttachment | `PATCH /api/v1/{attachment.name=attachments/*}?updateMask=filename` | The only field that can actually be updated is `filename`. |
| DeleteAttachment | `DELETE /api/v1/{name=attachments/*}` | |
| BatchDeleteAttachments | `POST /api/v1/attachments:batchDelete` | Body `{"names": [...]}`, max 100 at a time. |
| (download) | `GET /file/{attachment_name}/{filename}` | Not under `/api/v1`. Returns the raw bytes. Requires the same auth as GetAttachment would. |

CLI: `attachment create`, `attachment list`, `attachment get`,
`attachment update`, `attachment delete`, `attachment batch-delete`,
`attachment download`.

## User service

Most write operations require the caller to be `ADMIN` or be updating their
own account; `DeleteUser` and role changes are admin-only.

| RPC | HTTP | Notes |
|---|---|---|
| ListUsers | `GET /api/v1/users` | Admin only in practice (returns permission errors for non-admins on most instances). Query `pageSize`, `pageToken`, `filter` (e.g. `username == "steven"`), `showDeleted`. |
| BatchGetUsers | `POST /api/v1/users:batchGet` | Body `{"usernames": [...]}`, unwrapped (`body: "*"`), max 100. |
| GetUser | `GET /api/v1/{name=users/*}` | `name` is `users/{username}`. |
| CreateUser | `POST /api/v1/users` | See gotcha #6 for first-user bootstrap. Query `userId` for a custom slug, `validateOnly=true` to dry-run. |
| UpdateUser | `PATCH /api/v1/{user.name=users/*}?updateMask=...` | Valid mask paths: `username`, `display_name`, `email`, `avatar_url`, `description`, `password`, `role` (admin only), `state` (admin only). |
| DeleteUser | `DELETE /api/v1/{name=users/*}` | Query `force=true` to delete even with associated memos. |
| ListAllUserStats | `GET /api/v1/users:stats` | Admin only. Query `state`, `filter`. |
| GetUserStats | `GET /api/v1/{name=users/*}:getStats` | Memo/tag counts, pinned memos, per-memo timestamps for activity heatmaps. |
| GetUserSetting | `GET /api/v1/{name=users/*/settings/*}` | `{setting}` is `GENERAL`, `WEBHOOKS`, or `TAGS`. |
| ListUserSettings | `GET /api/v1/{parent=users/*}/settings` | |
| UpdateUserSetting | `PATCH /api/v1/{setting.name=users/*/settings/*}?updateMask=...` | Same full-replace caveat as instance settings (gotcha #3). |
| ListLinkedIdentities / CreateLinkedIdentity / GetLinkedIdentity / DeleteLinkedIdentity | under `/api/v1/{parent=users/*}/linkedIdentities` | SSO account linking; `CreateLinkedIdentity` needs an OAuth2 `code` + `redirectUri` from a completed SSO flow. |
| ListPersonalAccessTokens / CreatePersonalAccessToken / DeletePersonalAccessToken | under `/api/v1/{parent=users/*}/personalAccessTokens` | **The raw token string is only ever returned once, at creation.** `expiresInDays: 0` (or omitted) means it never expires. |
| ListUserWebhooks / CreateUserWebhook / UpdateUserWebhook / DeleteUserWebhook | under `/api/v1/{parent=users/*}/webhooks` | `signingSecret`, if set, is used to HMAC-SHA256 sign the outgoing webhook body; it's write-only and never echoed back. |
| ListUserNotifications / UpdateUserNotification / DeleteUserNotification | under `/api/v1/{parent=users/*}/notifications` | Notification types: `MEMO_COMMENT`, `MEMO_MENTION`. Update `status` to `ARCHIVED` to mark read. |

CLI: `user create`, `user list`, `user batch-get`, `user get`, `user update`,
`user delete`, `user stats`, `user stats-all`, `user setting-get`,
`user setting-list`, `user setting-update`, `user linked-identity-*`,
`user pat-list`, `user pat-create`, `user pat-delete`, `user webhook-*`,
`user notification-*`.

## Shortcut service

A shortcut is just a named, saved CEL filter string owned by a user - a
"saved search" for the memo list. There's no separate execution endpoint:
grab a shortcut's `filter` field and pass it straight to `memo list --filter`.

| RPC | HTTP |
|---|---|
| ListShortcuts | `GET /api/v1/{parent=users/*}/shortcuts` |
| GetShortcut | `GET /api/v1/{name=users/*/shortcuts/*}` |
| CreateShortcut | `POST /api/v1/{parent=users/*}/shortcuts` (body `{"title","filter"}`, unwrapped; query `validateOnly`) |
| UpdateShortcut | `PATCH /api/v1/{shortcut.name=users/*/shortcuts/*}?updateMask=...` |
| DeleteShortcut | `DELETE /api/v1/{name=users/*/shortcuts/*}` |

CLI: `shortcut list`, `shortcut get`, `shortcut create`, `shortcut update`,
`shortcut delete`.

## Identity provider service

Admin-only. Configures OAuth2/OIDC SSO providers instance-wide.

| RPC | HTTP |
|---|---|
| ListIdentityProviders | `GET /api/v1/identity-providers` |
| GetIdentityProvider | `GET /api/v1/{name=identity-providers/*}` |
| CreateIdentityProvider | `POST /api/v1/identity-providers` (body `{"type":"OAUTH2","title","config":{"oauth2Config":{...}}}`, unwrapped) |
| UpdateIdentityProvider | `PATCH /api/v1/{identity_provider.name=identity-providers/*}?updateMask=...` (only top-level fields are supported per the proto docstring: `title`, `identifier_filter`, `config`) |
| DeleteIdentityProvider | `DELETE /api/v1/{name=identity-providers/*}` |

`oauth2Config` shape: `clientId`, `clientSecret`, `authUrl`, `tokenUrl`,
`userInfoUrl`, `scopes` (array), `fieldMapping` (`identifier`, `displayName`,
`email`, `avatarUrl` - each a JSON-path-like key into the provider's userinfo
response).

CLI: `idp list`, `idp get`, `idp create`, `idp update`, `idp delete`.

## AI service

| RPC | HTTP | Notes |
|---|---|---|
| Transcribe | `POST /api/v1/ai:transcribe` | Body `{"audio": {"content"(base64),"filename","contentType"}}`. Requires an AI provider with transcription configured in the `AI` instance setting (`instance setting-get AI`), otherwise fails. |

CLI: `ai transcribe`.
