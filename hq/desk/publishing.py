"""The one publishing queue: who may post which approved clip where, what each account can really do, and what counts as live.

A publish job is unique per (clip render, account), so two workers can never publish the same clip to the same account.
A post only counts as submitted-ready after its public URL opens and matches the handle (verify). Passwords, tokens and
cookies never enter this module or its tables; the roster import reads handles and routes only.
"""

import html
import os
import re
import urllib.parse
import zipfile
from pathlib import Path

from .. import db
from . import accounts, store

METHODS = ("public_direct", "inbox_draft", "manual", "disconnected")
PERMISSIONS = ("approved", "drafts", "paused")
PUBLISHERS = ("instagram_graph", "x_api", "buffer", "metricool", "manual")
_PLATFORM_NAMES = {"tiktok": "tiktok", "instagram": "instagram", "x": "x", "twitter": "x", "youtube": "youtube"}


# ---- roster ----------------------------------------------------------------------------------------------------------

ROSTER_CANDIDATES = (
    "~/Library/CloudStorage/OneDrive-WayneStateUniversity/CHADCLIP Account Roster.docx",
    "~/Desktop/CHADCLIP/CHADCLIP Account Roster.docx",
)
# Template prompts that Word leaves in an unfilled field. A value equal to one of these is blank, not an answer.
_PROMPTS = {
    "@username", "Paste the profile link", "Short name and the clips you plan to post", "Email, Google, Apple, or other",
    "Choose drafts only, approved campaign clips, or paused", "CHADCLIP fills this in after setup",
    "Inbox upload, public Direct Post, or manual", "Connected Reels publisher or manual",
    "Manual until an X video publisher is verified", "Publisher name and channel or integration ID",
    "Pending, or verified handle and date", "Unconnected, needs sign-in, or connected", "Who needs to do what, if anything",
    "Publisher and channel",
}
# The only fields read. Sign-in method, password-manager entry and anything credential-like are never read or stored.
_FIELDS = (("Exact handle", "handle"), ("Public profile URL", "profile_url"), ("Account label and focus", "label"),
           ("Posting permission", "permission"), ("Publishing method", "method"), ("Publisher and channel", "publisher_channel"))


def roster_path(path=None) -> Path:
    """The roster to import: the path given, else CHADCLIP_ROSTER, else the first existing known location."""
    for c in ([path] if path else []) + [os.environ.get("CHADCLIP_ROSTER")] + list(ROSTER_CANDIDATES):
        if c and Path(c).expanduser().is_file():
            return Path(c).expanduser()
    raise ValueError("No roster found. Save it as CHADCLIP Account Roster.docx in OneDrive or on the Desktop, or pass its path.")


def parse_roster(path) -> list[dict]:
    """Every account block in the roster with its allowed fields. Template prompts count as blank."""
    xml = zipfile.ZipFile(path).read("word/document.xml").decode("utf-8")
    text = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"</w:(?:p|tc)>", "\n", xml)))
    lines = [x.strip() for x in text.split("\n") if x.strip() and x.strip() != "|"]
    labels = {label for label, _ in _FIELDS}
    out, cur = [], None
    for i, line in enumerate(lines):
        m = re.fullmatch(r"(TikTok|Instagram|X|Twitter) account (\d+) of \d+", line)
        if m:
            cur = {"platform": _PLATFORM_NAMES[m.group(1).lower()], "slot": int(m.group(2))}
            out.append(cur)
            continue
        if cur is None:
            continue
        for label, key in _FIELDS:
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if line == label and nxt and nxt not in _PROMPTS and nxt not in labels:
                cur[key] = nxt
    return out


def _slug(handle: str) -> str:
    return handle.strip().lstrip("@").lower()


