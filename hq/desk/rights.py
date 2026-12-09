"""Rights and eligibility, checked separately: membership, each asset, each account. Conflicts hold only that job.

Nothing here treats a supplied source URL as permission. An asset is 'cleared' only when the brief's own wording grants it
(source named in the brief's sources field, within its time ranges) or Steven grants it with a note.
"""

import re

from .. import db
from . import brief as briefmod
from . import store

# Project restrictions from Agent HQ's rules: never post gambling/betting/crypto/trading branded clips on TikTok; never use a
# school's name, logo or film; Warden blocks brands/teams/schools in the Etsy village (same spirit here).
SCHOOL = re.compile(r"\b(wayne state|wsu|warriors?)\b", re.I)
RESTRICTED_TOPICS = re.compile(r"\b(gambl\w*|betting|sportsbook|casino|crypto\w*|token|trading|forex|nft)\b", re.I)


def _text(job_id: int) -> str:
    r = store.revision(job_id)
    return r["raw_text"] if r else ""


def holds(job_id: int) -> list[dict]:
    """Reasons this job must not be edited or posted: [{code, text, scope, platform?}]. Acknowledged ones are dropped."""
    j = store.job(job_id)
    r = store.revision(job_id)
    b = r["brief"]
    out = []
    if briefmod.value(b, "ai_edit_restriction"):
        out.append({"code": "ai_edit", "scope": "job",
                    "text": "The campaign restricts AI-assisted edits. Chad uses automated captions and auto-picked cuts. "
                            "Ask the sponsor whether that counts, then release this hold.",
                    "quote": b["fields"]["ai_edit_restriction"]["quote"]})
    text = _text(job_id)
    if SCHOOL.search(text):
        out.append({"code": "school", "scope": "job", "text": "The brief mentions a school or team. HQ never uses a school's name, logo or film in side businesses.",
                    "quote": None})
    if RESTRICTED_TOPICS.search(text):
        out.append({"code": "restricted_topic", "scope": "platform", "platform": "tiktok",
                    "text": "Gambling, betting, crypto or trading brand. HQ never posts these on TikTok; other platforms need your call.",
                    "quote": None})
    for a in db.rows("SELECT * FROM desk_assets WHERE job_id = ? AND rights = 'denied'", job_id):
        if a["kind"] == "source":
            out.append({"code": f"asset_denied:{a['id']}", "scope": "asset", "text": f"{a['name']}: {a['rights_evidence'] or 'rights denied'}", "quote": None})
    music = briefmod.value(b, "music_rights") or ""
    for a in db.rows("SELECT * FROM desk_assets WHERE job_id = ? AND kind = 'music' AND rights != 'cleared'", job_id):
        if re.search(r"\b(no|not|don't|do not|never|prohibit)\b[^.]*\b(music|copyright)", music, re.I):
            out.append({"code": f"music_conflict:{a['id']}", "scope": "asset",
                        "text": f"{a['name']} is music, but the brief prohibits outside music. It will not be used.", "quote": b["fields"]["music_rights"]["quote"]})
    acked = {e["evidence"].split("|", 1)[0] for e in db.rows("SELECT evidence FROM desk_events WHERE job_id = ? AND kind = 'hold_released'", job_id)}
    return [h for h in out if h["code"] not in acked]


def release_hold(job_id: int, code: str, note: str) -> None:
    """Steven confirms a hold is fine (e.g. sponsor says captions are OK). Recorded with his note."""
    if not note.strip():
        raise ValueError("Add a note saying why it is OK (for example, what the sponsor told you).")
    store.event(job_id, "hold_released", evidence=f"{code}|{note.strip()}")


def set_membership(job_id: int, state: str) -> None:
    if state not in ("unknown", "joined", "not_joined"):
        raise ValueError("membership must be unknown, joined or not_joined")
    store.touch(job_id, membership=state)
    if state == "joined":
        store.clear_need(job_id, "confirm_membership")


def _source_named(asset: dict, b: dict) -> str | None:
    """The brief sentence that grants this asset, if the asset's file name (or sha) appears in the brief's sources wording."""
    quote = b["fields"]["sources"].get("quote") or ""
    stem = asset["name"].rsplit(".", 1)[0].lower()
    for sent in briefmod.sentences(quote):
        if stem and stem in sent.lower():
            return sent
        for s in briefmod.value(b, "sources") or []:
            ref = (s.get("url") or s.get("name") or "").lower()
            if ref and ref.rsplit("/", 1)[-1].rsplit(".", 1)[0] == stem and ref in sent.lower():
                return sent
    return None


def evaluate_assets(job_id: int) -> list[dict]:
    """Auto-clear assets the brief names; set their allowed time ranges. Never overrides a person's decision."""
    b = store.revision(job_id)["brief"]
    ranges = briefmod.value(b, "time_ranges") or []
    out = []
    for a in db.rows("SELECT * FROM desk_assets WHERE job_id = ?", job_id):
        if a["rights"] == "unknown" and a["kind"] == "source":
            why = _source_named(a, b)
            if why:
                db.execute("UPDATE desk_assets SET rights = 'cleared', rights_evidence = ?, ranges = ? WHERE id = ?",
                           f"Brief: {why}", _json(ranges), a["id"])
                a = store.one("SELECT * FROM desk_assets WHERE id = ?", a["id"])
        out.append(a)
    return out


def _json(v):
    import json
    return json.dumps(v)


def grant_asset(asset_id: int, evidence: str, ranges: list | None = None) -> None:
    if not evidence.strip():
        raise ValueError("Say where the permission comes from (the brief line, a sponsor message).")
    db.execute("UPDATE desk_assets SET rights = 'cleared', rights_evidence = ?, ranges = ? WHERE id = ?",
               evidence.strip(), _json(ranges or []), asset_id)


def deny_asset(asset_id: int, evidence: str) -> None:
    db.execute("UPDATE desk_assets SET rights = 'denied', rights_evidence = ? WHERE id = ?", evidence.strip() or "denied", asset_id)


def evaluate(job_id: int) -> dict:
    """Three separate verdicts plus holds. ok_to_edit needs membership + a cleared source + no job hold."""
    j = store.job(job_id)
    assets = evaluate_assets(job_id)
    hs = holds(job_id)
    cleared = [a for a in assets if a["kind"] == "source" and a["rights"] == "cleared"]
    job_hold = [h for h in hs if h["scope"] == "job"]
    asset_status = [{"id": a["id"], "name": a["name"], "kind": a["kind"], "rights": a["rights"], "evidence": a["rights_evidence"]} for a in assets]
    try:
        from . import accounts
        acct = accounts.match(job_id)
    except Exception as e:   # accounts module unavailable: report unknown instead of guessing
        acct = {"eligible": [], "ineligible": [], "gap": True, "error": str(e)}
    return {
        "membership": j["membership"],
        "assets": asset_status,
        "accounts": acct,
        "holds": hs,
        "ok_to_edit": j["membership"] == "joined" and bool(cleared) and not job_hold,
        "ok_to_deliver": bool(acct.get("eligible")) and not job_hold,
    }
