"""Instagram Reels through the Instagram Graph API, one credential pair per handle (IG_USER_ID_<SLUG>, IG_ACCESS_TOKEN_<SLUG>).

Flow: create a REELS container (resumable) -> checkpoint its id at once -> upload the file -> poll processing (bounded)
-> media_publish -> checkpoint the media id -> read permalink and username. reconcile() only looks; it never publishes.
The Graph API cannot set the "Paid partnership" label on a Reel, so a campaign that requires that label is handed to
Steven BEFORE anything is sent.
"""

import os
import time

from .base import Attempt, Publisher, PreSendError, ProviderUnknown, Result, register, secret, slug

GRAPH = os.getenv("HQ_GRAPH_API", "https://graph.facebook.com/v25.0")
IG_LOGIN_GRAPH = os.getenv("HQ_IG_LOGIN_GRAPH_API", "https://graph.instagram.com/v25.0")
RUPLOAD = os.getenv("HQ_IG_UPLOAD_API", "https://rupload.facebook.com/ig-api-upload/v25.0")
_TRANSIENT_CODES = {1, 2, 4, 17, 32, 341}      # Meta codes where the request may still have taken effect


def _norm(h: str) -> str:
    return (h or "").strip().lstrip("@").lower()


class _MetaError(Exception):
    def __init__(self, err: dict):
        self.err = err or {}
        super().__init__(str(self.err.get("message") or "error"))

    @property
    def code(self):
        return self.err.get("code")

    @property
    def subcode(self):
        return self.err.get("error_subcode")


