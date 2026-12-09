"""The dashboard and its API. Run with: python -m hq serve"""

import time

import hashlib
import hmac
import os
import traceback
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import activity, agents, away, approvals, boss, campaigns, connections, creators, db, discovery, football, instagram_auth, ledger, money, settings, setup_check, tiktok_auth, update, youtube_auth
from . import desk_api, etsy, etsy_api, lens_api, muse_api, nudge_api, queue_api, recruiter_api, rerun_api, sweep_api, trim_api
from .config import CLIPS_DIR, FOOTBALL_DATA, FOOTBALL_OUTBOX, HAS_LLM, PASSWORD, SOURCES_DIR, village_of

app = FastAPI(title="Agent HQ")
app.include_router(queue_api.router)
app.include_router(desk_api.router)
app.include_router(nudge_api.router)
app.include_router(lens_api.router)
app.include_router(rerun_api.router)
app.include_router(sweep_api.router)
app.include_router(trim_api.router)
app.include_router(muse_api.router)
app.include_router(recruiter_api.router)
app.include_router(etsy_api.router)
app.mount("/clips", StaticFiles(directory=CLIPS_DIR), name="clips")
STATIC = Path(__file__).parent / "static"
SESSION_COOKIE = "hq_session"


def _session_token() -> str:
    """The cookie value a logged-in browser holds. Changing HQ_PASSWORD logs everyone out."""
    return hmac.new(PASSWORD.encode(), b"agent-hq-session", hashlib.sha256).hexdigest()


# Without a password HQ only listens on this computer, so only these names may reach it. This stops a website
# from pointing its own domain at 127.0.0.1 ("DNS rebinding") to read HQ or press its buttons.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"} | {
    h.strip().lower() for h in os.getenv("HQ_ALLOWED_HOSTS", "").split(",") if h.strip()}
CHANGES = ("POST", "PUT", "PATCH", "DELETE")


