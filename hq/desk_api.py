"""Dashboard and chat routes for the Campaign Desk. Every POST needs the X-HQ header (HQ's own pages only)."""

import json
import os
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import db
from .desk import accounts, brief as briefmod, intake, needs, pipeline, publishing, qc, rights, store, tracker

router = APIRouter(prefix="/api/desk")
STATIC = Path(__file__).parent / "static"


def _hq(request: Request):
    if request.headers.get("x-hq") != "1":
        raise HTTPException(403, "Use the HQ dashboard for this")


def _job(job_id: int) -> dict:
    j = store.job(job_id)
    if not j:
        raise HTTPException(404, f"No campaign job #{job_id}")
    return j


def _guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e))


class IntakeIn(BaseModel):
    text: str = ""
    files: list[str] = []
    origin: str = "dashboard"


def submit(text: str, files: list[str] | None = None, origin: str = "dashboard") -> dict:
    """The one service behind the dashboard tile, the Scout inbox and chat: same job id and status everywhere."""
    return intake.submit(text, files or [], origin=origin)


@router.post("/intake")
def intake_route(body: IntakeIn, request: Request):
    _hq(request)
    return _guard(submit, body.text, body.files, body.origin if body.origin in ("dashboard", "chat", "api") else "dashboard")


@router.get("/board")
def board():
    return {"jobs": needs.board(), "needs": needs.needs_me(), "stats": needs.stats()}


@router.get("/needs")
def needs_route():
    return {"needs": needs.needs_me()}


@router.get("/stats")
def stats():
    return {"stats": needs.stats()}


def detail(job_id: int) -> dict:
    j = _job(job_id)
    r = store.revision(job_id)
    renders = db.rows("SELECT * FROM desk_renders WHERE job_id = ? ORDER BY id", job_id)
    for x in renders:
        x["qc"] = store.jl(x["qc"], None)
        x["approved_now"] = bool(x["status"] == "approved" and qc.is_approved(x["id"]))
    return {"job": j, "revision": {"rev": r["rev"], "created_at": r["created_at"], "changes": r["changes"], "brief": r["brief"]},
            "revisions": [{"rev": x["rev"], "created_at": x["created_at"]} for x in
                          db.rows("SELECT rev, created_at FROM desk_revisions WHERE job_id = ? ORDER BY rev", job_id)],
            "rights": rights.evaluate(job_id),
            "candidates": db.rows("SELECT * FROM desk_candidates WHERE job_id = ? AND rev = ? ORDER BY score DESC", job_id, j["rev"]),
            "renders": renders, "posts": tracker.submission_status(job_id),
            "events": db.rows("SELECT * FROM desk_events WHERE job_id = ? ORDER BY id DESC LIMIT 50", job_id)}


@router.get("/job/{job_id}")
def job_detail(job_id: int):
    return detail(job_id)


@router.post("/job/{job_id}/advance")
def advance(job_id: int, request: Request):
    _hq(request)
    _job(job_id)
    return {"task_id": pipeline.queue(job_id), "message": "Queued. The desk is on it."}


class MembershipIn(BaseModel):
    state: str


@router.post("/job/{job_id}/membership")
def membership(job_id: int, body: MembershipIn, request: Request):
    _hq(request)
    _job(job_id)
    _guard(rights.set_membership, job_id, body.state)
    pipeline.queue(job_id)
    return {"message": f"Membership set to {body.state}."}


class GrantIn(BaseModel):
    evidence: str
    ranges: list[list[float]] = []


@router.post("/asset/{asset_id}/grant")
def grant(asset_id: int, body: GrantIn, request: Request):
    _hq(request)
    a = store.one("SELECT job_id FROM desk_assets WHERE id = ?", asset_id)
    if not a:
        raise HTTPException(404, "No such asset")
    _guard(rights.grant_asset, asset_id, body.evidence, body.ranges)
    pipeline.queue(a["job_id"])
    return {"message": "Permission recorded."}


@router.post("/asset/{asset_id}/deny")
def deny(asset_id: int, body: GrantIn, request: Request):
    _hq(request)
    a = store.one("SELECT job_id FROM desk_assets WHERE id = ?", asset_id)
    if not a:
        raise HTTPException(404, "No such asset")
    rights.deny_asset(asset_id, body.evidence)
    return {"message": "Marked as not allowed."}


