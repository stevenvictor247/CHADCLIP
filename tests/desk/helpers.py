"""Shared setup for the render/qc tests: a spoken fixture, plus job/revision/asset/candidate/render rows inserted directly."""

import json
import subprocess

import pytest

from hq import db
from hq.desk import brief as briefmod
from hq.desk import fixture, store

BRIEF_TEXT = ("Campaign: Aurora Clips\nBounty: Trailer reaction\nPost on TikTok and Instagram.\n"
              "Clips must be 15-40 seconds with burned-in captions.\nUse #ad for the paid partnership disclosure.\n"
              "Include the tag #AuroraClips in every post.\nDeadline: 2026-12-20 23:59 PST.\n")


@pytest.fixture(scope="session")
def spoken(tmp_path_factory):
    db.init()
    return fixture.make_spoken_fixture(tmp_path_factory.mktemp("spoken"), seconds=75)


def make_brief(**overrides) -> dict:
    b = briefmod.extract(BRIEF_TEXT)
    b["fields"]["platforms"] = {"value": ["tiktok", "instagram"], "quote": "Post on TikTok and Instagram.", "known": True}
    b["fields"]["duration"] = {"value": {"min": 15, "max": 40}, "quote": "15-40 seconds", "known": True}
    for k, v in overrides.items():
        b["fields"][k] = {"value": v, "quote": None, "known": v not in (None, [], {})}
    return b


def make_job(spoken, n: str, start=10.0, end=40.0, brief=None, transcript=True) -> dict:
    """Insert a job + revision 1 + cleared asset + one picked candidate; returns ids."""
    store.init()
    now = db.now()
    job_id = db.execute("INSERT INTO desk_jobs (fingerprint, title, campaign, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                        f"test-{n}", "[FIXTURE] test", "Aurora Clips", now, now)
    brief = brief or make_brief()
    db.execute("INSERT INTO desk_revisions (job_id, rev, raw_text, text_sha, brief, created_at) VALUES (?, 1, ?, ?, ?, ?)",
               job_id, BRIEF_TEXT, store.sha256_text(BRIEF_TEXT), json.dumps(brief), now)
    sha = store.sha256_file(spoken["path"])
    asset_id = db.execute("INSERT OR IGNORE INTO desk_assets (job_id, path, name, sha256, rights, created_at) "
                          "VALUES (?, ?, 'source.mp4', ?, 'cleared', ?)", job_id, spoken["path"], sha, now)
    if transcript:
        (store.desk_dir("transcripts") / f"{sha}.json").write_text(
            json.dumps({"segments": [], "words": spoken["words"]}))
    cand_id = db.execute("INSERT INTO desk_candidates (job_id, rev, asset_id, start_s, end_s, status, created_at) "
                         "VALUES (?, 1, ?, ?, ?, 'picked', ?)", job_id, asset_id, start, end, now)
    return {"job": job_id, "asset": asset_id, "cand": cand_id}


def bump_rev(job_id: int, brief: dict | None = None) -> int:
    """A changed brief: new revision row and the job's rev moves on."""
    rev = store.job(job_id)["rev"] + 1
    db.execute("INSERT INTO desk_revisions (job_id, rev, raw_text, text_sha, brief, created_at) VALUES (?, ?, 'changed', 'x', ?, ?)",
               job_id, rev, json.dumps(brief or make_brief()), db.now())
    store.touch(job_id, rev=rev)
    return rev


def ffprobe(path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name,width,height,pix_fmt,sample_rate,channels:format=duration",
                        "-of", "json", str(path)], capture_output=True, text=True, check=True)
    j = json.loads(r.stdout)
    j["v"] = next(s for s in j["streams"] if s["codec_type"] == "video")
    j["a"] = next(s for s in j["streams"] if s["codec_type"] == "audio")
    return j
