"""The state machine that moves one job forward. advance() is idempotent and restart-safe: run it again after a crash.

intake -> (needs: brief/membership/assets) -> rights -> find -> render -> review -> deliver -> posted -> done
A hold or a missing thing stops only that job; every other job keeps moving.
"""

import os
import re
from contextlib import contextmanager
from pathlib import Path

from .. import db
from . import brief as briefmod
from . import rights, store

MAX_QC_RETRIES = 2


def drop_root() -> Path:
    return Path(os.getenv("CHADCLIP_DROP_ROOT") or Path.home() / "Desktop" / "CHADCLIP" / "Drop Here")


def slug(s: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:n] or "job"


def drop_dir(job: dict) -> Path:
    return drop_root() / f"{job['id']}-{slug(job['campaign'] or job['title'])}"


@contextmanager
def job_lock(job_id: int):
    """One worker per job. The OS drops the lock if the process dies, so a crash never wedges a job (fcntl on Mac and Linux,
    msvcrt on Windows)."""
    path = store.desk_dir("locks") / f"job-{job_id}.lock"
    f = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        yield False
        return
    try:
        yield True
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()


def queue(job_id: int) -> int | None:
    """Queue a Desk task for the job unless one is already waiting. Returns the task id (or None if one exists)."""
    if db.rows("SELECT 1 FROM tasks WHERE agent = 'Desk' AND status IN ('queued', 'running') AND params LIKE ?", f'%"job": {job_id}%'):
        return None
    return db.create_task("Desk", f"Move campaign job #{job_id} forward.", {"job": job_id}, created_by="Steven")


def after_intake(job_id: int, revised: bool = False) -> None:
    j = store.job(job_id)
    b = store.revision(job_id)["brief"]
    if revised:
        store.touch(job_id, stage="intake")
        store.add_need(job_id, "brief_changed", "The instructions changed. Review the changes, then the desk re-edits.",
                       need_id="brief_changed")
    if j["url"] and _bookmark(j["url"]):
        unknown = briefmod.critical_unknowns(b)
        if unknown:
            store.add_need(job_id, "paste_brief",
                           f"Clipping.net can't be read automatically. Open this bounty and copy its Brief, Assets and any Overview "
                           f"or announcements into the box (or download the assets): {j['url']}", link=j["url"], need_id="paste_brief")
    queue(job_id)


def _bookmark(url: str) -> bool:
    from .intake import is_bookmark_only
    return is_bookmark_only(url)


def scan_drop(job_id: int) -> int:
    """Register new files that arrived in this job's drop folder. Returns how many were new."""
    from .intake import _add_assets, VIDEO, AUDIO, IMAGE
    j = store.job(job_id)
    d = drop_dir(j)
    if not d.exists():
        return 0
    before = db.rows("SELECT COUNT(*) n FROM desk_assets WHERE job_id = ?", job_id)[0]["n"]
    _add_assets(job_id, [str(p) for p in sorted(d.iterdir()) if p.suffix.lower() in VIDEO | AUDIO | IMAGE])
    return db.rows("SELECT COUNT(*) n FROM desk_assets WHERE job_id = ?", job_id)[0]["n"] - before


def advance(job_id: int, max_steps: int = 20, transcriber=None) -> dict:
    """Do everything that can be done now for this job. Returns the job's resulting stage and needs."""
    with job_lock(job_id) as got:
        if not got:
            return {"job_id": job_id, "busy": True}
        for _ in range(max_steps):
            if not _step(job_id, transcriber):
                break
    j = store.job(job_id)
    return {"job_id": job_id, "stage": j["stage"], "hold_reason": j["hold_reason"], "needs": j["needs"], "busy": False}


def _set(job_id, stage, hold=None):
    store.touch(job_id, stage=stage, hold_reason=hold)


def _need_once(job_id, need_id, kind, text, **kw):
    store.add_need(job_id, kind, text, need_id=need_id, **kw)