class HoldIn(BaseModel):
    code: str
    note: str


@router.post("/job/{job_id}/hold/release")
def release(job_id: int, body: HoldIn, request: Request):
    _hq(request)
    _job(job_id)
    _guard(rights.release_hold, job_id, body.code, body.note)
    store.clear_need(job_id, "hold:" + body.code)
    pipeline.queue(job_id)
    return {"message": "Hold released with your note."}


class ApproveIn(BaseModel):
    sha256: str
    reviewer: str = "Steven"
    representative: bool = False


@router.post("/render/{render_id}/approve")
def approve(render_id: int, body: ApproveIn, request: Request):
    _hq(request)
    x = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not x:
        raise HTTPException(404, "No such render")
    _guard(qc.approve, render_id, body.sha256, body.reviewer)
    if body.representative:
        store.event(x["job_id"], "rep_approved", render_id=render_id)
    store.clear_need(x["job_id"], f"approve:{render_id}")
    store.clear_need(x["job_id"], f"review:{render_id}")
    pipeline.queue(x["job_id"])
    return {"message": "Approved for this exact file and brief revision."}


def _render_file(render_id: int, kind: str = "delivered") -> Path:
    x = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not x:
        raise HTTPException(404, "No such render")
    p = x["delivered_path"] if kind == "delivered" and x["delivered_path"] else x["path"]
    if not p:
        raise HTTPException(404, "Not rendered yet")
    return Path(p)


@router.get("/render/{render_id}/video")
def video(render_id: int):
    x = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not x or not x["path"] or not Path(x["path"]).is_file():
        raise HTTPException(404, "No video yet")
    return FileResponse(x["path"], media_type="video/mp4", headers={"Cache-Control": "no-store"})


@router.get("/render/{render_id}/card")
def card(render_id: int):
    x = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not x or not x["delivered_path"]:
        raise HTTPException(404, "Not delivered yet")
    f = Path(x["delivered_path"]) / "posting-card.json"
    if not f.is_file():
        raise HTTPException(404, "Posting card missing")
    return json.loads(f.read_text())


@router.post("/render/{render_id}/open-folder")
def open_folder(render_id: int, request: Request):
    _hq(request)
    x = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not x or not x["delivered_path"]:
        raise HTTPException(404, "Not delivered yet")
    path = x["delivered_path"]
    if sys.platform == "darwin":
        subprocess.Popen(["open", path])
    elif os.name == "nt":
        os.startfile(path)  # noqa
    else:
        subprocess.Popen(["xdg-open", path])
    return {"message": "Opened.", "path": path}


class PostedIn(BaseModel):
    url: str
    posted_at: str | None = None


@router.post("/render/{render_id}/posted")
def posted(render_id: int, body: PostedIn, request: Request):
    _hq(request)
    return _guard(tracker.record_post, render_id, body.url, body.posted_at)


class EventIn(BaseModel):
    render_id: int | None = None
    evidence: str | None = None


@router.post("/job/{job_id}/submitted")
def submitted(job_id: int, body: EventIn, request: Request):
    _hq(request)
    _job(job_id)
    _guard(tracker.mark_submitted, job_id, body.render_id, body.evidence)
    return {"message": "Recorded as submitted."}


@router.post("/job/{job_id}/accepted")
def accepted(job_id: int, body: EventIn, request: Request):
    _hq(request)
    _job(job_id)
    _guard(tracker.mark_accepted, job_id, body.render_id, body.evidence)
    return {"message": "Recorded as accepted."}


class MoneyIn(BaseModel):
    kind: str
    amount: float
    evidence: str = ""


@router.post("/job/{job_id}/earning")
def earning(job_id: int, body: MoneyIn, request: Request):
    _hq(request)
    _job(job_id)
    _guard(tracker.record_earning, job_id, body.kind, body.amount, body.evidence)
    return {"message": "Recorded."}


class MinutesIn(BaseModel):
    minutes: float


@router.post("/job/{job_id}/minutes")
def minutes(job_id: int, body: MinutesIn, request: Request):
    _hq(request)
    _job(job_id)
    if not 0 < body.minutes <= 600:
        raise HTTPException(400, "Minutes must be between 0 and 600")
    store.event(job_id, "owner_minutes", amount=body.minutes)
    return {"message": "Logged."}


