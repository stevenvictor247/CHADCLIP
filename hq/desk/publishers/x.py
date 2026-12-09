"""X (Twitter) publisher: OAuth 2.0 user context (PKCE), chunked v2 video upload, one post per clip.

Checkpoints written through attempt.checkpoint(), in order:
  media:<id>  right after INIT (no post has been attempted; reconcile may call this absent)
  ready:<id>  right before the create-post request is sent (a post may exist; reconcile scans recent posts)
  tweet:<id>  the moment the post id comes back, before the author lookup
Secrets (per handle X_ACCESS_TOKEN_<SLUG>, X_REFRESH_TOKEN_<SLUG>, X_USER_ID_<SLUG>; global X_CLIENT_ID, X_CLIENT_SECRET)
never appear in notes, results or exception text. Facts and sources: docs/x-api-notes.md.
"""

import base64
import hashlib
import re
import secrets as _secrets
import time
import urllib.parse
from pathlib import Path

from .. import xcost
from .base import Attempt, PreSendError, ProviderUnknown, Publisher, Result, register, secret, slug

API = "https://api.x.com"
AUTHORIZE = "https://x.com/i/oauth2/authorize"
SCOPES = "tweet.read tweet.write users.read media.write offline.access"
DEFAULT_REDIRECT = "http://127.0.0.1:8000/desk/x/callback"
CHUNK = 4 * 1024 * 1024
DEFAULT_LIMIT = 280
POLL_MAX = 60
TIMEOUT = 60


def similarity(a: str, b: str) -> float:
    """Normalised token overlap: shared words / words in the longer caption (links, case and punctuation ignored)."""
    def toks(t):
        t = re.sub(r"(?:https?://|www\.)\S+", " ", (t or "").lower())
        return set(re.findall(r"[a-z0-9']+", t))
    x, y = toks(a), toks(b)
    return len(x & y) / max(len(x), len(y)) if (x or y) else 1.0


def similar(caption_a: str, caption_b: str, threshold: float = 0.8) -> bool:
    """True when two captions are close enough that X may treat them as substantially similar across accounts."""
    return similarity(caption_a, caption_b) >= threshold


def _save(values: dict) -> None:
    from .. import settings   # imported lazily; tests replace this function
    settings.save(values)


def _keys(handle: str) -> dict:
    s = slug(handle)
    return {"access": f"X_ACCESS_TOKEN_{s}", "refresh": f"X_REFRESH_TOKEN_{s}", "user": f"X_USER_ID_{s}"}


def _norm(h: str) -> str:
    return (h or "").strip().lstrip("@").lower()


def _clean(x) -> str:
    return re.sub(r"\s+", " ", str(x))[:140]


