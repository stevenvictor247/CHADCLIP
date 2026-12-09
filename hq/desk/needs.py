"""What Steven sees: the job board, one Needs Me list, priority, and per-campaign results."""

import json
from datetime import datetime, timezone

from .. import db
from . import store

OPEN_STAGES = ("intake", "needs_brief", "rights", "find", "render", "review", "deliver", "posted", "held")


def hours_left(deadline_iso: str | None, now: datetime | None = None) -> float | None:
    if not deadline_iso:
        return None
    now = now or datetime.now(timezone.utc)
    return round((datetime.fromisoformat(deadline_iso) - now).total_seconds() / 3600, 1)


def _fit(job_id: int) -> float:
    r = db.rows("SELECT AVG(score) a FROM desk_candidates WHERE job_id = ? AND status = 'picked'", job_id)[0]["a"]
    return float(r) if r is not None else 40.0


def _effort_minutes(j: dict, renders: list[dict]) -> int:
    unrendered = sum(1 for x in renders if x["status"] in ("queued", "rendering", "stale"))
    unreviewed = sum(1 for x in renders if x["status"] in ("rendered", "qc_failed"))
    return {"intake": 10, "needs_brief": 10, "rights": 5, "find": 5}.get(j["stage"], 0) + 3 * unrendered + 5 * unreviewed + 2


def next_action(j: dict) -> str:
    if j["stage"] == "held":
        return "Held: " + (j["hold_reason"] or "")
    if j["needs"]:
        return j["needs"][0]["text"]
    return {"intake": "Desk is reading the brief", "find": "Chad is picking moments", "render": "Chad is editing",
            "review": "Reviewer is checking", "deliver": "Packaging for Ready to Post", "posted": "Submit the post link on the bounty",
            "done": "Finished"}.get(j["stage"], j["stage"])


def priority(j: dict, renders: list[dict], now: datetime | None = None) -> float:
    """Higher = do first. Eligible work (joined, not held) ranks above blocked work; then time left, brief fit, effort."""
    hl = hours_left(j["deadline_at"], now)
    urgency = 20.0 if hl is None else (100.0 if hl <= 0 else 100.0 / (1 + hl / 24))
    eligible = j["membership"] == "joined" and j["stage"] != "held"
    return round((1000 if eligible else 0) + urgency + 0.5 * _fit(j["id"]) - 0.5 * _effort_minutes(j, renders), 1)


def board(now: datetime | None = None) -> list[dict]:
    out = []
    for jr in db.rows("SELECT id FROM desk_jobs ORDER BY id"):
        j = store.job(jr["id"])
        renders = db.rows("SELECT * FROM desk_renders WHERE job_id = ?", j["id"])
        from .intake import status_text
        out.append({
            "id": j["id"], "campaign": j["campaign"] or j["title"], "bounty": j["bounty"], "handle": j["handle"],
            "deadline": j["deadline_at"], "hours_left": hours_left(j["deadline_at"], now), "stage": j["stage"],
            "membership": j["membership"], "rev": j["rev"], "status": status_text(j), "next_action": next_action(j),
            "renders": {s: sum(1 for x in renders if x["status"] == s) for s in {x["status"] for x in renders}},
            "effort_min": _effort_minutes(j, renders), "priority": priority(j, renders, now),
            "open": j["stage"] in OPEN_STAGES, "origin": j["origin"], "url": j["url"],
        })
    return sorted(out, key=lambda r: (not r["open"], -r["priority"]))


def needs_me(now: datetime | None = None) -> list[dict]:
    """One list across every job, most urgent first."""
    items = []
    for row in board(now):
        if not row["open"]:
            continue
        j = store.job(row["id"])
        for n in j["needs"]:
            items.append({**n, "job_id": j["id"], "campaign": row["campaign"], "bounty": row["bounty"], "handle": row["handle"],
                          "deadline": row["deadline"], "hours_left": row["hours_left"], "priority": row["priority"]})
        # a posted clip waiting for the bounty submission
        from . import tracker
        try:
            for s in tracker.submission_status(j["id"]):
                if s["state"] == "posted":
                    items.append({"id": f"submit:{s['url']}", "kind": "submit", "text": f"Submit this post link on the bounty: {s['url']}",
                                  "link": j["url"], "job_id": j["id"], "campaign": row["campaign"], "bounty": row["bounty"],
                                  "handle": j["handle"], "deadline": s["submit_by"], "hours_left": hours_left(s["submit_by"], now),
                                  "priority": row["priority"] + 500})
        except Exception:
            pass
    return sorted(items, key=lambda i: -i["priority"])


def stats() -> list[dict]:
    """Per campaign: owner minutes, render time, approved clips, estimated and actual payout. Unknowns stay None."""
    out = {}
    for j in db.rows("SELECT * FROM desk_jobs"):
        name = j["campaign"] or j["title"]
        s = out.setdefault(name, {"campaign": name, "jobs": 0, "owner_minutes": 0.0, "owner_minutes_logged": False,
                                  "render_seconds": 0.0, "approved_clips": 0, "posts": 0, "submitted": 0, "accepted": 0,
                                  "estimated_usd": 0.0, "paid_usd": 0.0})
        s["jobs"] += 1
        for r in db.rows("SELECT status, render_seconds FROM desk_renders WHERE job_id = ?", j["id"]):
            s["render_seconds"] += r["render_seconds"] or 0
            s["approved_clips"] += r["status"] in ("approved", "delivered")
        for e in db.rows("SELECT kind, amount FROM desk_events WHERE job_id = ?", j["id"]):
            if e["kind"] == "owner_minutes":
                s["owner_minutes"] += e["amount"] or 0
                s["owner_minutes_logged"] = True
            elif e["kind"] == "posted":
                s["posts"] += 1
            elif e["kind"] == "submitted":
                s["submitted"] += 1
            elif e["kind"] == "accepted":
                s["accepted"] += 1
            elif e["kind"] == "earned_est":
                s["estimated_usd"] += e["amount"] or 0
            elif e["kind"] == "paid":
                s["paid_usd"] += e["amount"] or 0
    for s in out.values():
        s["render_seconds"] = round(s["render_seconds"], 1)
        s["usd_per_owner_hour"] = (round(s["paid_usd"] / (s["owner_minutes"] / 60), 2)
                                   if s["owner_minutes"] and s["paid_usd"] else None)
    return sorted(out.values(), key=lambda s: s["campaign"])