def import_roster(path=None) -> dict:
    """Register every roster account that has a real handle. Safe to repeat: matches on platform and exact handle (any case).

    Returns counts by platform, blank slots skipped, accounts whose permission still needs Steven, and data warnings."""
    rows = parse_roster(roster_path(path))
    seen, ids, warnings, undecided, blank = set(), [], [], [], 0
    counts: dict[str, int] = {}
    for a in rows:
        handle = (a.get("handle") or "").strip()
        if not re.fullmatch(r"@?[\w.]{2,30}", handle):
            blank += 1
            continue
        key = (a["platform"], _slug(handle))
        if key in seen:
            warnings.append(f"{a['platform']} @{handle.lstrip('@')} appears more than once in the roster; kept one")
            continue
        seen.add(key)
        perm = (a.get("permission") or "").lower()
        permission = ("paused" if "pause" in perm else "drafts" if "draft" in perm else
                      "approved" if ("campaign" in perm or "approved" in perm) else None)
        meth = (a.get("method") or "").lower()
        method = "public_direct" if "direct" in meth else "inbox_draft" if "inbox" in meth else "manual" if meth == "manual" else None
        profile = (a.get("profile_url") or "").split("?")[0] or None
        slug_in_url = re.search(r"(?:tiktok\.com/@|instagram\.com/|x\.com/|twitter\.com/)([\w.]+)", profile or "")
        if slug_in_url and slug_in_url.group(1).lower() != _slug(handle):
            warnings.append(f"{a['platform']} @{handle.lstrip('@')}: profile link points to {slug_in_url.group(1)}. Confirm the exact handle.")
        aid = accounts.add(a["platform"], handle)
        pub = (a.get("publisher_channel") or "").split("/")[0].strip().lower() or None
        set_route(aid, publisher=pub if pub in PUBLISHERS else None, method=method, permission=permission,
                  profile_url=profile, label=a.get("label"))
        if permission is None:
            undecided.append(f"{a['platform']} @{handle.lstrip('@')}")
        counts[a["platform"]] = counts.get(a["platform"], 0) + 1
        ids.append(aid)
    return {"imported": len(ids), "counts": counts, "blank_slots_skipped": blank, "permission_needs_steven": undecided,
            "warnings": warnings, "account_ids": ids}


# ---- routes and capability --------------------------------------------------------------------------------------------

def set_route(account_id: int, publisher=None, channel_id=None, method=None, permission=None, profile_url=None, label=None) -> None:
    if method and method not in METHODS:
        raise ValueError(f"method must be one of {', '.join(METHODS)}")
    if permission and permission not in PERMISSIONS:
        raise ValueError(f"permission must be one of {', '.join(PERMISSIONS)}")
    from . import publishers as _p
    allowed = sorted(set(PUBLISHERS) | set(_p.names()))
    if publisher and publisher not in allowed:
        raise ValueError(f"publisher must be one of {', '.join(allowed)}")
    db.execute("UPDATE desk_accounts SET publisher = COALESCE(?, publisher), channel_id = COALESCE(?, channel_id), "
               "method = COALESCE(?, method), permission = COALESCE(?, permission), profile_url = COALESCE(?, profile_url), "
               "label = COALESCE(?, label), checked_at = ? WHERE id = ?",
               publisher, channel_id, method, permission, profile_url, label, db.now(), account_id)


def capability(a: dict) -> dict:
    """What this account can really do now, and the one thing Steven must do if it cannot publish publicly."""
    method = a.get("method") or ("disconnected" if not a.get("publisher") else "manual")
    ready = method == "public_direct" and a.get("permission") == "approved" and bool(a.get("verified"))
    if ready:
        nxt = None
    elif method == "disconnected" or not a.get("publisher"):
        nxt = f"Connect {a['platform']} @{a['handle']} to a publisher (Metricool) and approve video publishing."
    elif not a.get("verified"):
        nxt = f"Confirm @{a['handle']} is yours and verified on {a['platform']}."
    elif a.get("permission") != "approved":
        nxt = f"Set @{a['handle']} posting permission to approved campaign clips (now: {a.get('permission') or 'unset'})."
    else:
        nxt = f"@{a['handle']} publishes as {method}: you finish the post from the exported file."
    return {"account_id": a["id"], "platform": a["platform"], "handle": a["handle"], "publisher": a.get("publisher"),
            "channel_id": a.get("channel_id"), "method": method, "permission": a.get("permission"), "verified": bool(a.get("verified")),
            "public_ready": ready, "next_action": nxt}