def _step(job_id: int, transcriber=None) -> bool:
    """One move. True means something changed and another step may help."""
    from . import moments, qc, render
    j = store.job(job_id)
    r = store.revision(job_id)
    b = r["brief"]
    if j["stage"] == "done":
        return False

    # Holds stop only this job.
    hs = [h for h in rights.holds(job_id) if h["scope"] == "job"]
    if hs:
        _set(job_id, "held", " ".join(h["text"] for h in hs))
        for h in hs:
            _need_once(job_id, "hold:" + h["code"], "hold", h["text"])
        return False
    if j["stage"] == "held":
        _set(job_id, "intake")
        for n in j["needs"]:
            if n["id"].startswith("hold:"):
                store.clear_need(job_id, n["id"])
        return True

    scan_drop(job_id)
    assets = rights.evaluate_assets(job_id)
    sources = [a for a in assets if a["kind"] == "source"]

    # A changed brief: Steven just needs to know; editing continues under the new revision.
    # Membership is separate from asset permission and account eligibility.
    if j["membership"] != "joined":
        _need_once(job_id, "confirm_membership", "membership",
                   "Confirm you've joined this campaign and bounty on the platform (the desk can't see your account).")
        _set(job_id, "rights")
        return False
    store.clear_need(job_id, "confirm_membership")

    if not sources:
        d = drop_dir(j)
        d.mkdir(parents=True, exist_ok=True)
        named = [s.get("url") or s.get("name") for s in briefmod.value(b, "sources") or []]
        _need_once(job_id, "provide_assets", "assets",
                   "No footage yet. Save the authorized source file(s) from the campaign's Assets"
                   + (f" ({', '.join(named)})" if named else "") + f" into this folder: {d}. The job resumes by itself.",
                   path=str(d), link=(named[0] if named else j["url"]))
        _set(job_id, "needs_brief")
        return False
    store.clear_need(job_id, "provide_assets")

    cleared = [a for a in sources if a["rights"] == "cleared"]
    if not cleared:
        for a in sources:
            _need_once(job_id, f"grant:{a['id']}", "rights",
                       f"The brief doesn't name \"{a['name']}\". Say where permission to clip it comes from "
                       f"(brief line or sponsor message), or deny it.", path=a["path"])
        _set(job_id, "rights")
        return False
    for a in cleared:
        store.clear_need(job_id, f"grant:{a['id']}")

    # Candidates
    cands = db.rows("SELECT * FROM desk_candidates WHERE job_id = ? AND rev = ?", job_id, j["rev"])
    if not cands:
        _set(job_id, "find")
        picked = moments.shortlist(job_id, transcriber=transcriber)
        if not picked:
            _need_once(job_id, "no_moments", "moments", "No moment in the authorized footage earns a clip for this brief. Check the footage or time ranges.")
            return False
        store.clear_need(job_id, "no_moments")
        return True
    if not any(c["status"] == "picked" for c in cands):
        _need_once(job_id, "no_moments", "moments", "Moments were found but none is safe to cut (misleading-cut flags). Review the shortlist.")
        return False

    # The same moment used in another campaign or account: say so before it ships twice.
    for c in cands:
        for f in store.jl(c["flags"], []):
            if str(f).startswith("overlap:") and c["status"] == "picked":
                other = str(f).split(":", 1)[1]
                _need_once(job_id, f"overlap:{c['id']}", "overlap",
                           f"Candidate {c['start_s']:.0f}-{c['end_s']:.0f}s is already used in job #{other}. Posting the same cut from "
                           f"two accounts or campaigns can break their duplicate-content rules: pick different footage or confirm it is fine.")

    # Renders: make rows, render the representative first when there is a batch.
    render.ensure_renders(job_id)
    rows = db.rows("SELECT * FROM desk_renders WHERE job_id = ? AND brief_rev = ? ORDER BY id", job_id, j["rev"])
    if not rows:
        return False
    _set(job_id, "render")
    todo = [x for x in rows if x["status"] in ("queued", "rendering")]
    if len(rows) > 1:
        rep = rows[0]
        if rep["status"] in ("queued", "rendering"):
            todo = [rep]
        elif rep["status"] != "approved" and rep["status"] != "delivered" and not _rep_approved(job_id):
            # Hold the rest until Steven approves one representative cut; corrections carry forward.
            _need_once(job_id, f"review:{rep['id']}", "review",
                       f"Review this representative cut first (render #{rep['id']}). Your corrections apply to the rest.",
                       path=rep["path"])
            if rep["status"] == "qc_failed":
                pass
            else:
                return _qc_and_continue(job_id, [rep], qc, render)
    if todo:
        for x in todo:
            render.render_variant(x["id"])
            write_copy(x["id"])
        return True
    for x in rows:   # a render finished before its copy existed (crash between the two): write it now
        if x["status"] == "rendered" and not _has_copy(x):
            write_copy(x["id"])
    return _qc_and_continue(job_id, rows, qc, render)


def _rep_approved(job_id: int) -> bool:
    return bool(db.rows("SELECT 1 FROM desk_events WHERE job_id = ? AND kind = 'rep_approved'", job_id))


