"""One front door for campaign intake: dashboard, chat and the Scout inbox all call submit().

Same input again reopens the job. Changed instructions at the same link make a dated revision and flag edits for review.
Clipping.net links are saved as bookmarks and never fetched (its terms prohibit automated access).
"""

import re
from pathlib import Path
from urllib.parse import urlparse

from .. import db
from . import brief as briefmod
from . import store

BOOKMARK_ONLY = ("clipping.net",)
VIDEO = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".flac"}
IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".svg"}
_URL = re.compile(r"https?://[^\s<>\"')\]]+")


def host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def is_bookmark_only(url: str) -> bool:
    h = host(url)
    return any(h == b or h.endswith("." + b) for b in BOOKMARK_ONLY)


def url_key(url: str) -> str:
    p = urlparse(url)
    return f"{host(url)}{p.path.rstrip('/')}".lower()


def bounty_url(text: str) -> str | None:
    """The bounty's own link: a URL that leads the paste, or one labelled link/url/bounty/campaign. Source-file links in the
    body are not the bounty, so two campaigns that share a footage link never merge."""
    m = re.match(r"\s*(https?://[^\s<>\"')\]]+)", text or "")
    if not m:
        m = re.search(r"(?im)^\s*(?:bounty|campaign|brief)?\s*(?:link|url)\s*[:\-]\s*(https?://[^\s<>\"')\]]+)", text or "")
    return m.group(1).rstrip(".,;") if m else None


def normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _kind(path: Path) -> str:
    ext = path.suffix.lower()
    return "music" if ext in AUDIO else "image" if ext in IMAGE else "source"


def _add_assets(job_id: int, files: list[str]) -> list[dict]:
    out = []
    for f in files or []:
        p = Path(f).expanduser()
        if not p.is_file():
            continue
        sha = store.sha256_file(p)
        existing = store.one("SELECT * FROM desk_assets WHERE job_id = ? AND sha256 = ?", job_id, sha)
        if existing:
            out.append(existing)
            continue
        db.execute("INSERT INTO desk_assets (job_id, path, name, sha256, kind, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                   job_id, str(p.resolve()), p.name, sha, _kind(p), db.now())
        out.append(store.one("SELECT * FROM desk_assets WHERE job_id = ? AND sha256 = ?", job_id, sha))
    return out


def _fingerprint(text: str, files: list[str]) -> str:
    shas = sorted(store.sha256_file(Path(f).expanduser()) for f in files or [] if Path(f).expanduser().is_file())
    return store.sha256_text(normalise(text) + "|" + ",".join(shas))


def _result(job_id: int, **extra) -> dict:
    j = store.job(job_id)
    return {"job_id": job_id, "stage": j["stage"], "status": status_text(j), "hold_reason": j["hold_reason"],
            "rev": j["rev"], "needs": j["needs"], **extra}


def status_text(j: dict) -> str:
    if j["stage"] == "held":
        return f"Held: {j['hold_reason']}"
    if j["needs"]:
        return "Needs you: " + j["needs"][0]["text"]
    return {"intake": "Reading the brief", "rights": "Checking rights", "find": "Finding moments", "render": "Editing",
            "review": "In review", "deliver": "Packaging", "posted": "Posted, waiting to submit",
            "done": "Done"}.get(j["stage"], j["stage"])


def submit(text: str = "", files: list[str] | None = None, origin: str = "dashboard", title: str | None = None) -> dict:
    """Create or reopen a job. Returns {job_id, stage, status, rev, created, reopened, revised, needs, message}."""
    text = (text or "").strip()
    files = [f for f in (files or []) if f]
    if not text and not files:
        raise ValueError("Paste a campaign link, the company's instructions, or choose a file first.")
    urls = list(dict.fromkeys(u.rstrip(".,;") for u in _URL.findall(text)))
    sha = _fingerprint(text, files)
    store_urls = [u for u in urls if not is_bookmark_only(u)]

    # 1. identical input: reopen
    hit = store.one("SELECT job_id, rev FROM desk_revisions WHERE text_sha = ? ORDER BY rev DESC LIMIT 1", sha)
    if hit:
        j = store.job(hit["job_id"])
        if j["rev"] == hit["rev"]:
            _add_assets(j["id"], files)
            return _result(j["id"], created=False, reopened=True, revised=False,
                           message=f"Already have this one: reopened job #{j['id']}.")
    # 2. same bounty link, different instructions: new dated revision on that job
    link = bounty_url(text)
    key = url_key(link) if link else None
    existing = store.one("SELECT * FROM desk_jobs WHERE url_key = ?", key) if key else None
    parsed = briefmod.extract(text, store_urls)
    if existing is None and hit:      # an old text came back at a job with no link: revise that job
        existing = store.job(hit["job_id"])
    if existing:
        j = store.job(existing["id"])
        prev = store.revision(j["id"])
        rev = j["rev"] + 1
        changes = briefmod.diff(prev["brief"] if prev else None, parsed)
        db.execute("INSERT INTO desk_revisions (job_id, rev, raw_text, text_sha, brief, changes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   j["id"], rev, text, sha, _dump(parsed), _dump(changes), db.now())
        store.touch(j["id"], rev=rev, deadline_at=briefmod.value(parsed, "deadline"))
        _add_assets(j["id"], files)
        flagged = _flag_edits_for_review(j["id"], rev, changes)
        db.log("Scout", f"Brief changed for job #{j['id']} (revision {rev}); {flagged} edit(s) flagged for review")
        from . import pipeline
        pipeline.after_intake(j["id"], revised=True)
        return _result(j["id"], created=False, reopened=False, revised=True, changes=changes, flagged=flagged,
                       message=f"The instructions changed. Saved as revision {rev}; {flagged} existing edit(s) need review again.")
    # 3. new job
    name = briefmod.value(parsed, "campaign") or title or link or "Campaign"
    bounty = briefmod.value(parsed, "bounty")
    ts = db.now()
    job_id = db.execute(
        "INSERT INTO desk_jobs (fingerprint, url_key, origin, title, campaign, bounty, url, deadline_at, rev, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)", sha, key, origin, str(name)[:120], briefmod.value(parsed, "campaign"), bounty,
        link, briefmod.value(parsed, "deadline"), ts, ts)
    db.execute("INSERT INTO desk_revisions (job_id, rev, raw_text, text_sha, brief, changes, created_at) VALUES (?, 1, ?, ?, ?, '[]', ?)",
               job_id, text, sha, _dump(parsed), ts)
    _add_assets(job_id, files)
    db.log("Scout", f"New campaign job #{job_id}: {name}")
    from . import pipeline
    pipeline.after_intake(job_id, revised=False)
    return _result(job_id, created=True, reopened=False, revised=False, message=f"Started job #{job_id}: {name}.")


def _dump(v) -> str:
    import json
    return json.dumps(v)


def _flag_edits_for_review(job_id: int, rev: int, changes: list[dict]) -> int:
    """Edits made under an older brief can't ship unchanged: void their approval and mark them stale."""
    rows = db.rows("SELECT id FROM desk_renders WHERE job_id = ? AND brief_rev < ? AND status != 'stale'", job_id, rev)
    for r in rows:
        db.execute("UPDATE desk_renders SET status = 'stale', approved_sha = NULL, approved_rev = NULL, updated_at = ? WHERE id = ?",
                   db.now(), r["id"])
    return len(rows)
