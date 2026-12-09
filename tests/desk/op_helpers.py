"""Builders for the account/deliver/tracker tests (jobs and briefs written straight into the tables)."""

import json

from hq import db
from hq.desk import brief as briefmod
from hq.desk import store

_n = [0]


def make_brief(**vals) -> dict:
    b = briefmod.extract("")
    for k, v in vals.items():
        b["fields"][k] = {"value": v, "quote": f"{k} quote", "known": v not in (None, "", [], {})}
    b["unknowns"] = [n for n in briefmod.FIELDS if not b["fields"][n]["known"]]
    return b


def make_job(title="Test job", stage="deliver", **brief_vals) -> int:
    store.init()
    _n[0] += 1
    jid = db.execute(
        "INSERT INTO desk_jobs (fingerprint, url_key, title, campaign, bounty, stage, handle, rev, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, NULL, 1, ?, ?)", f"fp-{db.now()}-{_n[0]}", "https://clipping.net/b/123", title,
        "Acme Show", "Week 1", stage, db.now(), db.now())
    db.execute("INSERT INTO desk_revisions (job_id, rev, raw_text, text_sha, brief, created_at) VALUES (?, 1, '', 'x', ?, ?)",
               jid, json.dumps(make_brief(**brief_vals)), db.now())
    return jid


def make_render(job_id, path, platform="tiktok", status="approved") -> int:
    cid = db.execute("INSERT INTO desk_candidates (job_id, rev, asset_id, start_s, end_s, hook, created_at) "
                     "VALUES (?, 1, 1, 0, 30, 'Watch this', ?)", job_id, db.now())
    return db.execute(
        "INSERT INTO desk_renders (job_id, candidate_id, platform, brief_rev, path, sha256, status, created_at, updated_at) "
        "VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)", job_id, cid, platform, str(path), store.sha256_file(path), status, db.now(), db.now())