def _qc_and_continue(job_id, rows, qc, render) -> bool:
    from . import deliver
    changed = False
    for x in rows:
        if x["status"] == "rendered" and not x["qc"]:
            res = qc.check(x["id"])
            changed = True
            if not res["ok"]:
                tries = len(db.rows("SELECT 1 FROM desk_events WHERE job_id = ? AND render_id = ? AND kind = 'qc_retry'", job_id, x["id"]))
                if tries < MAX_QC_RETRIES:
                    store.event(job_id, "qc_retry", render_id=x["id"], evidence="; ".join(d["what"] for d in res["defects"] if d["severity"] == "fail"))
                    # Back to Chad: drop the bad file and its cache note so it is cut again from the source.
                    for suffix in (".mp4", ".json"):
                        Path(x["path"]).with_suffix(suffix).unlink(missing_ok=True)
                    db.execute("UPDATE desk_renders SET status = 'queued', qc = NULL, sha256 = NULL WHERE id = ?", x["id"])
                    render.render_variant(x["id"])
                    write_copy(x["id"])
                    return True
                _need_once(job_id, f"qc:{x['id']}", "review",
                           "Failed checks after retries: " + "; ".join(f"{d['t']}s {d['what']}" if d.get("t") is not None else d["what"] for d in res["defects"]),
                           path=x["path"])
            for h in res.get("needs_human") or []:
                _need_once(job_id, f"look:{x['id']}:{abs(hash(h)) % 9999}", "review", f"Inspect render #{x['id']}: {h}", path=x["path"])
    if changed:
        return True
    ready = [x for x in rows if x["status"] == "rendered" and x["qc"]]
    for x in ready:
        res = store.jl(x["qc"], {})
        if res.get("ok"):
            _need_once(job_id, f"approve:{x['id']}", "approve",
                       f"Watch and approve render #{x['id']} ({x['platform']}).", path=x["path"])
    approved = [x for x in rows if x["status"] == "approved"]
    for x in approved:
        store.clear_need(job_id, f"approve:{x['id']}")
        store.clear_need(job_id, f"review:{x['id']}")
        if not accounts_ok(job_id):
            return False
        try:
            deliver.deliver(x["id"])
        except ValueError as e:
            if "fixture" not in str(e):
                raise
            deliver.deliver(x["id"], allow_fixture=True)   # drafts and fixtures stay outside Ready to Post
        changed = True
    delivered = db.rows("SELECT * FROM desk_renders WHERE job_id = ? AND status = 'delivered'", job_id)
    for x in delivered:
        if _publish(job_id, x):
            changed = True
    if changed:
        return True
    _set(job_id, "review" if ready else store.job(job_id)["stage"])
    return False


def _media_url_for(path: str):
    """A function giving providers that fetch media an expiring, file-bound URL (None if that module is not available)."""
    try:
        from . import media_url
    except ImportError:
        return None
    return lambda: media_url.public_url(media_url.issue(path)[0])


def _publish(job_id: int, x: dict) -> bool:
    """Send one delivered render to its best eligible, ready destination through the executor. True if anything changed.

    One handle per clip: the same cut is never spread across several accounts. Standing authorization covers handles whose
    permission is 'approved'; drafts-only, paused or unconnected handles keep the finished package and say what is missing."""
    from . import accounts, executor
    if db.rows("SELECT 1 FROM desk_publish_jobs WHERE render_id = ? AND status != 'failed'", x["id"]):
        return False
    j = store.job(job_id)
    assets = db.rows("SELECT * FROM desk_assets WHERE job_id = ?", job_id)
    from . import deliver
    if deliver._is_fixture(j, assets):
        return False
    m = accounts.match(job_id)
    cands = [a for a in m["eligible"] if a["platform"] == x["platform"]]
    blocked = []
    for a in cands:
        why = executor.precheck(x["id"], a["id"])
        if not why:
            r = executor.publish_render(x["id"], a["id"], media_url=_media_url_for(x["delivered_path"] and x["path"]))
            if r["state"] == "needs_steven":
                _need_once(job_id, f"publish:{x['id']}", "publish", f"@{a['handle']}: {r['note']}", path=x["delivered_path"])
            return True
        blocked.append(f"@{a['handle']}: {'; '.join(why)}")
    if blocked:
        _need_once(job_id, f"publish:{x['id']}", "publish",
                   "Not published yet. " + " | ".join(blocked) + " The finished package is in Ready to Post.", path=x["delivered_path"])
    return False


def _has_copy(x: dict) -> bool:
    return bool(list(store.desk_dir("renders", x["job_id"]).glob(f"{x['id']}-copy.txt")))


def write_copy(render_id: int) -> Path:
    """The posting copy for one render: hook, required tags and the disclosure line, in the file the reviewer reads."""
    from . import deliver
    x = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    j = store.job(x["job_id"])
    b = store.revision(j["id"], x["brief_rev"])["brief"]
    card = deliver.build_card(x, j, b, j["handle"] or "your handle")
    lines = [card["caption"] or j["campaign"] or ""]
    d = card["disclosure"]
    if d["required"]:
        lines.append(f"Disclosure: paid partnership / sponsored. {d['brief_wording']}")
    path = store.desk_dir("renders", x["job_id"]) / f"{render_id}-copy.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def accounts_ok(job_id: int) -> bool:
    """A handle must be eligible before anything lands in Ready to Post. Otherwise prepare a setup kit."""
    from . import accounts
    m = accounts.match(job_id)
    if m["eligible"]:
        best = m.get("best") or m["eligible"][0]
        store.touch(job_id, handle=best["handle"])
        store.clear_need(job_id, "account_setup")
        return True
    b = store.revision(job_id)["brief"]
    plats = briefmod.value(b, "platforms") or ["tiktok"]
    aud = (briefmod.value(b, "audience") or {}).get("country") or "US"
    kit = accounts.setup_kit(plats[0], audience=aud, job_id=job_id)
    why = "; ".join(f"{i['account']['handle']}: {', '.join(i['reasons'])}" for i in m["ineligible"]) or "no account yet"
    _need_once(job_id, "account_setup", "account", f"No eligible handle ({why}). Setup kit ready; you finish signup, 2FA and ownership verification.",
               path=kit.get("kit_path") if isinstance(kit, dict) else None)
    return False
