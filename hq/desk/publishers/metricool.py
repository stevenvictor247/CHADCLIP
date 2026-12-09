"""Metricool, operator-assisted.

Metricool's MCP tools (createScheduledPost, getScheduledPosts, ...) exist only inside a Claude session; the backend cannot
call them, and Metricool's REST API needs the Advanced plan. So publish() writes a durable instruction file and returns
'processing' with provider_job_id 'operator:<pub_id>'. An operator session (Claude) completes it with the Metricool tools
and records the outcome with record_outcome() (the coordinator wires that to an executor entry point). reconcile() only
reads the same file.

File: <data>/desk/operator-queue/metricool-<pub_id>.json
  {pub_id, publisher, brand_id, platform, handle, caption, media_url, render_path, disclosure, created_at,
   outcome: null | {state: published|failed|needs_steven, permalink, author_handle, note, at}}
Operator steps: read the file, open the media_url (or use render_path), createScheduledPost for brand_id (TikTok, auto-publish
on, disclosure applied if required), then record_outcome(pub_id, 'published', permalink=<public TikTok URL>, ...).
"""

import json
import os
from datetime import datetime, timezone

from .. import store, tracker
from .base import Attempt, PreSendError, Publisher, Result, register, secret


def _norm(h: str) -> str:
    return (h or "").strip().lstrip("@").lower()


def _path(pub_id):
    return store.desk_dir("operator-queue") / f"metricool-{pub_id}.json"


def _read(pub_id) -> dict | None:
    try:
        return json.loads(_path(pub_id).read_text())
    except (OSError, ValueError):
        return None


def _write(pub_id, doc: dict, exclusive=False) -> None:
    p = _path(pub_id)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2))
    if exclusive and p.exists():
        tmp.unlink()
        return
    os.replace(tmp, p)


def record_outcome(pub_id: int, state: str, permalink: str | None = None, author_handle: str | None = None,
                   note: str | None = None) -> None:
    """Called after the operator finishes in Metricool. state: published | failed | needs_steven."""
    if state not in ("published", "failed", "needs_steven"):
        raise ValueError("state must be published, failed or needs_steven")
    doc = _read(pub_id)
    if doc is None:
        raise ValueError(f"no operator instruction for publish {pub_id}")
    doc["outcome"] = {"state": state, "permalink": permalink, "author_handle": author_handle, "note": note,
                      "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _write(pub_id, doc)


@register
class Metricool(Publisher):
    name = "metricool"
    platforms = ("tiktok", "instagram", "youtube")

    def __init__(self, http=None):
        super().__init__(http=http)

    def capability(self, account: dict) -> dict:
        if not account.get("channel_id"):
            return {"method": "inbox_draft", "ready": False,
                    "why": f"no Metricool brand id is set for @{_norm(account.get('handle'))}"}
        why = ("operator-assisted: a Claude session posts it with the Metricool tools"
               + ("; the API token is set but the API route is not built" if secret("METRICOOL_API_TOKEN") else ""))
        return {"method": "inbox_draft", "ready": True, "why": why}

    def publish(self, attempt: Attempt) -> Result:
        a = attempt.account
        if not a.get("channel_id"):
            raise PreSendError("no Metricool brand id is set for this account")
        media = attempt.media_url() if attempt.media_url else None
        _write(attempt.pub_id, {
            "pub_id": attempt.pub_id, "publisher": "metricool", "brand_id": a["channel_id"], "platform": attempt.platform,
            "handle": _norm(a.get("handle")), "caption": attempt.caption, "media_url": media, "render_path": attempt.render_path,
            "disclosure": attempt.disclosure or {}, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "outcome": None}, exclusive=True)
        jid = f"operator:{attempt.pub_id}"
        attempt.checkpoint(jid)
        return Result(state="processing", provider_job_id=jid, note="waiting for the operator to post it in Metricool")

    def reconcile(self, provider_job_id: str | None, account: dict) -> Result:
        if not provider_job_id or not provider_job_id.startswith("operator:"):
            return Result(state="unknown", note="no operator instruction recorded")
        pub_id = provider_job_id.split(":", 1)[1]
        doc = _read(pub_id)
        if doc is None:
            return Result(state="unknown", absent=True, note="no operator instruction file exists; nothing was handed off")
        o = doc.get("outcome")
        if not o:
            return Result(state="processing", provider_job_id=provider_job_id, note="operator has not completed it yet")
        return Result(state=o["state"], provider_job_id=provider_job_id, permalink=o.get("permalink"),
                      author_handle=o.get("author_handle"), note=o.get("note"))

    def verify(self, result: Result, account: dict) -> dict:
        url = result.permalink
        if not url or tracker.platform_of_url(url) != account.get("platform"):
            return {"ok": False, "author": None, "permalink": url, "why": "no public post link for this platform was recorded"}
        author = result.author_handle
        if author and _norm(author) != _norm(account.get("handle")):
            return {"ok": False, "author": author, "permalink": url, "why": f"posted under @{_norm(author)}"}
        return {"ok": True, "author": author, "permalink": url, "why": None}
