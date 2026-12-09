# TikTok publishing routes: Buffer, Metricool, manual

Researched 2026-12-09 from official docs only. "Verified" means the page said it. Nothing here was run against a live
Buffer or Metricool account.

## Buffer (route `buffer`, `hq/desk/publishers/buffer.py`)

Verified from docs:
- Public GraphQL API at `https://api.buffer.com`. Auth: API key from Settings > API (sent in the `Authorization` header; OAuth 2.0 uses `Bearer`). The key acts for the whole account and all its channels. https://developers.buffer.com/guides/authentication.md
- The API is available on the **Free plan**: 1 API key, 1 app client, 150 requests / 15 min, 600 / 24 h, 1,000 per channel per 30 days (max 3,000). Uploads: 30/min, 300/h. https://developers.buffer.com/guides/api-limits.md
- Free plan: up to 3 connected channels at a time, plus a lifetime cap of 8 unique channel connections (per Buffer's pricing support article, found via search). https://buffer.com/pricing and https://support.buffer.com/articles/buffer-pricing-and-features-6pJrOPuzIt . Other pages differ on some Free rate numbers; the developer docs above are used.
- `createPost` takes `schedulingType` (`automatic` publishes at due time; `notification` sends a reminder to the Buffer mobile app and a person publishes) and `mode` (`addToQueue`, `customScheduled` with `dueAt` UTC). TikTok accepts either type. https://developers.buffer.com/guides/posts-and-scheduling.md
- Media: every video is first an asset. Either tus upload (`POST uploads.buffer.com/uploads`) or **fetch from a public URL** (`POST uploads.buffer.com/uploads/url`, body `url`, `metadata.name` with a video extension, `metadata.organizationId`; 200 ready or 202 processing; 422 if the source refuses). Poll `assets(input:{organizationId, ids})` for `ready|processing|failed`. mp4/mov/m4v/avi/webm, up to 1 GB. https://developers.buffer.com/guides/hosting-media.md
- TikTok metadata (`metadata.tiktok`): `isBrandedContent` (Paid partnership label), `isBrandOrganic` (Promotional content label; ignored if branded is true), `isAiGenerated`, `title` (photo posts). The two label fields are **not applied to notification-scheduled posts**, so this adapter always uses `automatic`. https://developers.buffer.com/types/TikTokPostMetadataInput.html
- `post(input:{id})` returns `status` (`draft|error|needs_approval|scheduled|sending|sent`), `externalLink`, `sentAt`, `error{message}`, `channelId`, `notificationStatus`. `channel(input:{id})` returns `name`, `displayName`, `service`, `externalLink`, `organizationId`, `isDisconnected`, `isLocked`. https://developers.buffer.com/types/Post.html , https://developers.buffer.com/types/Channel.html , https://developers.buffer.com/reference.md
- Errors: HTTP 200 always; typed `MutationError` inside `data`, system errors in top-level `errors[].extensions.code` (`UNAUTHORIZED`, `FORBIDDEN`, `NOT_FOUND`, `UNEXPECTED`, `RATE_LIMIT_EXCEEDED`). https://developers.buffer.com/guides/error-handling.md

Unverified (the adapter's assumptions; do a live smoke test first):
- That `externalLink` on a `sent` TikTok post is the public `tiktok.com/@handle/video/<id>` URL (not a short link or empty). If it is not, the adapter reports "published but not verified" and Steven pastes the link.
- That the channel `name` or `externalLink` carries the TikTok handle (the schema has no `username` field). Identity is accepted only if one of them equals the roster handle; otherwise the route stays not ready.
- Exact GraphQL type names in variable declarations (`ChannelId`, `AssetId`, `ChannelInput`, `PostInput`, `PostsInput`), the `posts` filter shape for reconcile-by-search, and whether a `dueAt` ~90 seconds ahead is accepted for an immediate post.
- Whether TikTok **personal** accounts can use `automatic` posting through Buffer (Buffer's TikTok help page returned HTTP 429; search results say Buffer supports TikTok Business accounts). Treat personal-account direct posting as unconfirmed.
- Buffer terms on automated/API use of the Free plan: not found in the pages read. The API is a documented, self-serve feature with a personal API key, so own-account use is in scope, but the Terms were not read. Steven should skim https://buffer.com/legal/terms before relying on it.
- Whether the "Paid partnership" toggle satisfies a campaign's disclosure wording; the brief's wording is the authority.

Adapter behaviour: ready only when `BUFFER_TOKEN` is set, the account has a `channel_id`, and `verify_channel(account)` has recorded (in `<data>/desk/buffer/channels.json`, no secrets) that the channel is TikTok and equals the roster handle. Publish order: media URL (refuses without a public base URL) -> asset upload and wait -> checkpoint `pending:<pub_id>` -> `createPost` -> checkpoint the Buffer post id -> poll. A request error after the post is accepted raises `ProviderUnknown`. A required disclosure Buffer cannot set (anything other than paid partnership / promotional / AI) returns `needs_steven` before anything is sent. `reconcile()` only reads; `absent` only on Buffer `NOT_FOUND` or a complete empty recent listing.

## Metricool (route `metricool`, `hq/desk/publishers/metricool.py`)

Verified from docs:
- The Metricool REST API is only on the **Advanced and Custom** plans; Free and Starter do not include it. Free allows one brand, 20 posts a month, and includes the MCP. https://help.metricool.com/plans-add-ons-and-api-access-explained-xux1u.md and https://help.metricool.com/en/article/api-access-export-your-metricool-data-to-other-tools-and-automate-tasks-1r1jqn0/
- The MCP is available without a paid plan, but only inside an MCP client such as a Claude session. https://help.metricool.com/en/article/mcp-limits-and-plan-requirements-h72jg/
- TikTok: both personal and business accounts can be scheduled and auto-published. With auto-publish off, Metricool sends a reminder to finish in the TikTok app; for videos on a personal account auto-publish must be on. Presets, privacy and music options differ by connection type. https://help.metricool.com/en/article/schedule-and-post-on-tiktok-pl1qpr/

Unverified: whether Metricool's TikTok posting exposes the commercial-content/paid-partnership toggle through the MCP `createScheduledPost` tool, and the Free plan's 20-post limit against real volume.

Adapter behaviour: operator-assisted. `capability()` reports `inbox_draft`, ready when a Metricool brand id is stored as `channel_id`. `publish()` writes `<data>/desk/operator-queue/metricool-<pub_id>.json` (pub_id, brand id, handle, caption, media URL, render path, disclosure, `outcome: null`) once (never overwritten) and returns `processing` with `operator:<pub_id>`. The operator completes it with the Metricool tools and calls `metricool.record_outcome(pub_id, 'published', permalink=..., author_handle=...)` (the coordinator will wire this to an executor entry point). `reconcile()` reads the same file.

## Manual (route `manual`, `hq/desk/publishers/manual.py`)

`publish()` returns `needs_steven` with the file path, caption, destination and the one action. `verify()` accepts a pasted URL only when `tracker.platform_of_url` matches the account's platform and the handle in the URL equals the account handle (TikTok and X; Instagram and YouTube links carry no handle, so they are held as not verified).

## Signed media links (`hq/desk/media_url.py`)

`issue(path, ttl)` -> `(token, "/desk/media/<token>.mp4")`; HMAC-signed, expiring, bound to the file's SHA-256; only files under `<data>/desk/renders`, never fixture material. `resolve(token)` returns the Path or None. `public_url(token)` needs `HQ_PUBLIC_BASE_URL` (https). Key: `HQ_MEDIA_SIGNING_KEY`, else generated once at `<data>/desk/media_signing.key` (mode 600). The coordinator serves the route with no other auth, and only through `resolve()`.

## What Steven must do

Per TikTok handle (Buffer route):
1. In Buffer, connect that TikTok account as a channel (Free: 3 channels at a time, 8 lifetime; use a TikTok Business account if personal does not allow automatic posting).
2. Copy the channel id into the account's channel (roster "Publisher and channel": `buffer / <channel id>`), then run `verify_channel` for the handle; it must report the channel is that handle.
3. Never reuse one channel id for two handles.

Once for the desk:
- Create a Buffer API key (Settings > API) and set `BUFFER_TOKEN`. (Free allows one key.)
- Make the app reachable over https: start a tunnel and set `HQ_PUBLIC_BASE_URL` to its address; the coordinator's `/desk/media/<token>.mp4` route must be reachable through it.
- Optionally set `HQ_MEDIA_SIGNING_KEY` (otherwise one is generated and kept).

Metricool handles: store the Metricool brand id as the channel; a Claude session with the Metricool connector completes each queued instruction. Manual handles: nothing to set up; post by hand and paste the link back.