def capabilities() -> list[dict]:
    return [capability(a) for a in db.rows("SELECT * FROM desk_accounts ORDER BY platform, handle")]


# ---- the queue ----------------------------------------------------------------------------------------------------------

def precheck(render_id: int, account_id: int) -> list[str]:
    """Reasons this clip must not publish to this account right now (empty list = go). Run immediately before publishing."""
    from . import deliver, qc
    r = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    a = accounts.get(account_id)
    if not r or not a:
        return ["unknown clip or account"]
    j = store.job(r["job_id"])
    why = []
    if r["platform"] != a["platform"]:
        why.append(f"clip is cut for {r['platform']} but @{a['handle']} is on {a['platform']}")
    if j["stage"] == "held":
        why.append(f"campaign is held: {j['hold_reason']}")
    if not qc.is_approved(render_id):
        why.append("clip is not approved for its current file and brief revision")
    assets = db.rows("SELECT * FROM desk_assets WHERE job_id = ?", j["id"])
    if deliver._is_fixture(j, assets):
        why.append("fixture or demo material is never published")
    c = capability(a)
    if not c["public_ready"]:
        why.append(c["next_action"] or "account cannot publish publicly")
    m = accounts.match(j["id"])
    if account_id not in {e["id"] for e in m["eligible"]}:
        reasons = next((i["reasons"] for i in m["ineligible"] if i["account"]["id"] == account_id), ["not eligible for this campaign"])
        why.append("not eligible: " + "; ".join(reasons))
    return why


def claim(render_id: int, account_id: int) -> int | None:
    """Take the publish slot for (clip, account). None means someone already holds or finished it: do not publish again."""
    r = store.one("SELECT job_id FROM desk_renders WHERE id = ?", render_id)
    ts = db.now()
    with db.connect() as c:
        cur = c.execute("INSERT OR IGNORE INTO desk_publish_jobs (render_id, account_id, job_id, status, created_at, updated_at) "
                        "VALUES (?, ?, ?, 'publishing', ?, ?)", (render_id, account_id, r["job_id"], ts, ts))
        if cur.rowcount:
            return cur.lastrowid
        # A failed job may be retried by its owner; anything else is taken.
        cur = c.execute("UPDATE desk_publish_jobs SET status = 'publishing', error = NULL, updated_at = ? "
                        "WHERE render_id = ? AND account_id = ? AND status = 'failed'", (ts, render_id, account_id))
        if cur.rowcount:
            return c.execute("SELECT id FROM desk_publish_jobs WHERE render_id = ? AND account_id = ?", (render_id, account_id)).fetchone()["id"]
    return None


def update(pub_id: int, **fields) -> None:
    fields["updated_at"] = db.now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE desk_publish_jobs SET {cols} WHERE id = ?", *fields.values(), pub_id)


def submitted_to_publisher(pub_id: int, publisher: str, publisher_job_id: str) -> None:
    """Record the publisher's id right away, so a timed-out upload is checked at the publisher before any retry."""
    update(pub_id, publisher=publisher, publisher_job_id=publisher_job_id)


def needs_steven(pub_id: int, note: str) -> None:
    update(pub_id, status="needs_steven", note=note)


def fail(pub_id: int, error: str) -> None:
    update(pub_id, status="failed", error=error[:500])


