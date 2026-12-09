# X API notes for the Campaign Desk publisher

Researched 2026-12-09 from X's own pages. "Confirmed" means a page said it; "Unconfirmed" means it did not, and the code assumes the safe side.

## Pricing (pay-per-usage, no subscription)
Source: https://docs.x.com/x-api/getting-started/pricing (and the .md copy). The page says "Prices are subject to change. Current rates are always available in the Developer Console" (https://console.x.com) and gives no effective date.

| Action | Cost | Status |
|---|---|---|
| Post: Create | $0.015 per request | Confirmed |
| Post: Create (with URL) | $0.200 per request (+$0.185) | Confirmed. Any link in the post text triggers it |
| Post: Create (summoned) | $0.010 per request | Confirmed, not used |
| Content: Manage / Media Metadata | $0.005 per request | Confirmed |
| Media upload (INIT/APPEND/FINALIZE/STATUS) | no row on the page | **Unconfirmed.** `xcost.py` assumes $0.005 per upload request |
| Post read | $0.005 per post | Unconfirmed on the fetched copy; assumed |

- Credits are bought up front. A spending limit per billing cycle can be set in the console; when reached, requests are blocked until the next cycle. The page gives no dollar default.
- New-user incentive: $20 in credits after a card is saved and the first purchase is made; first auto-recharge matched up to $50 (same page).
- Pay-per-usage read cap: the pricing page says 3 million Post reads per cycle; another page (https://docs.x.com/x-api/fundamentals/post-cap) said 2 million. Irrelevant at our volume.

Estimated cost per clip (code defaults, 60 MB video, no link): post $0.015 + upload about 17 requests x $0.005 = $0.085 + 2 reads $0.010 = about **$0.11**. With a link in the text: about **$0.295**. Replace the upload and read assumptions once the console shows real figures.

## OAuth 2.0 user context with PKCE
Source: https://docs.x.com/fundamentals/authentication/oauth-2-0/user-access-token
- Authorize: `https://x.com/i/oauth2/authorize` with `response_type=code, client_id, redirect_uri, scope, state, code_challenge, code_challenge_method` (we use S256).
- Token: `POST https://api.x.com/2/oauth2/token`, form encoded. Code exchange sends `code, grant_type=authorization_code, redirect_uri, code_verifier`. Confidential clients send `Authorization: Basic base64(client_id:client_secret)`; public clients send `client_id` in the body. Refresh: `grant_type=refresh_token, refresh_token`. Revoke: `POST /2/oauth2/revoke`.
- A refresh token is issued only with the `offline.access` scope.
- Scopes we request: `tweet.read tweet.write users.read media.write offline.access`. Create Post documents `tweet.read tweet.write users.read` (https://docs.x.com/x-api/posts/create-post). `media.write` for uploads is **unconfirmed** on the pages fetched; it is X's scope name for the v2 upload endpoints, and requesting it is harmless if unused.
- Access token lifetime and refresh-token rotation/lifetime: **not stated** on the page. The code saves a new refresh token whenever one is returned and treats 401 as "refresh once and repeat".

## v2 media upload (video)
Source: https://docs.x.com/x-api/media/quickstart/media-upload-chunked
- INIT `POST /2/media/upload/initialize` (JSON: `media_type`, `total_bytes`, `media_category=tweet_video`) returns `id`, `media_key`, `expires_after_secs`.
- APPEND `POST /2/media/upload/{id}/append` multipart `segment_index`, `media`. Segments up to 8 MB (4 MB or less with a JSON body); up to 10,000 segments. We use 4 MB.
- FINALIZE `POST /2/media/upload/{id}/finalize`. If `processing_info` is present, poll STATUS `GET /2/media/upload?command=STATUS&media_id={id}` until `state` is `succeeded` (`pending`, `in_progress`, `failed`); wait `check_after_secs` between polls.
- Do not send the old `command=INIT/APPEND/FINALIZE` form to `POST /2/media/upload`.
- Limits (`tweet_video`): 20 minutes and 512 MB for ordinary accounts; Premium/verified 6 hours and 16 GB. Limits depend on the posting account, are checked again at post time, and a video over the account's cap returns 403 even if the upload succeeded.

## Create post
Source: https://docs.x.com/x-api/posts/create-post. `POST https://api.x.com/2/tweets`, body `{"text": ..., "media": {"media_ids": ["..."]}}`. Text up to 280 characters unless the account has Premium. One video per post. Look-up: `GET /2/tweets/{id}?expansions=author_id,attachments.media_keys&user.fields=username&media.fields=type`.

## Rate limits
Source: https://docs.x.com/x-api/fundamentals/rate-limits. Per user / per app: `POST /2/tweets` 100 per 15 min / 10,000 per 24 h; `GET /2/tweets/:id` 900 per 15 min / 450 per 15 min; `GET /2/users/me` 75 per 15 min; upload initialize/append/finalize 1,875 per 15 min per user; `GET /2/media/upload` (status) 1,000 per 15 min. 429 carries `retry-after`. Far above our volume. Limit for `oauth2/token` is not listed.

## Automation and multiple accounts
Sources: https://docs.x.com/developer-guidelines.md and X's Automation rules (https://help.x.com/en/rules-and-policies/x-automation, which blocked direct fetch; the quotes below come from a search summary of it and the developer guidelines page).
- Multiple accounts are allowed only when each serves a non-duplicative purpose. "Multiple accounts for same duplicative purpose" is listed under Account Farms; accounts must not be used to "bypass limits or amplify the same message".
- "App posts identical content across multiple accounts" is spam / platform manipulation. "No identical cross-posting." Localized versions in another language are allowed.
- Automated accounts must be labeled (the "Automated" profile label). Non-API automation (scraping, browser automation) risks permanent suspension.
- No numeric similarity threshold is published by X. Third-party schedulers use about 80%; the code's `similar()` uses the same 0.8 as a safety margin, not as an X rule.
- Policy built into the Desk: one X post per clip across all handles, each handle with a written distinct purpose, and the executor must refuse a second X post for the same clip.
- Not confirmed: whether the "Automated" label is mandatory for accounts that only publish scheduled clips of the owner's own content. Steven should decide and label to be safe.

## Not confirmed
Media-upload price; read price on the final price sheet; token lifetimes; refresh rotation; `media.write` scope text; X's exact wording on similarity.
