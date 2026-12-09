"""After posting: the post URL, the real submit-by time, submission state and earnings. Steven submits himself."""

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .. import db
from . import brief as briefmod
from . import store

EARN_KINDS = ("earned_est", "paid")

_URLS = {
    "tiktok": [r"https://(?:www\.)?tiktok\.com/@[\w.\-]+/video/\d+", r"https://(?:vm|vt)\.tiktok\.com/[\w\-]{5,}/?", r"https://(?:www\.)?tiktok\.com/t/[\w\-]{5,}/?"],
    "instagram": [r"https://(?:www\.)?instagram\.com/(?:[\w.]+/)?(?:reels?|p|tv)/[\w\-]+/?"],
    "x": [r"https://(?:www\.)?(?:x|twitter)\.com/\w{1,15}/status/\d+"],
    "youtube": [r"https://(?:www\.|m\.)?youtube\.com/shorts/[\w\-]{6,}", r"https://(?:www\.|m\.)?youtube\.com/watch\?(?:[^#\s]*&)?v=[\w\-]{6,}[^#\s]*",
                r"https://youtu\.be/[\w\-]{6,}"],
}


def platform_of_url(url: str) -> str | None:
    """The platform a public post URL belongs to, or None if it does not look like a post link."""
    url = (url or "").strip()
    for plat, rxs in _URLS.items():
        if any(re.fullmatch(rx + r"(?:\?[^\s#]*)?(?:#\S*)?", url) or re.fullmatch(rx, url) for rx in rxs):
            return plat
    return None


def _brief(render: dict) -> dict:
    return store.revision(render["job_id"], render["brief_rev"])["brief"]


def _utc(iso: str | None, tz: str | None) -> str:
    """ISO string -> UTC ISO. A time without an offset is read in the brief's timezone (or UTC)."""
    if not iso:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz) if tz else timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _fmt(utc_iso, tz):
    if not utc_iso:
        return "no deadline known"
    dt = datetime.fromisoformat(utc_iso)
    zone = ZoneInfo(tz) if tz else timezone.utc
    return f"{dt.astimezone(zone).strftime('%a %Y-%m-%d %H:%M %Z')} ({dt.astimezone(timezone.utc).strftime('%H:%M UTC')})"


def record_post(render_id: int, url: str, posted_at: str | None = None) -> dict:
    r = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not r:
        raise ValueError(f"no render {render_id}")
    url = (url or "").strip()
    plat = platform_of_url(url)
    if not plat:
        raise ValueError("that does not look like a public TikTok, Instagram or YouTube post link")
    if plat != r["platform"]:
        raise ValueError(f"that is a {plat} link but this clip is for {r['platform']}")
    b = _brief(r)
    tz = briefmod.value(b, "timezone")
    when = _utc(posted_at, tz)
    prior = store.one("SELECT * FROM desk_events WHERE render_id = ? AND kind = 'posted' AND url = ?", render_id, url)
    if not prior:
        store.event(r["job_id"], "posted", url=url, render_id=render_id, at=when)
    else:
        when = prior["at"]
    submit_by = briefmod.submission_deadline(when, b)
    store.add_need(r["job_id"], "submit", f"Submit {url} on Clipping.net by {_fmt(submit_by, tz)}.",
                   link=store.job(r["job_id"]).get("url_key"), need_id=f"submit-{render_id}")
    store.touch(r["job_id"], stage="posted")
    return {"render_id": render_id, "job_id": r["job_id"], "url": url, "platform": plat, "posted_at": when, "submit_by": submit_by}


def _targets(job_id, render_id):
    return [render_id] if render_id else [e["render_id"] for e in db.rows(
        "SELECT DISTINCT render_id FROM desk_events WHERE job_id = ? AND kind = 'posted'", job_id)] or [None]


def mark_submitted(job_id: int, render_id: int | None = None, evidence: str | None = None) -> None:
    for rid in _targets(job_id, render_id):
        store.event(job_id, "submitted", evidence=evidence, render_id=rid)
        store.clear_need(job_id, f"submit-{rid}")


