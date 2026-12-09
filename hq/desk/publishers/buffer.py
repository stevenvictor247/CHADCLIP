"""TikTok through Buffer's GraphQL API (https://api.buffer.com), one Buffer channel per roster handle.

Credentials: BUFFER_TOKEN (one API key for the Buffer account). The account's channel_id is the Buffer channel id. A handle
is only "ready" after verify_channel() has looked the channel up and recorded that its TikTok identity equals the roster
handle (stored in <data>/desk/buffer/channels.json; no secrets in it).

Flow: upload the media by URL (asset) -> wait for the asset -> checkpoint "pending:<pub_id>" -> createPost (automatic, TikTok)
-> checkpoint the Buffer post id at once -> poll the post -> when sent, read its external link. reconcile() only reads.
Several GraphQL shapes below come from Buffer's docs and have not been run against a live account; see docs/tiktok-routes.md.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

from .. import store, tracker
from .base import Attempt, PreSendError, ProviderUnknown, Publisher, Result, register, secret

API = os.getenv("HQ_BUFFER_API", "https://api.buffer.com")
UPLOADS = os.getenv("HQ_BUFFER_UPLOADS", "https://uploads.buffer.com")


def _norm(h: str) -> str:
    return (h or "").strip().lstrip("@").lower()


def _identity_file():
    return store.desk_dir("buffer") / "channels.json"


def _identities() -> dict:
    try:
        return json.loads(_identity_file().read_text())
    except (OSError, ValueError):
        return {}


class _GqlError(Exception):
    def __init__(self, code: str, message: str):
        self.code, self.message = code, message
        super().__init__(f"{code}: {message}")


@register
class Buffer(Publisher):
    name = "buffer"
    platforms = ("tiktok",)
    max_polls = 12
    poll_seconds = 10
    asset_polls = 8

    def __init__(self, http=None, sleep=time.sleep):
        if http is None:
            import requests as http
        super().__init__(http=http)
        self.sleep = sleep

    # ---- configuration ------------------------------------------------------------------------------------------------
    def _token(self) -> str:
        t = secret("BUFFER_TOKEN")
        if not t:
            raise PreSendError("Buffer is not connected: set BUFFER_TOKEN (Buffer > Settings > API).")
        return t

    def _identity(self, account: dict) -> dict | None:
        rec = _identities().get(str(account.get("channel_id") or ""))
        if rec and _norm(rec.get("handle")) == _norm(account.get("handle")) and rec.get("service") == "tiktok":
            return rec
        return None

    def capability(self, account: dict) -> dict:
        if account.get("platform") != "tiktok":
            return {"method": "disconnected", "ready": False, "why": "Buffer is only wired for TikTok here"}
        if not secret("BUFFER_TOKEN"):
            return {"method": "public_direct", "ready": False, "why": "BUFFER_TOKEN is not set"}
        if not account.get("channel_id"):
            return {"method": "public_direct", "ready": False,
                    "why": f"no Buffer channel is mapped to @{_norm(account.get('handle'))}"}
        if not self._identity(account):
            return {"method": "public_direct", "ready": False,
                    "why": f"Buffer channel {account['channel_id']} has not been confirmed as TikTok @{_norm(account.get('handle'))}; run verify_channel"}
        return {"method": "public_direct", "ready": True, "why": None}

    # ---- transport ----------------------------------------------------------------------------------------------------
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token()}", "Content-Type": "application/json"}

    def _gql(self, query: str, variables: dict | None = None) -> dict:
        """Returns `data`. Raises _GqlError for top-level errors; network exceptions propagate."""
        r = self.http.post(API, headers=self._headers(), json={"query": query, "variables": variables or {}}, timeout=30)
        if getattr(r, "status_code", 200) == 401:
            raise _GqlError("UNAUTHORIZED", "Buffer rejected the token")
        body = r.json()
        if body.get("errors"):
            e = body["errors"][0]
            raise _GqlError((e.get("extensions") or {}).get("code") or "ERROR", str(e.get("message"))[:200])
        return body.get("data") or {}

    # ---- channel identity -----------------------------------------------------------------------------------------------
    _CHANNEL_Q = ("query($i: ChannelInput!){ channel(input:$i){ id name displayName service externalLink organizationId "
                  "isDisconnected isLocked } }")

    def verify_channel(self, account: dict) -> dict:
        """Look the mapped channel up at Buffer and record whether it is this handle's TikTok. Persists only on a match."""
        self._token()
        cid = account.get("channel_id")
        if not cid:
            return {"ok": False, "why": "no Buffer channel id on this account"}
        try:
            ch = self._gql(self._CHANNEL_Q, {"i": {"id": cid}}).get("channel")
        except _GqlError as e:
            return {"ok": False, "why": f"Buffer could not read the channel ({e.code})"}
        if not ch:
            return {"ok": False, "why": "Buffer has no such channel"}
        want = _norm(account.get("handle"))
        names = {_norm(ch.get("name")), _norm(ch.get("displayName"))}
        link = (ch.get("externalLink") or "").lower().rstrip("/")
        from_link = link.rsplit("/@", 1)[-1] if "tiktok.com/@" in link else None
        seen = from_link or _norm(ch.get("name"))
        if str(ch.get("service")).lower() != "tiktok":
            return {"ok": False, "why": f"that Buffer channel is {ch.get('service')}, not TikTok", "seen": seen}
        if want not in names and from_link != want:
            return {"ok": False, "why": f"Buffer channel is TikTok @{seen}, not @{want}", "seen": seen}
        if ch.get("isDisconnected") or ch.get("isLocked"):
            return {"ok": False, "why": "that Buffer channel is disconnected or locked; reconnect it in Buffer", "seen": seen}
        recs = _identities()
        recs[str(cid)] = {"handle": want, "service": "tiktok", "organization_id": ch.get("organizationId"),
                          "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        _identity_file().write_text(json.dumps(recs, indent=2))
        return {"ok": True, "why": None, "seen": seen, "organization_id": ch.get("organizationId")}

    # ---- disclosure -----------------------------------------------------------------------------------------------------
    @staticmethod
    def _tiktok_metadata(disclosure: dict) -> dict | None:
        """TikTok metadata Buffer can set, or None when the required label is not one Buffer exposes."""
        if not disclosure or not disclosure.get("required"):
            return {}
        label = (disclosure.get("platform_label") or "").lower()
        if "promotional" in label or "your brand" in label or "organic" in label:
            return {"isBrandOrganic": True}
        if "ai" in label.split() or "ai-generated" in label or "ai generated" in label:
            return {"isAiGenerated": True}
        if not label or "paid" in label or "partnership" in label or "branded" in label or "sponsor" in label:
            return {"isBrandedContent": True}
        return None

    # ---- publish --------------------------------------------------------------------------------------------------------
    def publish(self, attempt: Attempt) -> Result:
        a = attempt.account
        self._token()
        if attempt.platform != "tiktok":
            raise PreSendError("Buffer adapter only publishes TikTok")
        ident = self._identity(a)
        if not a.get("channel_id") or not ident:
            raise PreSendError(f"Buffer channel for @{_norm(a.get('handle'))} is not confirmed; run verify_channel first.")
        meta = self._tiktok_metadata(attempt.disclosure or {})
        if meta is None:
            return Result(state="needs_steven", note=(
                f"The brief requires the TikTok label '{attempt.disclosure.get('platform_label')}', which Buffer cannot set. "
                f"Post this clip by hand in the TikTok app for @{_norm(a['handle'])} and choose that label."))
        if not os.path.isfile(attempt.render_path or ""):
            raise PreSendError("the approved clip file is missing")
        if attempt.media_url is None:
            raise PreSendError("no public media link is available for Buffer to fetch")
        url = attempt.media_url()                       # PreSendError here if no public base URL is configured
        asset_id = self._upload(url, ident["organization_id"], attempt.pub_id)
        attempt.checkpoint(f"pending:{attempt.pub_id}")   # before createPost, so a lost reply can be found by caption
        due = (datetime.now(timezone.utc) + timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        meta_in = f", metadata: {{ tiktok: {{ {', '.join(f'{k}: {str(v).lower()}' for k, v in meta.items())} }} }}" if meta else ""
        mutation = ("mutation($text:String!, $cid:ChannelId!, $aid:AssetId!){ createPost(input:{ text:$text, channelId:$cid, "
                    f"schedulingType: automatic, mode: customScheduled, dueAt: \"{due}\", "
                    f"assets:[{{ video:{{ id:$aid }} }}]{meta_in} }}) "
                    "{ ... on PostActionSuccess { post { id status } } ... on MutationError { message } } }")
        try:
            data = self._gql(mutation, {"text": attempt.caption, "cid": a["channel_id"], "aid": asset_id})
        except _GqlError as e:
            if e.code in ("UNAUTHORIZED", "FORBIDDEN"):
                raise PreSendError(f"Buffer refused the request ({e.code}); check BUFFER_TOKEN")
            raise ProviderUnknown(f"Buffer error after sending createPost ({e.code})")
        except Exception as e:
            raise ProviderUnknown(f"createPost outcome unknown ({type(e).__name__})") from None
        cp = data.get("createPost") or {}
        post = cp.get("post")
        if not post:
            return Result(state="failed", note=f"Buffer did not create the post: {cp.get('message') or 'no post returned'}")
        attempt.checkpoint(post["id"])
        return self._poll(post["id"], a)

    def _upload(self, url: str, org_id: str, pub_id: int) -> str:
        try:
            r = self.http.post(f"{UPLOADS}/uploads/url", headers={**self._headers(), "Prefer": "wait=45"},
                               json={"url": url, "metadata": {"name": f"clip-{pub_id}.mp4", "organizationId": org_id}}, timeout=60)
        except Exception as e:
            raise PreSendError(f"could not hand the clip to Buffer ({type(e).__name__}); nothing was posted") from None
        if r.status_code not in (200, 202):
            raise PreSendError(f"Buffer would not fetch the clip (HTTP {r.status_code}); nothing was posted")
        asset = r.json()
        aid = asset.get("id")
        if not aid:
            raise PreSendError("Buffer returned no asset id; nothing was posted")
        status = asset.get("status")
        for _ in range(self.asset_polls):
            if status == "ready" or (r.status_code == 200 and status in (None, "ready")):
                return aid
            if status == "failed":
                raise PreSendError("Buffer could not process the clip; nothing was posted")
            self.sleep(5)
            try:
                d = self._gql("query($i:AssetsInput!){ assets(input:$i){ id status } }", {"i": {"organizationId": org_id, "ids": [aid]}})
            except Exception as e:
                raise PreSendError(f"could not check the Buffer upload ({type(e).__name__}); nothing was posted") from None
            status = next((x.get("status") for x in (d.get("assets") or []) if x.get("id") == aid), status)
        raise PreSendError("Buffer is still processing the upload; nothing was posted, try again")

    # ---- status ---------------------------------------------------------------------------------------------------------
    _POST_Q = ("query($i: PostInput!){ post(input:$i){ id status channelId externalLink sentAt "
               "error { message } } }")

    def _result_from_post(self, p: dict, account: dict) -> Result:
        st = p.get("status")
        if p.get("channelId") and account.get("channel_id") and p["channelId"] != account["channel_id"]:
            return Result(state="needs_steven", provider_job_id=p["id"],
                          note="Buffer post sits on a different channel than this account's")
        if st == "sent":
            link = p.get("externalLink")
            return Result(state="published", provider_job_id=p["id"], platform_post_id=p["id"], permalink=link,
                          author_handle=self._author_from(link))
        if st == "error":
            msg = (p.get("error") or {}).get("message") or "Buffer reports the post failed"
            return Result(state="failed", provider_job_id=p["id"], note=msg)
        if st in ("draft", "needs_approval"):
            return Result(state="needs_steven", provider_job_id=p["id"],
                          note=f"Buffer holds this post as '{st}'; approve or delete it in Buffer")
        return Result(state="processing", provider_job_id=p["id"], note=f"Buffer status: {st}")

    @staticmethod
    def _author_from(link: str | None) -> str | None:
        if link and "/@" in link:
            return link.split("/@", 1)[1].split("/", 1)[0].split("?", 1)[0]
        return None

    def _poll(self, post_id: str, account: dict) -> Result:
        res = Result(state="processing", provider_job_id=post_id)
        for i in range(self.max_polls):
            try:
                p = self._gql(self._POST_Q, {"i": {"id": post_id}}).get("post")
            except Exception as e:
                raise ProviderUnknown(f"Buffer post {post_id} accepted but its status could not be read ({type(e).__name__})") from None
            if p:
                res = self._result_from_post(p, account)
                if res.state != "processing":
                    return res
            if i < self.max_polls - 1:
                self.sleep(self.poll_seconds)
        return res

    # ---- reconcile / verify ----------------------------------------------------------------------------------------------
    def reconcile(self, provider_job_id: str | None, account: dict) -> Result:
        """Look only. Absent is reported only when Buffer positively says the post does not exist (NOT_FOUND), or the
        channel's full recent list has no post with this caption."""
        if not provider_job_id:
            return Result(state="unknown", note="no Buffer id was recorded")
        if provider_job_id.startswith("pending:"):
            return self._find_pending(provider_job_id, account)
        try:
            p = self._gql(self._POST_Q, {"i": {"id": provider_job_id}}).get("post")
        except _GqlError as e:
            if e.code == "NOT_FOUND":
                return Result(state="unknown", absent=True, note="Buffer has no such post")
            return Result(state="unknown", note=f"Buffer lookup failed ({e.code})")
        except Exception as e:
            return Result(state="unknown", note=f"Buffer not reachable ({type(e).__name__})")
        if not p:
            return Result(state="unknown", absent=True, note="Buffer has no such post")
        return self._result_from_post(p, account)

    def _find_pending(self, marker: str, account: dict) -> Result:
        """createPost may or may not have landed. The caption carries no marker, so only a positive, complete, empty
        listing counts as absent; any match is a hold for a human, never a retry."""
        ident = self._identity(account)
        if not ident:
            return Result(state="unknown", note="channel identity not recorded; cannot look")
        q = ("query($i: PostsInput!){ posts(first: 20, input:$i){ edges { node { id status channelId externalLink text } } "
             "pageInfo { hasNextPage } } }")
        out = []
        try:
            for st in ("scheduled", "sending", "sent"):
                d = self._gql(q, {"i": {"organizationId": ident["organization_id"],
                                        "filter": {"status": st, "channelIds": [account["channel_id"]]}}})
                posts = d.get("posts") or {}
                if (posts.get("pageInfo") or {}).get("hasNextPage"):
                    return Result(state="unknown", note="too many recent Buffer posts to rule this one out; check Buffer by hand")
                out += [e["node"] for e in posts.get("edges") or []]
        except Exception as e:
            return Result(state="unknown", note=f"Buffer not reachable ({type(e).__name__})")
        recent = [p for p in out if p.get("status") in ("scheduled", "sending") or p.get("status") == "sent"]
        if not recent:
            return Result(state="unknown", absent=True, note="no recent Buffer posts on this channel")
        return Result(state="unknown", note=("Buffer has recent posts on this channel; the pending attempt cannot be told apart "
                                             "automatically. Check Buffer and the TikTok profile by hand before retrying."))

    def verify(self, result: Result, account: dict) -> dict:
        link = result.permalink
        if not link or tracker.platform_of_url(link) != "tiktok":
            return {"ok": False, "author": None, "permalink": link, "why": "Buffer did not return a public TikTok post link"}
        author = self._author_from(link)
        if not author or _norm(author) != _norm(account.get("handle")):
            return {"ok": False, "author": author, "permalink": link,
                    "why": f"post link is under @{author}, not @{_norm(account.get('handle'))}"}
        pid = result.platform_post_id or result.provider_job_id
        if pid and not str(pid).startswith("pending:"):
            try:
                p = self._gql(self._POST_Q, {"i": {"id": pid}}).get("post")
            except Exception as e:
                return {"ok": False, "author": author, "permalink": link, "why": f"could not re-check the Buffer post ({type(e).__name__})"}
            if not p or p.get("status") != "sent" or p.get("channelId") != account.get("channel_id"):
                return {"ok": False, "author": author, "permalink": link, "why": "Buffer does not show this post as sent on the mapped channel"}
        return {"ok": True, "author": author, "permalink": link, "why": None}
