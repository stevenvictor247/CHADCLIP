"""Manual route: CHADCLIP hands Steven the exact file and caption; he posts by hand and pastes the public URL back.

verify() accepts that pasted URL only when it is a post link of the right platform and the handle in the URL is the
account's handle. (TikTok and X links carry the handle; Instagram and YouTube links do not, so those need an extra check
by the caller and are held as not verified here.)
"""

import re

from .. import tracker
from .base import Attempt, Publisher, Result, register


def _norm(h: str) -> str:
    return (h or "").strip().lstrip("@").lower()


@register
class Manual(Publisher):
    name = "manual"
    platforms = ("tiktok", "instagram", "x", "youtube")

    def capability(self, account: dict) -> dict:
        return {"method": "manual", "ready": bool(account.get("handle")), "why": None if account.get("handle") else "no handle"}

    def publish(self, attempt: Attempt) -> Result:
        a = attempt.account
        label = (attempt.disclosure or {}).get("platform_label")
        disc = f" Turn on '{label}'." if (attempt.disclosure or {}).get("required") and label else ""
        note = (f"File: {attempt.render_path}\nCaption: {attempt.caption}\n"
                f"Destination: {attempt.platform} @{_norm(a.get('handle'))}\n"
                f"Do this: post the file with that caption on that account{disc}, then paste the public post link back here.")
        return Result(state="needs_steven", note=note)

    def reconcile(self, provider_job_id, account: dict) -> Result:
        return Result(state="needs_steven", note="waiting for the public post link")   # looks only; there is no provider

    def verify(self, result: Result, account: dict) -> dict:
        url = (result.permalink or "").strip()
        plat = tracker.platform_of_url(url)
        if plat != account.get("platform"):
            return {"ok": False, "author": None, "permalink": url or None,
                    "why": f"that link is not a public {account.get('platform')} post URL"}
        m = re.search(r"(?:tiktok\.com|x\.com|twitter\.com)/@?([\w.]+)/", url)
        if not m:
            return {"ok": False, "author": None, "permalink": url,
                    "why": "this link does not show which account posted it; open it and confirm the handle"}
        if _norm(m.group(1)) != _norm(account.get("handle")):
            return {"ok": False, "author": m.group(1), "permalink": url,
                    "why": f"link is under @{m.group(1)}, not @{_norm(account.get('handle'))}"}
        return {"ok": True, "author": m.group(1), "permalink": url, "why": None}