def _host(request: Request) -> str:
    host = request.headers.get("host", "").lower()
    if host.startswith("["):  # [::1]:8000
        return host[1:].split("]")[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


@app.middleware("http")
async def guard(request: Request, call_next):
    """Two locks against other websites open in the same browser:
    - without HQ_PASSWORD, only requests addressed to this computer by name are answered;
    - anything that changes something (approve, post, send, save) must come from HQ's own pages, which add an X-HQ
      header that other websites can't send. Without this a web page could quietly press Approve on a pitch email."""
    if not PASSWORD and _host(request) not in LOCAL_HOSTS and not request.url.path.startswith("/desk/media/"):
        return JSONResponse({"detail": "HQ only answers this computer. Set HQ_PASSWORD to open it from others."},
                            status_code=403)
    if (request.method in CHANGES and request.url.path.startswith("/api/")
            and request.headers.get("x-hq") != "1"):
        return JSONResponse({"detail": "Use the HQ dashboard for this"}, status_code=403)
    return await call_next(request)


def _note_steven(request: Request) -> None:
    """Away mode: opening the dashboard or pressing something in it means Steven is here. Background refreshes don't."""
    path = request.url.path
    if (request.method == "GET" and path == "/") or (request.method in CHANGES and path.startswith("/api/")):
        try:
            away.seen()
        except Exception:
            traceback.print_exc()   # never let this bookkeeping block a page


@app.middleware("http")
async def require_login(request: Request, call_next):
    """With HQ_PASSWORD set, every page except the login page needs the session cookie."""
    # /sample/<secret> is the private link in a pitch email: the unguessable token is the key, so streamers need no login.
    if request.url.path in ("/login", "/logout") or request.url.path.startswith(("/sample/", "/desk/media/", "/desk/x/callback")):
        return await call_next(request)
    if not PASSWORD or hmac.compare_digest(request.cookies.get(SESSION_COOKIE, ""), _session_token()):
        _note_steven(request)
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Log in first"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


class ChatIn(BaseModel):
    text: str


class TaskIn(BaseModel):
    agent: str
    instructions: str
    params: dict = {}


class SettingsIn(BaseModel):
    values: dict[str, str] = {}
    accounts: dict[str, bool] = {}
    account_edits: dict[str, dict[str, str]] = {}
    new_account: dict[str, str] = {}
    pitch: dict[str, str] = {}


def _from_hq_page(request: Request):
    """Settings, updates and restarts only answer HQ's own pages (a custom header other websites can't send)."""
    if request.headers.get("x-hq") != "1":
        raise HTTPException(403, "Use the HQ dashboard for this")


class TestIn(BaseModel):
    values: dict[str, str] = {}   # keys typed on the Settings page but not saved yet


class ClipEdit(BaseModel):
    title: str | None = None
    caption: str | None = None


def _pending_clips() -> list[dict]:
    """Waiting clips, each with `flags`: the problems written on its card."""
    from . import gate, review
    try:
        clips = gate.score_pending()   # best first by Gate's score
    except Exception:   # the dashboard never breaks over a score
        clips = db.rows("SELECT * FROM clips WHERE status = 'pending_approval' ORDER BY score DESC, id")
    try:
        found = review.pending_issues(clips, review._chad_settings())
    except Exception:   # the dashboard never breaks over a flag check
        found = {}
    return [{**c, "flags": found.get(c["id"], [])} for c in clips]


def _library() -> list[dict]:
    """Clips that have left the approval queue, newest first, with where each was posted."""
    clips = db.rows("SELECT * FROM clips WHERE status != 'pending_approval' ORDER BY id DESC LIMIT 100")
    posts = db.rows("SELECT clip_id, platform, account, status, url, error FROM posts ORDER BY id")
    for c in clips:
        c["posts"] = [p for p in posts if p["clip_id"] == c["id"]]
    return clips


def _ideas_summary() -> dict:
    from . import muse
    return muse.summary()


def _gate_summary() -> dict:
    from . import gate
    try:
        return gate.summary()
    except Exception:
        return {}


def _tally_summary() -> dict:
    from . import tally
    return tally.summary()


@app.on_event("startup")
def _startup():
    db.init()
    update.check_in_background()
    from .desk import executor
    executor.recover(startup=True)   # settle anything a previous process left mid-publish; only the lock holder acts


@app.get("/desk/x/callback")
def desk_x_callback(code: str = "", state: str = "", error: str = ""):
    """X redirects here after Steven signs in. The tokens are saved only if the signed-in account is the roster handle."""
    from fastapi.responses import HTMLResponse
    from .desk import executor, publishing
    from .desk.publishers import PreSendError, x as xpub
    pending = desk_api._X_PENDING.pop(state, None)
    if error or not code or not pending:
        return HTMLResponse("<h3>X sign-in was not completed.</h3><p>Start again from CHADCLIP.</p>", status_code=400)
    aid, handle, verifier = pending
    try:
        who = xpub.XPublisher().exchange_code(handle, code, verifier)
    except PreSendError as e:
        return HTMLResponse(f"<h3>Not connected.</h3><p>{str(e)[:300]}</p>", status_code=400)
    executor.assign_publisher(aid, "x_api")
    publishing.set_route(aid, channel_id=str((who or {}).get("user_id") or "") or None, method="public_direct")
    db.execute("UPDATE desk_accounts SET verified = 1 WHERE id = ?", aid)
    db.log("Steven", f"Connected X @{handle}")
    return HTMLResponse(f"<h3>Connected X @{handle}.</h3><p>You can close this tab.</p>")


@app.get("/desk/media/{token}.mp4")
def desk_media(token: str):
    """The approved export, for providers that fetch media by URL. The signed token is the key: it expires and is bound to the
    exact file's SHA-256, so a changed or fixture file is never served."""
    from .desk import media_url
    path = media_url.resolve(token)
    if not path:
        raise HTTPException(404, "This link has expired")
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"})


@app.get("/sample/{token}")
def private_sample(token: str):
    from .agents.pitch import sample
    s = sample.find(token)
    if not s:
        raise HTTPException(404, "This link has expired")
    return FileResponse(s["path"], media_type="video/mp4", headers={"Cache-Control": "private, no-store",
                                                                    "X-Robots-Tag": "noindex"})


@app.get("/login")
def login_page():
    return FileResponse(STATIC / "login.html")


LOGIN_TRIES, LOGIN_WINDOW = 5, 5 * 60   # wrong passwords allowed from one address, and how long they count (seconds)
_login_fails: dict[str, list[float]] = {}


@app.post("/login")
def login(request: Request, password: str = Form("")):
    # Slow down password guessing: after 5 wrong tries, that address waits until they're 5 minutes old.
    who, now = (request.client.host if request.client else "?"), time.time()
    recent = [t for t in _login_fails.get(who, []) if now - t < LOGIN_WINDOW]
    if len(recent) >= LOGIN_TRIES:
        return Response("Too many wrong passwords. Wait 5 minutes and try again.", status_code=429,
                        media_type="text/plain", headers={"Retry-After": str(LOGIN_WINDOW)})
    if not PASSWORD or not hmac.compare_digest(password.encode(), PASSWORD.encode()):
        if len(_login_fails) > 1000:   # never let a flood of addresses grow this without limit
            _login_fails.clear()
        _login_fails[who] = recent + [now]
        return RedirectResponse("/login?wrong=1", status_code=303)
    _login_fails.pop(who, None)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(SESSION_COOKIE, _session_token(), max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax")
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/")
def index():
    # no-cache: the browser checks for a newer page each time, so updates show up without Ctrl+F5
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/settings")
def settings_page():
    return FileResponse(STATIC / "settings.html", headers={"Cache-Control": "no-cache"})


@app.get("/offer")
def offer_page():
    from . import offer
    from .agents.pitch.agent import settings as pitch_settings
    return Response(offer.page(pitch_settings()), media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/hq-bar.js")
def hq_bar():
    return FileResponse(STATIC / "hq-bar.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/setup-card.js")
def setup_card():
    return FileResponse(STATIC / "setup-card.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/hq-tabs.js")
def hq_tabs():
    return FileResponse(STATIC / "hq-tabs.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/money-bar.js")
def money_bar():
    return FileResponse(STATIC / "money-bar.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/town-kit.js")
def town_kit():
    return FileResponse(STATIC / "town-kit.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/world.js")
def world():
    return FileResponse(STATIC / "world.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/football-town.js")
def football_town():
    return FileResponse(STATIC / "football-town.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


VENDOR = STATIC / "vendor"
VENDOR_FILES = {"lucide.min.js", "motion.min.js", "uPlot.iife.min.js", "uPlot.min.css", "pixi.min.js"}


@app.get("/vendor/{name}")
def vendor(name: str):
    """Third-party browser libraries shipped with HQ (Lucide, Motion, uPlot, PixiJS), so nothing loads from the internet."""
    if name not in VENDOR_FILES:
        raise HTTPException(404, "No such file")
    return FileResponse(VENDOR / name, media_type="text/css" if name.endswith(".css") else "text/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/hq-polish.js")
def hq_polish():
    return FileResponse(STATIC / "hq-polish.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/football-panel.js")
def football_panel():
    return FileResponse(STATIC / "football-panel.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


class PauseIn(BaseModel):
    paused: bool


@app.get("/api/pause")
def pause_status():
    """Paused or not, and how long since the agents' background loop last went round (None = not started yet)."""
    from .agents.chad.publish import paused
    from .worker import seconds_since_last_round
    ago = seconds_since_last_round()
    return {"paused": paused(), "worker_seconds_ago": None if ago is None else round(ago)}


@app.post("/api/pause")
def pause(body: PauseIn):
    """Pause All: stops every agent and all posting until Resume. The Boss still chats."""
    from .agents.chad.publish import paused
    settings.save({"HQ_PAUSED": "true" if body.paused else "false"})
    db.log("Steven", "Paused HQ: no agent works and nothing posts" if body.paused else "Resumed HQ")
    return {"paused": paused()}


@app.get("/api/state")
def state():
    from .agents.chad.publish import paused
    running = {r["agent"]: r["instructions"] for r in db.rows("SELECT agent, instructions FROM tasks WHERE status = 'running'")}
    try:
        act = activity.by_name()   # why an idle agent is idle; never lets a failed look break the dashboard
    except Exception:
        act = {}
    return {
        "has_llm": HAS_LLM,
        "paused": paused(),
        "spend": ledger.summary(),
        "money": money.summary(),
        "campaigns": campaigns.summary(),
        "scout_inbox": discovery.inbox(),
        "creator_picks": creators.pending(),
        "allowed_creators": creators.allowed(),
        "approvals": [{**a, "village": village_of(a["agent"])} for a in approvals.pending()],
        "football": football.state(),
        "etsy": etsy.state(),
        "tally": _tally_summary(),
        "gate": _gate_summary(),
        "ideas": _ideas_summary(),
        "leads": db.rows("SELECT id, name, platform, handle, contact, status, followups, followup_at, score, score_why "
                         "FROM leads WHERE score IS NULL OR score >= 4 ORDER BY score IS NULL, score DESC, id DESC LIMIT 50"),
        "agents": [{"name": "Boss", "role": "Directs the team and reports to you.", "doing": None, "village": "business"}] +
                  [{"name": a.name, "role": a.role, "doing": running.get(a.name), "village": a.village,
                    "state": act.get(a.name, {}).get("state"), "why": act.get(a.name, {}).get("why"),
                    "unlock": act.get(a.name, {}).get("unlock")}
                   for a in agents.AGENTS.values()],
        "counts": {r["status"]: r["n"] for r in db.rows("SELECT status, COUNT(*) n FROM clips GROUP BY status")},
        "pending": _pending_clips(),
        "clips": _library(),
        "tasks": db.rows("SELECT * FROM tasks ORDER BY id DESC LIMIT 20"),
        "posts": db.rows("SELECT * FROM posts ORDER BY id DESC LIMIT 20"),
        "activity": db.rows("SELECT * FROM activity ORDER BY id DESC LIMIT 40"),
        "chat": [m for m in boss.history(boss.current_conversation())
                 if not boss.is_recap(m) and isinstance(m["content"], list) and any(b.get("type") == "text" for b in m["content"])
                 and not any(b.get("type") == "tool_result" for b in m["content"])],
    }


@app.post("/api/chat")
def chat(body: ChatIn):
    try:
        return {"reply": boss.chat(body.text)}
    except Exception as e:  # show the problem in the chat instead of failing silently
        return {"reply": f"Something went wrong talking to Claude: {e}"}


@app.post("/api/conversation/new")
def new_conversation():
    return {"conversation": boss.new_conversation()}


@app.post("/api/tasks")
def add_task(body: TaskIn):
    if not agents.get(body.agent):
        raise HTTPException(404, f"No agent called {body.agent}")
    return {"task_id": db.create_task(body.agent, body.instructions, body.params, created_by="Steven")}


class SubmissionIn(BaseModel):
    views: int | None = None
    earned_usd: float | None = None
    status: str | None = None


@app.post("/api/campaigns/{campaign_id}/{decision}")
def decide_campaign(campaign_id: int, decision: str):
    if decision not in ("join", "skip"):
        raise HTTPException(400, "decision must be join or skip")
    try:
        return {"message": campaigns.decide(campaign_id, decision)}
    except ValueError as e:
        raise HTTPException(404, str(e))


class MoneyIn(BaseModel):
    kind: str
    amount_usd: float
    note: str = ""
    day: str | None = None


@app.post("/api/money")
def add_money(body: MoneyIn, request: Request):
    _from_hq_page(request)
    try:
        entry_id = money.add(body.kind, body.amount_usd, body.note, body.day)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": entry_id, "money": money.summary()}


@app.get("/api/money/daily")
def money_daily(days: int = 30):
    return money.daily(days)


@app.delete("/api/money/{entry_id}")
def delete_money(entry_id: int, request: Request):
    _from_hq_page(request)
    try:
        money.delete(entry_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"money": money.summary()}


class InboxIn(BaseModel):
    text: str


@app.post("/api/scout/inbox")
def scout_inbox(body: InboxIn):
    # One service for every way in: the Campaign Desk job is created (or reopened) here, then Scout rates the campaign.
    if not body.text.strip():
        raise HTTPException(400, "Paste a campaign link or its rules first")
    job = desk_api.submit(body.text, origin="dashboard")
    n = 0 if desk_api.intake.is_bookmark_only(body.text.strip()) else discovery.add_to_inbox(body.text)
    if n:
        db.create_task("Scout", "Rate what was pasted into the inbox.", {"discover": True}, created_by="Steven")
    return {**job, "message": job["message"] + (" Scout is rating it too." if n else "")}


class PermitIn(BaseModel):
    how: str


class AddCreatorIn(BaseModel):
    login: str
    how: str


@app.post("/api/creators/add")
def add_creator(body: AddCreatorIn):
    try:
        return {"message": creators.add_allowed(body.login, body.how)}
    except ValueError as e:
        raise HTTPException(400, str(e))


class RemoveCreatorIn(BaseModel):
    login: str


@app.post("/api/creators/remove")
def remove_creator(body: RemoveCreatorIn):
    try:
        return {"message": creators.remove_allowed(body.login)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/creators/{pick_id}/skip")
def skip_creator(pick_id: int):
    try:
        return {"message": creators.skip(pick_id)}
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.post("/api/creators/{pick_id}/permit")
def permit_creator(pick_id: int, body: PermitIn):
    try:
        return {"message": creators.permit(pick_id, body.how)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/campaigns/{campaign_id}/submissions")
def campaign_submissions(campaign_id: int):
    return db.rows("SELECT * FROM submissions WHERE campaign_id = ? ORDER BY id DESC", campaign_id)


@app.post("/api/submissions/{submission_id}")
def update_submission(submission_id: int, body: SubmissionIn):
    try:
        campaigns.record(submission_id, body.views, body.earned_usd, body.status)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/tally/report")
def tally_report():
    return {"task_id": db.create_task("Tally", "Count views and send the daily view report now.", {"report": True}, created_by="Steven")}


@app.post("/api/pitch/recheck")
def pitch_recheck():
    db.create_task("Pitch", "Look for emails for pitches waiting for approval that have none.", {"recheck": True}, created_by="Steven")
    return {"message": "Pitch is looking for emails now. Cards update when it finds one."}


@app.post("/api/approvals/{approval_id}/{decision}")
def decide_approval(approval_id: int, decision: str):
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "decision must be approve or reject")
    try:
        return {"message": approvals.decide(approval_id, decision)}
    except ValueError as e:
        raise HTTPException(404, str(e))


class LeadIn(BaseModel):
    status: str


@app.post("/api/leads/{lead_id}")
def update_lead(lead_id: int, body: LeadIn):
    from .agents.pitch.agent import STATUSES, set_status
    if body.status not in STATUSES:
        raise HTTPException(400, f"status must be one of {', '.join(STATUSES)}")
    try:
        set_status(lead_id, body.status)
    except KeyError:
        raise HTTPException(404, f"No lead #{lead_id}")
    return {"ok": True}


class YesIn(BaseModel):
    how: str = ""


@app.post("/api/leads/{lead_id}/yes")
def lead_said_yes(lead_id: int, body: YesIn):
    from .agents.pitch.agent import they_said_yes
    try:
        return {"ok": True, "message": they_said_yes(lead_id, body.how)}
    except KeyError:
        raise HTTPException(404, f"No lead #{lead_id}")
    except ValueError as e:
        raise HTTPException(400, str(e))


class HookPick(BaseModel):
    label: str


@app.post("/api/clips/reject-flagged")
def reject_flagged_clips(request: Request):
    """The "Reject all flagged" button: rejects only waiting clips that have a written problem."""
    _from_hq_page(request)
    from . import review
    return review.reject_flagged()


@app.post("/api/clips/{clip_id}/hook")
def pick_hook(clip_id: int, body: HookPick):
    """Hook Lab: Steven taps opening line A, B or C on the approval card."""
    from . import hooks
    try:
        return hooks.choose(clip_id, body.label)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/clips/{clip_id}/retry")
def retry_clip(clip_id: int):
    from .agents.chad.publish import retry
    try:
        return {"message": retry(clip_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/clips/{clip_id}/{decision}")
def decide(clip_id: int, decision: str):
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "decision must be approve or reject")
    status = "approved" if decision == "approve" else "rejected"
    db.set_clip_status(clip_id, status)
    db.log("Steven", f"Clip #{clip_id} {status}")
    return {"clip_id": clip_id, "status": status}


@app.patch("/api/clips/{clip_id}")
def edit_clip(clip_id: int, body: ClipEdit):
    if body.title is not None:
        db.execute("UPDATE clips SET title = ? WHERE id = ?", body.title, clip_id)
    if body.caption is not None:
        db.execute("UPDATE clips SET caption = ? WHERE id = ?", body.caption, clip_id)
    return {"ok": True}


@app.get("/api/settings")
def get_settings():
    return settings.describe()


@app.post("/api/settings")
def save_settings(body: SettingsIn, request: Request):
    _from_hq_page(request)
    try:
        changed = settings.save(body.values) + settings.save_pitch(body.pitch)
        if body.new_account:
            settings.add_postiz_account(body.new_account.get("name", ""), body.new_account.get("integration_id", ""),
                                        body.new_account.get("label", ""), body.new_account.get("provider", "tiktok"))
        for name, enabled in body.accounts.items():
            settings.set_account_enabled(name, enabled)
        for name, edits in body.account_edits.items():
            for key, value in edits.items():
                settings.set_account_field(name, key, value)
    except (ValueError, KeyError) as e:
        raise HTTPException(400, str(e))
    touched = list({*body.accounts, *body.account_edits, *([body.new_account["name"]] if body.new_account else [])})
    if changed or touched:
        db.log("Steven", "Changed settings: " + ", ".join(changed + [f"{n} account" for n in touched]))
    return {"changed": changed}


@app.post("/api/test/{name}")
def test_connection(name: str, body: TestIn, request: Request):
    """One harmless call to a service (the Test buttons). Typed-but-unsaved keys are tested as typed."""
    _from_hq_page(request)
    return connections.run(name, body.values)


class TikTokIn(BaseModel):
    answer: str


@app.get("/api/tiktok/login")
def tiktok_login(request: Request):
    _from_hq_page(request)
    try:
        return {"url": tiktok_auth.authorize_url()}
    except tiktok_auth.TikTokError as e:
        raise HTTPException(400, str(e))


@app.post("/api/tiktok/connect")
def tiktok_connect(body: TikTokIn, request: Request):
    _from_hq_page(request)
    try:
        message = tiktok_auth.connect(body.answer)
    except tiktok_auth.TikTokError as e:
        raise HTTPException(400, str(e))
    db.log("Steven", "Connected TikTok")
    return {"message": message, **tiktok_auth.status()}


@app.post("/api/tiktok/disconnect")
def tiktok_disconnect(request: Request):
    _from_hq_page(request)
    tiktok_auth.disconnect()
    db.log("Steven", "Disconnected TikTok")
    return tiktok_auth.status()


class InstagramIn(BaseModel):
    token: str
    handle: str | None = None       # connect exactly this roster handle (several accounts can be connected side by side)
    ig_user_id: str | None = None   # for the Instagram Login route


@app.post("/api/instagram/connect")
def instagram_connect(body: InstagramIn, request: Request):
    _from_hq_page(request)
    try:
        result = instagram_auth.connect(body.token, body.handle, body.ig_user_id)
    except instagram_auth.InstagramError as e:
        raise HTTPException(400, str(e))
    if isinstance(result, dict):    # per-handle: record the verified identity and the publisher in the Campaign Desk
        from .desk import executor, publishing
        row = db.rows("SELECT id FROM desk_accounts WHERE platform = 'instagram' AND LOWER(handle) = LOWER(?)", result["handle"])
        if not row:
            raise HTTPException(400, f"@{result['handle']} is not in the roster. Import the roster first.")
        executor.assign_publisher(row[0]["id"], "instagram_graph")
        publishing.set_route(row[0]["id"], channel_id=result["ig_user_id"], method="public_direct")
        db.execute("UPDATE desk_accounts SET verified = 1 WHERE id = ?", row[0]["id"])
        db.log("Steven", f"Connected Instagram @{result['handle']}")
        return {"message": f"Instagram @{result['handle']} connected via {result['route']}.", **instagram_auth.status()}
    db.log("Steven", "Connected Instagram")
    return {"message": result, **instagram_auth.status()}


@app.post("/api/instagram/disconnect")
def instagram_disconnect(request: Request):
    _from_hq_page(request)
    instagram_auth.disconnect()
    db.log("Steven", "Disconnected Instagram")
    return instagram_auth.status()


class YouTubeIn(BaseModel):
    account: str
    text: str = ""


@app.get("/api/activity")
def agent_activity():
    """Every agent: working, waiting (and why, and what unlocks it) or ready, with its rounds in the last 7 days."""
    return activity.report()


@app.get("/api/youtube")
def youtube_status(request: Request):
    _from_hq_page(request)
    return youtube_auth.status()


@app.post("/api/youtube/client")
def youtube_client(body: YouTubeIn, request: Request):
    _from_hq_page(request)
    try:
        return {"message": youtube_auth.save_client(body.account, body.text), "accounts": youtube_auth.status()}
    except youtube_auth.YouTubeError as e:
        raise HTTPException(400, str(e))


@app.post("/api/youtube/sign-in")
def youtube_sign_in(body: YouTubeIn, request: Request):
    _from_hq_page(request)
    try:
        return {"url": youtube_auth.start_sign_in(body.account), "accounts": youtube_auth.status()}
    except youtube_auth.YouTubeError as e:
        raise HTTPException(400, str(e))


@app.post("/api/youtube/connect")
def youtube_connect(body: YouTubeIn, request: Request):
    _from_hq_page(request)
    try:
        return {"message": youtube_auth.finish_sign_in(body.account, body.text), "accounts": youtube_auth.status()}
    except youtube_auth.YouTubeError as e:
        raise HTTPException(400, str(e))


@app.post("/api/youtube/disconnect")
def youtube_disconnect(body: YouTubeIn, request: Request):
    _from_hq_page(request)
    try:
        youtube_auth.disconnect(body.account)
    except youtube_auth.YouTubeError as e:
        raise HTTPException(400, str(e))
    db.log("Steven", f"Disconnected YouTube account {body.account}")
    return {"accounts": youtube_auth.status()}


@app.get("/api/setup")
def setup_status():
    setup_check.refresh_in_background()
    return setup_check.summary()


@app.post("/api/setup/check")
def setup_check_now(request: Request):
    _from_hq_page(request)
    connections.run_all()
    return setup_check.summary()


@app.post("/api/try-chad")
def try_chad(request: Request, video: UploadFile = File(...)):
    """Upload a video you made and have Chad clip it, to watch the whole chain work (it's your own content)."""
    _from_hq_page(request)
    name = Path(video.filename or "video.mp4").name
    if Path(name).suffix.lower() not in (".mp4", ".mov", ".mkv", ".webm", ".m4v"):
        raise HTTPException(400, "Pick a video file (mp4, mov, mkv or webm).")
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)
    dest = SOURCES_DIR / f"try-{db.now().replace(':', '')[:15]}-{safe}"
    with dest.open("wb") as out:
        while chunk := video.file.read(1024 * 1024):
            out.write(chunk)
    task_id = db.create_task("Chad", f"Clip {name} (your own video, to try HQ out)",
                             {"file": str(dest), "creator": "You"}, created_by="Steven")
    return {"task_id": task_id}


# ---- Warrior Village (football) ----------------------------------------------------------------------

class FootballItemIn(BaseModel):
    item: str
    done: bool = True
    opponent: str | None = None


class FootballReportIn(BaseModel):
    opponent: str | None = None
    kind: str = "scouting"   # or "birds" for just Birds and Rabbits


class TextIn(BaseModel):
    text: str


class PauseIn(BaseModel):
    paused: bool


def _football_file(file_id: int) -> str:
    rows = db.rows("SELECT name FROM football_files WHERE id = ?", file_id)
    if not rows:
        raise HTTPException(404, f"No football file #{file_id}")
    return rows[0]["name"]


@app.post("/api/football/upload")
def football_upload(request: Request, file: UploadFile = File(...)):
    _from_hq_page(request)
    from .football import files
    try:
        result = files.save_upload(file.filename, file.file)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if result["kind"] == "sheet":
        for name in files.scan():
            db.create_task("Ref", f"Check {name}", {"file": name}, created_by="Steven")
    return result


@app.post("/api/football/files/{file_id}/check")
def football_check(file_id: int, request: Request):
    _from_hq_page(request)
    name = _football_file(file_id)
    db.execute("UPDATE football_files SET status = 'new' WHERE id = ?", file_id)
    return {"task_id": db.create_task("Ref", f"Check {name}", {"file": name}, created_by="Steven")}


@app.post("/api/football/files/{file_id}/report")
def football_report(file_id: int, body: FootballReportIn, request: Request):
    _from_hq_page(request)
    name = _football_file(file_id)
    birds = body.kind == "birds"
    params = {"file": name, **({"opponent": body.opponent.strip()} if body.opponent and body.opponent.strip() else {}),
              **({"kind": "birds"} if birds else {})}
    return {"task_id": db.create_task("Tells", f"{'Birds and Rabbits' if birds else 'Scouting report'} from {name}", params,
                                      created_by="Steven")}


@app.post("/api/football/checklist")
def football_checklist(body: FootballItemIn, request: Request):
    _from_hq_page(request)
    from .football import season
    try:
        return {"message": season.mark(body.item, body.done, body.opponent)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/football/print/now")
def football_print_now(request: Request):
    _from_hq_page(request)
    return {"task_id": db.create_task("Clock", "Print now", {"print": True}, created_by="Steven")}


@app.post("/api/football/print/folders")
def football_print_folders(request: Request):
    _from_hq_page(request)
    from .football import printing
    made = printing.ensure_folders()
    return {"message": ("Made folders for " + ", ".join(made) + ".") if made else "Every opponent already has a folder.",
            "print": printing.state()}


@app.post("/api/football/tagsheet")
def football_tagsheet(request: Request, file: UploadFile = File(...)):
    _from_hq_page(request)
    from .football import tagsheet
    data = file.file.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(400, "That file is over 5 MB.")
    try:
        info = tagsheet.save(Path(file.filename or "tags.xlsx").name, data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.log("Steven", f"Loaded the football tag sheet ({info['name']})")
    return {"message": f"Tag sheet loaded ({info['words']} words). Captain and Ref use it from now on.", "tagsheet": info}


@app.post("/api/football/tagsheet/clear")
def football_tagsheet_clear(request: Request):
    _from_hq_page(request)
    from .football import tagsheet
    tagsheet.clear()
    return {"message": "Tag sheet removed."}


@app.post("/api/football/depth/upload")
def football_depth_upload(request: Request, file: UploadFile = File(...), opponent: str | None = Form(None)):
    _from_hq_page(request)
    from .football import depth
    data = file.file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(400, "That file is over 10 MB.")
    try:
        info = depth.save_upload(Path(file.filename or "depth.xlsx").name, data, opponent or None)
    except depth.DepthError as e:
        raise HTTPException(400, str(e))
    db.log("Steven", f"Uploaded the {info['opponent']} depth chart and stats")
    return {"message": f"Saved the {info['opponent']} depth chart ({info['players']} offensive players).", **info}


@app.post("/api/football/depth/build")
def football_depth_build(request: Request, opponent: str | None = None, fetch: bool = False):
    _from_hq_page(request)
    return {"task_id": db.create_task("Depth", "Personnel sheet" + (f": {opponent}" if opponent else ""),
                                      {**({"opponent": opponent} if opponent else {}), **({"fetch": True} if fetch else {})},
                                      created_by="Steven")}


@app.post("/api/football/print/extras")
def football_print_extras(request: Request, file: UploadFile = File(...)):
    _from_hq_page(request)
    from .football import printing
    data = file.file.read(15 * 1024 * 1024 + 1)
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(400, "That file is over 15 MB.")
    try:
        name = printing.save_extra(file.filename or "sheet.pdf", data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"message": f"{name} will print every Thursday with the opponent folder.", "print": printing.state()}


@app.post("/api/football/print/extras/{name}/remove")
def football_print_extras_remove(name: str, request: Request):
    _from_hq_page(request)
    from .football import printing
    if not printing.remove_extra(name):
        raise HTTPException(404, "That sheet isn't on the list.")
    return {"message": f"{name} removed from the Thursday print.", "print": printing.state()}


@app.post("/api/football/print/pause")
def football_print_pause(body: PauseIn, request: Request):
    _from_hq_page(request)
    from .football import printing
    return {"message": printing.set_paused(body.paused), "print": printing.state()}


@app.post("/api/football/note")
def football_note(body: TextIn, request: Request):
    _from_hq_page(request)
    from .agents.football.scribe import note
    text = body.text.strip()
    return {"message": note(text if football.notebook.is_nb(text) else "NB: " + text, source="dashboard")}


@app.get("/api/football/notebook")
def football_notebook():
    return [{"id": n["id"], "tab": n["tab"], "text": football.notebook.shown(n)} for n in football.notebook.notes()]


@app.get("/api/football/notebook.md")
def football_notebook_md():
    return Response(football.notebook.export_markdown(), media_type="text/markdown",
                    headers={"Content-Disposition": 'attachment; filename="Coaching Notebook.md"'})


@app.get("/api/football/rulebook")
def football_rulebook():
    return {"loaded": football.rulebook.loaded(), "text": football.rulebook.text() if football.rulebook.loaded() else ""}


@app.post("/api/football/rulebook")
def football_rulebook_save(body: TextIn, request: Request):
    _from_hq_page(request)
    try:
        football.rulebook.save(body.text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.log("Steven", "Updated the football rulebook")
    return {"message": "Rulebook saved."}


@app.get("/api/football/outbox/{name}")
def football_outbox_file(name: str):
    path = (FOOTBALL_OUTBOX / Path(name).name).resolve()
    if path.parent != FOOTBALL_OUTBOX.resolve() or not path.is_file():
        raise HTTPException(404, "Not in the football Outbox")
    inline = path.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg", ".txt")   # these open in the browser instead of downloading
    return FileResponse(path, filename=path.name, content_disposition_type="inline" if inline else "attachment")


@app.get("/api/approvals/{approval_id}/file")
def approval_file(approval_id: int):
    """Opens the draft file behind an approval (a scouting PDF, a personnel sheet, a shirt preview) so you can look
    before you say yes."""
    rows = [a for a in approvals.pending() if a["id"] == approval_id]
    draft = (rows[0]["payload"].get("draft") if rows else None)
    path = Path(draft).resolve() if draft else None
    from .etsy.work import DESIGNS_DIR
    allowed = path and (path.parent == (FOOTBALL_DATA / "drafts").resolve() or path.parent.parent == DESIGNS_DIR.resolve())
    if not allowed or not path.is_file():
        raise HTTPException(404, "There's no draft file to preview for that.")
    inline = path.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg", ".txt")
    return FileResponse(path, filename=path.name, content_disposition_type="inline" if inline else "attachment")


@app.post("/api/football/outbox/{name}/print")
def football_outbox_print(name: str, request: Request):
    _from_hq_page(request)
    path = (FOOTBALL_OUTBOX / Path(name).name).resolve()
    if path.parent != FOOTBALL_OUTBOX.resolve() or not path.is_file():
        raise HTTPException(404, "Not in the football Outbox")
    return {"message": f"Printing {path.name}…",
            "task_id": db.create_task("Clock", f"Print {path.name}", {"print_file": path.name}, created_by="Steven")}


@app.post("/api/football/outbox/{name}/delete")
def football_outbox_delete(name: str, request: Request):
    _from_hq_page(request)
    path = (FOOTBALL_OUTBOX / Path(name).name).resolve()
    if path.parent != FOOTBALL_OUTBOX.resolve() or not path.is_file():
        raise HTTPException(404, "Not in the football Outbox")
    path.unlink()
    db.log("Steven", f"Deleted {path.name} from the football Outbox")
    return {"message": f"Deleted {path.name}."}


@app.get("/api/update")
def update_status(refresh: bool = False):
    return update.check(force=refresh)


@app.post("/api/update")
def install_update(request: Request):
    _from_hq_page(request)
    if not update.update():
        status = update.check(force=True)
        return {"updated": False, "message": status["error"] or "HQ is already up to date."}
    db.log("Steven", "Updated HQ to the newest version")
    update.restart()
    return {"updated": True, "message": "Updated. HQ is restarting."}


@app.post("/api/restart")
def restart(request: Request):
    _from_hq_page(request)
    update.restart()
    return {"restarting": True}