def verify(pub_id: int, url: str, fetch=None) -> dict:
    """Open the public URL and confirm platform and handle. Only then is the job 'published' and listed as ready to submit."""
    from . import tracker
    pj = store.one("SELECT * FROM desk_publish_jobs WHERE id = ?", pub_id)
    a = accounts.get(pj["account_id"])
    plat = tracker.platform_of_url(url)
    if plat != a["platform"]:
        raise ValueError(f"that link is not a public {a['platform']} post URL")
    path_handle = re.search(r"(?:tiktok\.com|instagram\.com|x\.com|twitter\.com)/@?([\w.]+)/", url)
    if path_handle and path_handle.group(1).lower() not in ("reel", "reels", "p", "tv") and path_handle.group(1).lower().lstrip("@") != a["handle"].lower():
        raise ValueError(f"link is under @{path_handle.group(1)}, not @{a['handle']}")
    info = (fetch or _fetch)(url, plat)
    if not info.get("ok"):
        raise ValueError(f"the post did not open publicly ({info.get('why', 'no response')})")
    if info.get("author") and info["author"].lower().lstrip("@") != a["handle"].lower():
        raise ValueError(f"post belongs to @{info['author']}, not @{a['handle']}")
    update(pub_id, status="published", public_url=url, verified_at=db.now(), error=None)
    return info


def _fetch(url: str, plat: str) -> dict:
    """A public check: TikTok's oEmbed names the author; other platforms must return 200 for the post page."""
    import requests
    try:
        if plat == "tiktok":
            r = requests.get("https://www.tiktok.com/oembed?url=" + urllib.parse.quote(url, safe=""), timeout=15)
            if r.ok:
                d = r.json()
                return {"ok": True, "author": (d.get("author_unique_id") or "").strip(), "title": d.get("title")}
            return {"ok": False, "why": f"oEmbed {r.status_code}"}
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"}, allow_redirects=True)
        return {"ok": r.status_code == 200, "why": f"HTTP {r.status_code}"}
    except Exception as e:
        return {"ok": False, "why": str(e)[:120]}


# ---- result for Steven ---------------------------------------------------------------------------------------------------

def result(job_id: int) -> dict:
    """Ready-to-submit posts (verified only), the copy-all block, and what actually needs Steven."""
    j = store.job(job_id)
    ready, waiting = [], []
    for p in db.rows("SELECT * FROM desk_publish_jobs WHERE job_id = ? ORDER BY id", job_id):
        a = accounts.get(p["account_id"])
        cand = store.one("SELECT c.hook FROM desk_candidates c JOIN desk_renders r ON r.candidate_id = c.id WHERE r.id = ?", p["render_id"]) or {}
        row = {"platform": a["platform"], "handle": a["handle"], "title": (cand.get("hook") or f"clip {p['render_id']}")[:80],
               "url": p["public_url"], "status": p["status"], "note": p["note"] or p["error"]}
        (ready if p["status"] == "published" and p["verified_at"] else waiting).append(row)
    needs = [n["text"] for n in j["needs"]] + [f"@{w['handle']} ({w['platform']}): {w['note']}" for w in waiting
                                                if w["status"] in ("needs_steven", "failed") and w["note"]]
    return {"campaign": j["campaign"] or j["title"], "campaign_url": j["url"], "ready_to_submit": ready,
            "copy_all": "\n".join(r["url"] for r in ready), "needs_steven": needs, "not_ready": waiting}


def format_result(job_id: int) -> str:
    r = result(job_id)
    L = [f"{r['campaign']} — {r['campaign_url'] or 'no campaign URL recorded'}", "", "Ready to submit"]
    L += [f"- {x['platform']} @{x['handle']} · {x['title']} · {x['url']}" for x in r["ready_to_submit"]] or ["- none verified yet"]
    L += ["", "Copy all", r["copy_all"] or "(nothing verified yet)", "", "Needs Steven"]
    L += [f"- {n}" for n in r["needs_steven"]] or ["- nothing"]
    return "\n".join(L)