def mark_accepted(job_id: int, render_id: int | None = None, evidence: str | None = None) -> None:
    for rid in _targets(job_id, render_id):
        store.event(job_id, "accepted", evidence=evidence, render_id=rid)


def record_earning(job_id: int, kind: str, amount, evidence: str | None = None, render_id: int | None = None) -> int:
    if kind not in EARN_KINDS:
        raise ValueError(f"kind must be one of {', '.join(EARN_KINDS)}")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
        raise ValueError("amount must be a positive number of dollars")
    if kind == "paid" and not (evidence or "").strip():
        raise ValueError("a paid amount needs evidence (payout screenshot name or reference); use earned_est for an estimate")
    return store.event(job_id, kind, amount=float(amount), evidence=evidence, render_id=render_id)


def totals(job_id: int) -> dict:
    """Job-wide money, estimated and paid kept apart."""
    out = {}
    for kind in EARN_KINDS:
        out[kind] = round(sum(e["amount"] or 0 for e in db.rows("SELECT amount FROM desk_events WHERE job_id = ? AND kind = ?", job_id, kind)), 2)
    return out


def submission_status(job_id: int, now: str | None = None) -> list[dict]:
    j = store.job(job_id)
    now_dt = datetime.fromisoformat(now) if now else datetime.now(timezone.utc)
    events = db.rows("SELECT * FROM desk_events WHERE job_id = ? ORDER BY id", job_id)
    posts = [e for e in events if e["kind"] == "posted"]
    out = []
    for p in posts:
        r = store.one("SELECT * FROM desk_renders WHERE id = ?", p["render_id"]) if p["render_id"] else None
        b = _brief(r) if r else store.revision(job_id, j["rev"])["brief"]
        mine = lambda e, p=p: e["render_id"] in (p["render_id"], None) or False
        kinds = {e["kind"] for e in events if mine(e) and e["kind"] in ("submitted", "accepted")}
        state = "accepted" if "accepted" in kinds else "submitted" if "submitted" in kinds else "posted"
        submit_by = briefmod.submission_deadline(p["at"], b)
        hours = round((datetime.fromisoformat(submit_by) - now_dt).total_seconds() / 3600, 1) if submit_by else None
        attributed = lambda k, p=p: sum(e["amount"] or 0 for e in events if e["kind"] == k and
                                   (e["render_id"] == p["render_id"] or (e["render_id"] is None and len(posts) == 1)))
        out.append({"render_id": p["render_id"], "platform": platform_of_url(p["url"]), "url": p["url"], "posted_at": p["at"],
                    "submit_by": submit_by, "hours_left": hours, "state": state,
                    "est": round(attributed("earned_est"), 2), "paid": round(attributed("paid"), 2)})
    return out


def handoff(job_id: int, now: str | None = None) -> str:
    j = store.job(job_id)
    b = store.revision(job_id, j["rev"])["brief"]
    tz = briefmod.value(b, "timezone")
    rows = submission_status(job_id, now)
    L = [f"Submit by hand: {j.get('campaign') or j.get('title') or 'campaign'} / {j.get('bounty') or 'bounty'}",
         f"Bounty link: {j.get('url_key') or 'not recorded'}",
         "Do this yourself on Clipping.net. The Desk never logs in or submits for you.", ""]
    if not rows:
        L.append("No posts recorded yet. Post the clip first, then record its link.")
    for i, r in enumerate(rows, 1):
        left = "unknown" if r["hours_left"] is None else (f"{r['hours_left']} hours left" if r["hours_left"] >= 0
                                                          else f"{-r['hours_left']} hours LATE")
        L += [f"{i}. {r['platform']}: {r['url']}", f"   Posted: {_fmt(r['posted_at'], tz)}",
              f"   Submit by: {_fmt(r['submit_by'], tz)} ({left})", f"   State: {r['state']}"]
    t = totals(job_id)
    L += ["", f"Earnings (estimated, not yet paid): ${t['earned_est']:.2f}", f"Earnings (paid, with evidence): ${t['paid']:.2f}",
          "After submitting, tell the Desk (mark submitted); keep the confirmation screenshot as evidence."]
    return "\n".join(L)