class AccountIn(BaseModel):
    platform: str
    handle: str
    audience: str | None = None
    followers: int | None = None
    verified: bool = False
    linked_clipping: bool = False


@router.get("/accounts")
def list_accounts():
    return {"accounts": db.rows("SELECT * FROM desk_accounts ORDER BY id")}


@router.post("/accounts")
def add_account(body: AccountIn, request: Request):
    _hq(request)
    return {"id": _guard(accounts.add, body.platform, body.handle, body.audience, body.followers, body.verified, body.linked_clipping)}


@router.post("/job/{job_id}/setup-kit")
def setup_kit(job_id: int, request: Request):
    _hq(request)
    b = store.revision(_job(job_id)["id"])["brief"]
    plats = briefmod.value(b, "platforms") or ["tiktok"]
    return accounts.setup_kit(plats[0], audience=(briefmod.value(b, "audience") or {}).get("country") or "US", job_id=job_id)


@router.get("/panel.js")
def panel_js():
    return FileResponse(STATIC / "desk-panel.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@router.get("/publish/capabilities")
def publish_capabilities():
    return {"accounts": publishing.capabilities()}


class RosterIn(BaseModel):
    path: str | None = None


@router.post("/roster/import")
def roster_import(body: RosterIn, request: Request):
    _hq(request)
    result = _guard(publishing.import_roster, body.path)
    return {**{k: v for k, v in result.items() if k != "account_ids"}, "accounts": publishing.capabilities()}


class RouteIn(BaseModel):
    publisher: str | None = None
    channel_id: str | None = None
    method: str | None = None
    permission: str | None = None


@router.post("/accounts/{account_id}/route")
def account_route(account_id: int, body: RouteIn, request: Request):
    _hq(request)
    from .desk import executor
    if body.publisher:
        _guard(executor.assign_publisher, account_id, body.publisher)     # refuses a switch while a post is unsettled
    _guard(publishing.set_route, account_id, None, body.channel_id, body.method, body.permission)
    return {"account": publishing.capability(accounts.get(account_id))}


@router.get("/publish/queue")
def publish_queue():
    rows = db.rows("SELECT p.*, a.platform, a.handle FROM desk_publish_jobs p JOIN desk_accounts a ON a.id = p.account_id ORDER BY p.id DESC LIMIT 100")
    return {"jobs": rows}


class OperatorIn(BaseModel):
    state: str
    permalink: str | None = None
    author_handle: str | None = None
    note: str | None = None


@router.post("/publish/{pub_id}/operator-result")
def publish_operator_result(pub_id: int, body: OperatorIn, request: Request):
    _hq(request)
    from .desk import executor
    return _guard(executor.settle_operator, pub_id, body.state, body.permalink, body.author_handle, body.note)


_X_PENDING: dict = {}    # state -> (handle, verifier); lives only while the sign-in page is open


@router.get("/x/connect/{handle}")
def x_connect(handle: str):
    """Start X sign-in for one roster handle. Open the returned url while signed in to X as exactly that account."""
    from .desk.publishers import x as xpub, PreSendError
    row = db.rows("SELECT * FROM desk_accounts WHERE platform = 'x' AND LOWER(handle) = LOWER(?)", handle.lstrip("@"))
    if not row:
        raise HTTPException(400, f"@{handle.lstrip('@')} is not an X account in the roster")
    try:
        start = xpub.XPublisher().connect_url(row[0]["handle"])
    except PreSendError as e:
        raise HTTPException(400, str(e))
    _X_PENDING[start["state"]] = (row[0]["id"], row[0]["handle"], start["verifier"])
    return {"url": start["url"], "handle": row[0]["handle"], "instruction": f"Sign in to X as @{row[0]['handle']} and approve."}


@router.post("/publish/{pub_id}/reconcile")
def publish_reconcile(pub_id: int, request: Request):
    _hq(request)
    from .desk import executor
    if not store.one("SELECT 1 x FROM desk_publish_jobs WHERE id = ?", pub_id):
        raise HTTPException(404, "No such publish job")
    return executor.reconcile(pub_id)


@router.get("/job/{job_id}/result")
def job_result(job_id: int):
    _job(job_id)
    return {**publishing.result(job_id), "text": publishing.format_result(job_id)}
