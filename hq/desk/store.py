"""Tables and small helpers shared by every Campaign Desk module. Times are UTC ISO strings (db.now())."""

import hashlib
import json
from pathlib import Path

from .. import db
from ..config import DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS desk_jobs (
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,            -- same input again reopens this job
    url_key TEXT,                                -- normalised link: a changed brief at the same link is a new revision
    origin TEXT NOT NULL DEFAULT 'dashboard',    -- dashboard, chat, api
    title TEXT,
    campaign TEXT,
    bounty TEXT,
    campaign_id INTEGER,                         -- link to the older campaigns table once joined
    stage TEXT NOT NULL DEFAULT 'intake',        -- intake, needs_brief, rights, find, render, review, deliver, posted, done, held
    hold_reason TEXT,                            -- why work is held (only this job stops)
    needs TEXT NOT NULL DEFAULT '[]',            -- JSON list of what Steven must do: [{id, kind, text, link, path}]
    handle TEXT,                                 -- chosen account handle
    url TEXT,                                    -- the bounty link (a bookmark for Clipping.net, never fetched)
    membership TEXT NOT NULL DEFAULT 'unknown',  -- unknown, joined, not_joined: Steven confirms on the platform
    priority_note TEXT,
    deadline_at TEXT,
    rev INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desk_revisions (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL,
    rev INTEGER NOT NULL,
    raw_text TEXT NOT NULL,
    text_sha TEXT NOT NULL,
    brief TEXT NOT NULL,                         -- JSON, see brief.py
    changes TEXT NOT NULL DEFAULT '[]',          -- JSON: fields that differ from the previous revision
    created_at TEXT NOT NULL,
    UNIQUE (job_id, rev)
);
CREATE TABLE IF NOT EXISTS desk_assets (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'source',         -- source, music, logo, image
    rights TEXT NOT NULL DEFAULT 'unknown',      -- cleared, unknown, denied
    rights_evidence TEXT,                        -- the brief wording or note that grants (or denies) it
    ranges TEXT NOT NULL DEFAULT '[]',           -- JSON [[start_s, end_s], ...] the brief allows; empty = whole file
    created_at TEXT NOT NULL,
    UNIQUE (job_id, sha256)
);
CREATE TABLE IF NOT EXISTS desk_accounts (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,                      -- tiktok, instagram, youtube
    handle TEXT NOT NULL,
    audience TEXT,                               -- e.g. US, 18+
    followers INTEGER,
    verified INTEGER NOT NULL DEFAULT 0,         -- ownership verified on the platform (Steven confirms)
    linked_clipping INTEGER NOT NULL DEFAULT 0,  -- linked on Clipping.net
    notes TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (platform, handle)
);
CREATE TABLE IF NOT EXISTS desk_account_status (
    account_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    status TEXT NOT NULL,                        -- campaign_approval: pending, approved, denied; set by Steven
    PRIMARY KEY (account_id, job_id)
);
CREATE TABLE IF NOT EXISTS desk_candidates (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL,
    rev INTEGER NOT NULL,
    asset_id INTEGER NOT NULL,
    start_s REAL NOT NULL,
    end_s REAL NOT NULL,
    hook TEXT, context TEXT, payoff TEXT, fit TEXT,
    score REAL NOT NULL DEFAULT 0,
    flags TEXT NOT NULL DEFAULT '[]',            -- JSON: overlap, misleading_cut, etc.
    status TEXT NOT NULL DEFAULT 'shortlist',    -- shortlist, picked, dropped
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desk_renders (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL,
    candidate_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    brief_rev INTEGER NOT NULL,
    path TEXT,
    sha256 TEXT,
    status TEXT NOT NULL DEFAULT 'queued',       -- queued, rendering, rendered, qc_failed, approved, delivered, stale
    render_seconds REAL,
    qc TEXT,                                     -- JSON from qc.check()
    approved_sha TEXT,                           -- approval is tied to this exact file and the brief revision below
    approved_rev INTEGER,
    approved_by TEXT,
    delivered_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (candidate_id, platform, brief_rev)
);
CREATE TABLE IF NOT EXISTS desk_events (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL,
    render_id INTEGER,
    kind TEXT NOT NULL,                          -- posted, submitted, accepted, earned_est, paid, owner_minutes, note
    amount REAL,                                 -- dollars for earned_est/paid, minutes for owner_minutes
    url TEXT,
    evidence TEXT,                               -- what Steven supplied (screenshot name, note, payout reference)
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desk_publish_jobs (
    id INTEGER PRIMARY KEY,
    render_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',       -- queued, publishing, processing, unknown (held until reconciled), published, needs_steven, failed
    publisher TEXT,                              -- metricool, postiz, tiktok_api, manual
    publisher_job_id TEXT,                       -- the publisher's own post id (check it before any retry)
    public_url TEXT,
    verified_at TEXT,                            -- when the public URL was opened and matched handle and video
    error TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (render_id, account_id)               -- the one publishing queue: a clip never goes to an account twice
);
CREATE INDEX IF NOT EXISTS desk_events_job ON desk_events (job_id, kind);
"""


ACCOUNT_COLUMNS = (("publisher", "TEXT"), ("channel_id", "TEXT"), ("method", "TEXT"),   # public_direct, inbox_draft, manual, disconnected
                   ("permission", "TEXT"), ("profile_url", "TEXT"), ("label", "TEXT"), ("checked_at", "TEXT"))


def migrate(c) -> None:
    """Columns added after the first release, for databases that already have the table."""
    have = {r["name"] for r in c.execute("PRAGMA table_info(desk_accounts)")}
    for col, kind in ACCOUNT_COLUMNS:
        if col not in have:
            c.execute(f"ALTER TABLE desk_accounts ADD COLUMN {col} {kind}")


def init():
    with db.connect() as c:
        c.executescript(SCHEMA)
        migrate(c)


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def jl(value, default=None):
    """json.loads that tolerates None."""
    if value is None or value == "":
        return default
    return json.loads(value) if isinstance(value, str) else value


def one(sql: str, *args) -> dict | None:
    r = db.rows(sql, *args)
    return r[0] if r else None


def touch(job_id: int, **fields) -> None:
    """Update columns on a job. JSON-ish values (list/dict) are stored as JSON."""
    fields["updated_at"] = db.now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    vals = [json.dumps(v) if isinstance(v, (list, dict)) else v for v in fields.values()]
    db.execute(f"UPDATE desk_jobs SET {cols} WHERE id = ?", *vals, job_id)


def job(job_id: int) -> dict | None:
    j = one("SELECT * FROM desk_jobs WHERE id = ?", job_id)
    if j:
        j["needs"] = jl(j["needs"], [])
    return j


def revision(job_id: int, rev: int | None = None) -> dict | None:
    """The job's brief revision (latest by default), with brief and changes decoded."""
    r = (one("SELECT * FROM desk_revisions WHERE job_id = ? AND rev = ?", job_id, rev) if rev
         else one("SELECT * FROM desk_revisions WHERE job_id = ? ORDER BY rev DESC LIMIT 1", job_id))
    if r:
        r["brief"] = jl(r["brief"], {})
        r["changes"] = jl(r["changes"], [])
    return r


def event(job_id: int, kind: str, amount=None, url=None, evidence=None, render_id=None, at=None) -> int:
    return db.execute("INSERT INTO desk_events (job_id, render_id, kind, amount, url, evidence, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                      job_id, render_id, kind, amount, url, evidence, at or db.now())


def desk_dir(*parts) -> Path:
    p = DATA_DIR.joinpath("desk", *map(str, parts))
    p.mkdir(parents=True, exist_ok=True)
    return p


def add_need(job_id: int, kind: str, text: str, link: str | None = None, path: str | None = None, need_id: str | None = None) -> None:
    """Add (or refresh) one thing Steven must do. need_id makes it idempotent."""
    j = job(job_id)
    needs = [n for n in j["needs"] if n.get("id") != (need_id or kind)]
    needs.append({"id": need_id or kind, "kind": kind, "text": text, "link": link, "path": path})
    touch(job_id, needs=needs)


def clear_need(job_id: int, need_id: str) -> None:
    j = job(job_id)
    touch(job_id, needs=[n for n in j["needs"] if n.get("id") != need_id and n.get("kind") != need_id])