@register
class XPublisher(Publisher):
    name = "x_api"
    platforms = ("x",)

    def __init__(self, http=None):
        super().__init__(http)
        self.sleep = time.sleep

    # ---- helpers -------------------------------------------------------------------------------------------------
    def _http(self):
        if self.http is None:
            import requests
            self.http = requests.Session()
        return self.http

    def _basic(self) -> dict:
        cid, sec = secret("X_CLIENT_ID"), secret("X_CLIENT_SECRET")
        if not cid:
            raise PreSendError("X_CLIENT_ID is not set in Settings.")
        if sec:
            return {"Authorization": "Basic " + base64.b64encode(f"{cid}:{sec}".encode()).decode()}, {}
        return {}, {"client_id": cid}

    def _token_post(self, data: dict):
        headers, extra = self._basic()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        return self._http().post(f"{API}/2/oauth2/token", data={**data, **extra}, headers=headers, timeout=TIMEOUT)

    def _tokens(self, handle: str) -> dict:
        k = _keys(handle)
        return {n: secret(v) for n, v in k.items()}

    def _refresh(self, handle: str) -> None:
        """Swap the refresh token for a new access token. Nothing is posted by this call, so failure is PreSendError."""
        k, t = _keys(handle), self._tokens(handle)
        if not t["refresh"]:
            raise PreSendError(f"@{_norm(handle)} has no refresh token. Connect the account again.")
        try:
            r = self._token_post({"grant_type": "refresh_token", "refresh_token": t["refresh"]})
        except PreSendError:
            raise
        except Exception as e:
            raise PreSendError(f"could not reach X to refresh @{_norm(handle)}'s token ({type(e).__name__})")
        d = self._json(r)
        if not (200 <= r.status_code < 300) or not d.get("access_token"):
            raise PreSendError(f"X refused to refresh @{_norm(handle)}'s token (HTTP {r.status_code}). Connect the account again.")
        _save({k["access"]: d["access_token"], k["refresh"]: d.get("refresh_token") or t["refresh"]})

    @staticmethod
    def _json(r) -> dict:
        try:
            d = r.json()
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _req(self, handle: str, method: str, path: str, **kw):
        """One authenticated call. 401 refreshes the token once and repeats (a 401 request did nothing). Any transport
        failure after sending is ProviderUnknown."""
        for attempt in (0, 1):
            tok = self._tokens(handle)["access"]
            if not tok:
                raise PreSendError(f"@{_norm(handle)} is not connected to X.")
            headers = {"Authorization": f"Bearer {tok}"}
            try:
                r = getattr(self._http(), method)(f"{API}{path}", headers=headers, timeout=TIMEOUT, **kw)
            except Exception as e:
                raise ProviderUnknown(f"X request to {path.split('?')[0]} did not complete ({type(e).__name__})")
            if r.status_code == 401 and attempt == 0:
                self._refresh(handle)
                continue
            return r
        return r

    # ---- connect -------------------------------------------------------------------------------------------------
    def connect_url(self, handle: str, redirect_uri: str | None = None) -> dict:
        """Start PKCE sign-in for one handle. Keep `verifier` and `state` until the redirect brings back `code`."""
        cid = secret("X_CLIENT_ID")
        if not cid:
            raise PreSendError("X_CLIENT_ID is not set in Settings.")
        verifier = _secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        state = _secrets.token_urlsafe(24)
        q = urllib.parse.urlencode({"response_type": "code", "client_id": cid, "redirect_uri": redirect_uri or secret("X_REDIRECT_URI") or DEFAULT_REDIRECT,
                                    "scope": SCOPES, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"},
                                   quote_via=urllib.parse.quote)
        return {"url": f"{AUTHORIZE}?{q}", "verifier": verifier, "state": state, "handle": _norm(handle)}

    def exchange_code(self, handle: str, code: str, verifier: str, redirect_uri: str | None = None) -> dict:
        """Trade the code for tokens, confirm via GET /2/users/me that they belong to `handle`, and only then save them."""
        try:
            r = self._token_post({"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                                  "redirect_uri": redirect_uri or secret("X_REDIRECT_URI") or DEFAULT_REDIRECT})
        except PreSendError:
            raise
        except Exception as e:
            raise PreSendError(f"could not reach X to finish sign-in ({type(e).__name__})")
        d = self._json(r)
        if not (200 <= r.status_code < 300) or not d.get("access_token"):
            raise PreSendError(f"X refused the sign-in code (HTTP {r.status_code}).")
        try:
            me = self._http().get(f"{API}/2/users/me", headers={"Authorization": f"Bearer {d['access_token']}"}, timeout=TIMEOUT)
        except Exception as e:
            raise PreSendError(f"could not confirm which X account signed in ({type(e).__name__}). Nothing was saved.")
        u = (self._json(me).get("data") or {})
        if not u.get("username") or not u.get("id"):
            raise PreSendError("X did not say which account signed in. Nothing was saved.")
        if _norm(u["username"]) != _norm(handle):
            self._revoke(d["access_token"])
            raise PreSendError(f"That sign-in was for @{u['username']}, not @{_norm(handle)}. Nothing was saved. "
                               f"Sign in to X as @{_norm(handle)} and try again.")
        k = _keys(handle)
        _save({k["access"]: d["access_token"], k["refresh"]: d.get("refresh_token") or "", k["user"]: str(u["id"])})
        return {"handle": _norm(handle), "user_id": str(u["id"]), "has_refresh": bool(d.get("refresh_token"))}

    def _revoke(self, token: str) -> None:
        try:
            headers, extra = self._basic()
            self._http().post(f"{API}/2/oauth2/revoke", data={"token": token, **extra}, headers=headers, timeout=TIMEOUT)
        except Exception:
            pass

    # ---- contract ------------------------------------------------------------------------------------------------
    def capability(self, account: dict) -> dict:
        h = account.get("handle") or ""
        t = self._tokens(h)
        why = None
        if not (secret("X_CLIENT_ID")):
            why = "Add the X app's Client ID (X_CLIENT_ID) in Settings."
        elif not (t["access"] and t["refresh"] and t["user"]):
            why = f"Connect @{_norm(h)} to X (sign in as that account); its own tokens are missing."
        elif xcost.cap_usd() is None:
            why = "Set a monthly X spending cap (X_MONTHLY_CAP_USD) in Settings."
        purpose = " ".join(x.strip() for x in (account.get("label"), account.get("notes")) if x and x.strip()) or None
        return {"method": "public_direct" if not why else "disconnected", "ready": why is None, "why": why,
                "distinct_purpose": purpose, "one_post_per_clip": True}

    def _limit(self, account: dict) -> int:
        m = re.search(r"(?:char(?:acter)?[_ ]?limit|limit)\s*[:=]\s*(\d{3,6})", account.get("notes") or "", re.I)
        return int(m.group(1)) if m else DEFAULT_LIMIT

    def publish(self, attempt: Attempt) -> Result:
        a, h = attempt.account, attempt.account.get("handle") or ""
        if attempt.platform != "x":
            raise PreSendError("this publisher only posts to X")
        cap = self.capability(a)
        if not cap["ready"]:
            raise PreSendError(cap["why"])
        caption = (attempt.caption or "").strip()
        if not caption:
            raise PreSendError("caption is empty")
        if len(caption) > self._limit(a):
            raise PreSendError(f"caption is {len(caption)} characters; @{_norm(h)} allows {self._limit(a)}.")
        path = Path(attempt.render_path or "")
        try:
            size = path.stat().st_size
            if size <= 0:
                raise OSError
        except OSError:
            raise PreSendError("the approved video file cannot be read")
        est = xcost.estimate_cost(caption, True, None, size)
        xcost.check_cap(est["usd"])
        xcost.record(h, est["usd"], attempt.pub_id, "post", "estimate" + ("; link surcharge" if est["warnings"] else ""))

        # 1. upload (INIT -> APPEND... -> FINALIZE -> STATUS)
        r = self._req(h, "post", "/2/media/upload/initialize",
                      json={"media_type": "video/mp4", "total_bytes": size, "media_category": "tweet_video"})
        d = self._json(r).get("data") or {}
        if not (200 <= r.status_code < 300) or not d.get("id"):
            return self._fail(r, "upload start")
        media = str(d["id"])
        attempt.checkpoint(f"media:{media}")
        try:
            with open(path, "rb") as f:
                i = 0
                while chunk := f.read(CHUNK):
                    r = self._req(h, "post", f"/2/media/upload/{media}/append", data={"segment_index": str(i)},
                                  files={"media": ("chunk.bin", chunk, "application/octet-stream")})
                    if not (200 <= r.status_code < 300):
                        return self._fail(r, "upload chunk", f"media:{media}")
                    i += 1
        except OSError:
            raise ProviderUnknown("the video file stopped being readable during upload")
        r = self._req(h, "post", f"/2/media/upload/{media}/finalize")
        if not (200 <= r.status_code < 300):
            return self._fail(r, "upload finish", f"media:{media}")
        info = (self._json(r).get("data") or {}).get("processing_info")
        for _ in range(POLL_MAX):
            if not info or info.get("state") == "succeeded":
                break
            if info.get("state") == "failed":
                return Result("failed", f"media:{media}", note=f"X could not process the video: {_clean((info.get('error') or {}).get('message', 'processing failed'))}")
            self.sleep(min(max(int(info.get("check_after_secs") or 2), 1), 30))
            r = self._req(h, "get", f"/2/media/upload?command=STATUS&media_id={media}")
            if not (200 <= r.status_code < 300):
                return self._fail(r, "upload status", f"media:{media}")
            info = (self._json(r).get("data") or {}).get("processing_info")
        else:
            raise ProviderUnknown("X is still processing the video after the wait limit; no post was made")

        # 2. the one post
        attempt.checkpoint(f"ready:{media}")
        r = self._req(h, "post", "/2/tweets", json={"text": caption, "media": {"media_ids": [media]}})
        d = self._json(r).get("data") or {}
        if r.status_code >= 500 or r.status_code == 408:
            raise ProviderUnknown(f"X answered HTTP {r.status_code} to the post request; it may or may not exist")
        if not (200 <= r.status_code < 300) or not d.get("id"):
            return self._fail(r, "post", f"media:{media}")
        tid = str(d["id"])
        attempt.checkpoint(f"tweet:{tid}")

        # 3. who owns it
        info = self._lookup(h, tid)
        if info is None:
            raise ProviderUnknown(f"the post was created ({tid}) but its author could not be read yet")
        return Result("published", f"tweet:{tid}", tid, self._url(info["author"], tid), info["author"],
                      note="; ".join(est["warnings"]) or None)

    def _fail(self, r, step: str, job: str | None = None) -> Result:
        code = r.status_code
        why = "rate limited, try later" if code == 429 else "not allowed (check app permissions, video length and account limits)" if code == 403 else \
              "sign-in expired, connect the account again" if code == 401 else f"HTTP {code}"
        if code >= 500:
            raise ProviderUnknown(f"X failed during {step} (HTTP {code})")
        return Result("failed", job, note=f"X refused the {step}: {why}")

    @staticmethod
    def _url(author: str | None, tid: str) -> str:
        return f"https://x.com/{author}/status/{tid}" if author else f"https://x.com/i/status/{tid}"

    def _lookup(self, handle: str, tid: str) -> dict | None:
        """GET the post with its author and media. None when the call could not complete; {'missing': True} on a real not-found."""
        try:
            r = self._req(handle, "get", f"/2/tweets/{tid}?expansions=author_id,attachments.media_keys&user.fields=username&media.fields=type")
        except ProviderUnknown:
            return None
        d = self._json(r)
        if r.status_code == 404 or (not d.get("data") and any("not-found" in str(e.get("type", "")) or "Not Found" in str(e.get("title", ""))
                                                           for e in d.get("errors") or [] if isinstance(e, dict))):
            return {"missing": True}
        if not (200 <= r.status_code < 300) or not d.get("data"):
            return None
        inc = d.get("includes") or {}
        aid = d["data"].get("author_id")
        user = next((u for u in inc.get("users") or [] if u.get("id") == aid), None)
        return {"author": (user or {}).get("username"), "video": any(m.get("type") in ("video", "animated_gif") for m in inc.get("media") or [])}

    def reconcile(self, provider_job_id: str | None, account: dict) -> Result:
        """Look only. media: -> nothing was posted yet. ready: -> scan the account's recent posts for that media.
        tweet: -> fetch it. Never creates anything."""
        h = account.get("handle") or ""
        jid = provider_job_id or ""
        kind, _, ident = jid.partition(":")
        if not jid or kind == "media":
            return Result("failed", jid or None, absent=True, note="the post request was never sent, so no post exists")
        if kind == "tweet":
            info = self._lookup(h, ident)
            if info is None:
                return Result("unknown", jid, note="could not reach X to check the post")
            if info.get("missing"):
                return Result("failed", jid, absent=True, note="X reports the post does not exist")
            return Result("published", jid, ident, self._url(info["author"], ident), info["author"])
        if kind == "ready":
            uid = secret(_keys(h)["user"])
            try:
                r = self._req(h, "get", f"/2/users/{uid}/tweets?max_results=20&expansions=attachments.media_keys&media.fields=media_key,type&user.fields=username")
            except ProviderUnknown:
                return Result("unknown", jid, note="could not reach X to look for the post")
            d = self._json(r)
            if not (200 <= r.status_code < 300):
                return Result("unknown", jid, note=f"X answered HTTP {r.status_code} when listing recent posts")
            for t in d.get("data") or []:
                for mk in (t.get("attachments") or {}).get("media_keys") or []:
                    if str(mk).endswith("_" + ident):
                        return Result("published", f"tweet:{t['id']}", t["id"], self._url(_norm(h), t["id"]), _norm(h))
            return Result("unknown", jid, note="no matching post among the latest 20; check the profile before retrying")
        return Result("unknown", jid, note="unrecognised checkpoint")

    def verify(self, result: Result, account: dict) -> dict:
        h = account.get("handle") or ""
        tid = result.platform_post_id
        if not tid:
            return {"ok": False, "author": None, "permalink": None, "why": "no post id to check"}
        try:
            info = self._lookup(h, tid)
        except PreSendError as e:
            return {"ok": False, "author": None, "permalink": None, "why": str(e)}
        if not info or info.get("missing"):
            return {"ok": False, "author": None, "permalink": None, "why": "the post could not be read from X"}
        a = info.get("author")
        if _norm(a) != _norm(h):
            return {"ok": False, "author": a, "permalink": self._url(a, tid), "why": f"post belongs to @{a}, not @{_norm(h)}"}
        if not info.get("video"):
            return {"ok": False, "author": a, "permalink": self._url(a, tid), "why": "the post has no video"}
        return {"ok": True, "author": a, "permalink": self._url(a, tid), "why": None}