@register
class InstagramGraph(Publisher):
    name = "instagram_graph"
    platforms = ("instagram",)
    max_polls = 40
    poll_seconds = 6

    def __init__(self, http=None, sleep=time.sleep):
        if http is None:
            import requests as http
        super().__init__(http=http)
        self.sleep = sleep

    # ---- credentials (only this handle's own keys) -----------------------------------------------------------------
    def _creds(self, account: dict) -> tuple[str, str, str]:
        s = slug(account.get("handle") or "")
        user_id = secret(f"IG_USER_ID_{s}") if s else None
        token = secret(f"IG_ACCESS_TOKEN_{s}") if s else None
        if not (user_id and token):
            raise PreSendError(f"Instagram @{_norm(account.get('handle'))} is not connected yet.")
        base = IG_LOGIN_GRAPH if secret(f"IG_ROUTE_{s}") == "instagram_login" else GRAPH
        return user_id, token, base

    def capability(self, account: dict) -> dict:
        h = _norm(account.get("handle"))
        try:
            self._creds(account)
        except PreSendError:
            return {"method": "disconnected", "ready": False,
                    "why": f"Instagram @{h} has no connection of its own yet. Connect it in HQ settings (Instagram) with that account's Page or Instagram login."}
        return {"method": "public_direct", "ready": True, "why": None}

    # ---- http -------------------------------------------------------------------------------------------------------
    def _scrub(self, text: str, token: str) -> str:
        return str(text).replace(token, "[token]") if token else str(text)

    def _call(self, method: str, url: str, token: str, **kw) -> dict:
        """One request. Any failure to get an answer is ProviderUnknown; a Meta error body raises _MetaError."""
        headers = dict(kw.pop("headers", {}) or {})
        headers["Authorization"] = f"OAuth {token}"
        try:
            r = getattr(self.http, method)(url, headers=headers, timeout=kw.pop("timeout", 60), **kw)
            data = r.json()
        except Exception as e:                      # timeout, reset, bad body: the request may have landed
            raise ProviderUnknown(f"No clear answer from Instagram ({type(e).__name__}).") from None
        if isinstance(data, dict) and data.get("error"):
            raise _MetaError(data["error"])
        return data

    def _fail_note(self, e: _MetaError, token: str) -> str:
        return self._scrub(f"Instagram said: {e}", token)[:300]

    # ---- publish ----------------------------------------------------------------------------------------------------
    def publish(self, a: Attempt) -> Result:
        user_id, token, base = self._creds(a.account)       # PreSendError if missing
        d = a.disclosure or {}
        if d.get("required"):
            wording = (d.get("brief_wording") or "").strip()
            if d.get("platform_label") or not wording or wording.lower() not in a.caption.lower():
                act = d.get("platform_label") or "Paid partnership"
                return Result(state="needs_steven", note=(
                    f"Instagram's publishing API cannot set the \"{act}\" label. Post this clip from the Instagram app on "
                    f"@{_norm(a.account.get('handle'))} with Paid partnership switched on, then paste the Reel link."))
        if not a.render_path or not os.path.isfile(a.render_path):
            raise PreSendError("The approved clip file is missing.")

        fields = {"media_type": "REELS", "caption": (a.caption or "")[:2200], "share_to_feed": "true",
                  "upload_type": "resumable"}
        try:
            container = self._call("post", f"{base}/{user_id}/media", token, data=fields).get("id")
        except _MetaError as e:
            if e.code in _TRANSIENT_CODES:
                raise ProviderUnknown("Instagram gave a temporary error creating the post.") from None
            return Result(state="failed", note=self._fail_note(e, token))
        if not container:
            raise ProviderUnknown("Instagram answered without a container id.")
        container = str(container)
        a.checkpoint(container)

        try:
            with open(a.render_path, "rb") as f:
                up = self._call("post", f"{RUPLOAD}/{container}", token, data=f, timeout=600, headers={
                    "offset": "0", "file_size": str(os.path.getsize(a.render_path))})
        except _MetaError as e:
            return Result(state="failed", provider_job_id=container, note=self._fail_note(e, token))
        if not up.get("success"):
            return Result(state="failed", provider_job_id=container, note="Instagram did not accept the upload.")

        status = None
        for i in range(self.max_polls):
            try:
                st = self._call("get", f"{base}/{container}", token, params={"fields": "status_code,status"}, timeout=30)
            except _MetaError as e:
                if e.code in _TRANSIENT_CODES:
                    raise ProviderUnknown("Instagram gave a temporary error while processing.") from None
                return Result(state="failed", provider_job_id=container, note=self._fail_note(e, token))
            status = st.get("status_code")
            if status in ("FINISHED", "PUBLISHED"):
                break
            if status in ("ERROR", "EXPIRED"):
                return Result(state="failed", provider_job_id=container,
                              note=self._scrub(f"Instagram could not process the clip: {st.get('status') or status}", token)[:300])
            if i < self.max_polls - 1:
                self.sleep(self.poll_seconds)
        else:
            return Result(state="processing", provider_job_id=container,
                          note="Instagram is still processing the clip; check again before doing anything else.")

        try:
            media_id = self._call("post", f"{base}/{user_id}/media_publish", token, data={"creation_id": container}).get("id")
        except _MetaError as e:
            if e.code in _TRANSIENT_CODES:
                raise ProviderUnknown("Instagram gave a temporary error publishing; it may have posted.") from None
            return Result(state="failed", provider_job_id=container, note=self._fail_note(e, token))
        if not media_id:
            raise ProviderUnknown("Instagram answered the publish without a post id; it may have posted.")
        media_id = str(media_id)
        a.checkpoint(media_id)

        res = Result(state="published", provider_job_id=media_id, platform_post_id=media_id)
        try:
            info = self._call("get", f"{base}/{media_id}", token, params={"fields": "permalink,username"}, timeout=30)
            res.permalink, res.author_handle = info.get("permalink"), info.get("username")
        except (_MetaError, ProviderUnknown):
            res.note = "Posted; the link could not be read yet. Verification will look it up."
        return res

    # ---- reconcile (read only) --------------------------------------------------------------------------------------
    def reconcile(self, provider_job_id: str | None, account: dict) -> Result:
        try:
            user_id, token, base = self._creds(account)
        except PreSendError as e:
            return Result(state="unknown", provider_job_id=provider_job_id, note=str(e))
        if not provider_job_id:
            return Result(state="unknown", note="No Instagram id was recorded, so the Reels list must be checked by hand.")
        jid = str(provider_job_id)
        try:
            st = self._call("get", f"{base}/{jid}", token, params={"fields": "status_code,status"}, timeout=30)
        except _MetaError as e:
            msg = str(e).lower()
            if "nonexisting field" in msg or "status_code" in msg:       # it is a published media id, not a container
                return self._media(jid, token, base)
            if e.code == 100 and (e.subcode == 33 or "does not exist" in msg):
                try:                                                     # token must be good, or "absent" proves nothing
                    self._call("get", f"{base}/{user_id}", token, params={"fields": "username"}, timeout=30)
                except (_MetaError, ProviderUnknown):
                    return Result(state="unknown", provider_job_id=jid, note="Could not confirm with Instagram.")
                return Result(state="unknown", provider_job_id=jid, absent=True, note="Instagram confirms nothing exists for that id.")
            return Result(state="unknown", provider_job_id=jid, note=self._fail_note(e, token))
        except ProviderUnknown as e:
            return Result(state="unknown", provider_job_id=jid, note=str(e))
        code = st.get("status_code")
        if code == "PUBLISHED":
            return Result(state="unknown", provider_job_id=jid,
                          note="Instagram says this was published but gave no post id; find the Reel on the account and paste its link.")
        if code in ("ERROR", "EXPIRED"):
            return Result(state="failed", provider_job_id=jid,
                          note=self._scrub(f"Instagram could not process the clip: {st.get('status') or code}", token)[:300])
        if code in ("IN_PROGRESS", "FINISHED"):
            return Result(state="processing", provider_job_id=jid,
                          note="Ready on Instagram but not published." if code == "FINISHED" else "Still processing on Instagram.")
        if st.get("id") and not code:
            return self._media(jid, token, base)
        return Result(state="unknown", provider_job_id=jid, note="Instagram gave an unclear status.")

    def _media(self, media_id: str, token: str, base: str) -> Result:
        try:
            info = self._call("get", f"{base}/{media_id}", token, params={"fields": "permalink,username"}, timeout=30)
        except (_MetaError, ProviderUnknown) as e:
            return Result(state="unknown", provider_job_id=media_id, note=self._scrub(e, token)[:300])
        return Result(state="published", provider_job_id=media_id, platform_post_id=media_id,
                      permalink=info.get("permalink"), author_handle=info.get("username"))

    # ---- verify -----------------------------------------------------------------------------------------------------
    def verify(self, result: Result, account: dict) -> dict:
        try:
            _, token, base = self._creds(account)
        except PreSendError as e:
            return {"ok": False, "author": None, "permalink": None, "why": str(e)}
        mid = result.platform_post_id or result.provider_job_id
        if not mid:
            return {"ok": False, "author": None, "permalink": None, "why": "No Instagram post id to check."}
        try:
            info = self._call("get", f"{base}/{mid}", token, params={"fields": "permalink,username"}, timeout=30)
        except (_MetaError, ProviderUnknown) as e:
            return {"ok": False, "author": None, "permalink": None, "why": self._scrub(e, token)[:300]}
        author, link = info.get("username"), info.get("permalink")
        if not link:
            return {"ok": False, "author": author, "permalink": None, "why": "Instagram returned no public link for the post."}
        if _norm(author) != _norm(account.get("handle")):
            return {"ok": False, "author": author, "permalink": link,
                    "why": f"Post belongs to @{_norm(author) or 'unknown'}, not @{_norm(account.get('handle'))}."}
        return {"ok": True, "author": author, "permalink": link, "why": None}
