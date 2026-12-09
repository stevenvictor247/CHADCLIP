"""Intake: duplicate reopens, changed brief makes a revision, Clipping.net is a bookmark, one service for chat and dashboard."""

import json

from fastapi.testclient import TestClient

from hq import db
from hq.api import app
from hq.desk import intake, pipeline, store

BRIEF = """Campaign: Neon Arcade
Bounty: Launch week
Source footage: https://example.com/neon-launch-vod.mp4, use 12:30-14:05 only.
Post to TikTok. Clips must be 15-45 seconds. Disclose with #ad and the paid partnership label.
Include #NeonArcade. Submit within 48 hours of posting. Deadline: December 20, 2026 11:59 PM PST.
Pays $1.50 per 1,000 views."""


def setup_module(_):
    db.init()


def teardown_module(_):
    # the Scout inbox route queues Scout/Desk work in the shared test database: leave it as other test files expect
    for table in ("tasks", "scout_inbox", "scout_seen", "campaigns"):
        db.execute(f"DELETE FROM {table}")


def test_new_then_duplicate_reopens():
    a = intake.submit(BRIEF)
    assert a["created"] and a["rev"] == 1
    b = intake.submit("  " + BRIEF.replace("\n", "\n\n") + " ")   # same words, different spacing
    assert b["job_id"] == a["job_id"] and b["reopened"] and not b["created"]
    assert db.rows("SELECT COUNT(*) n FROM desk_jobs WHERE id = ?", a["job_id"])[0]["n"] == 1


def test_changed_instructions_same_link_is_a_dated_revision_and_flags_edits():
    text = "https://app.example.com/bounty/77\n" + BRIEF
    a = intake.submit(text)
    jid = a["job_id"]
    now = db.now()
    cand = db.execute("INSERT INTO desk_candidates (job_id, rev, asset_id, start_s, end_s, status, created_at) VALUES (?, 1, 0, 0, 20, 'picked', ?)", jid, now)
    rid = db.execute("INSERT INTO desk_renders (job_id, candidate_id, platform, brief_rev, status, approved_sha, approved_rev, created_at, updated_at) "
                     "VALUES (?, ?, 'tiktok', 1, 'approved', 'abc', 1, ?, ?)", jid, cand, now, now)
    b = intake.submit(text.replace("15-45 seconds", "15-30 seconds").replace("#NeonArcade", "#NeonArcadeLaunch"))
    assert b["job_id"] == jid and b["revised"] and b["rev"] == 2
    assert {"duration", "required_tags"} <= {c["field"] for c in b["changes"]}
    row = db.rows("SELECT status, approved_sha FROM desk_renders WHERE id = ?", rid)[0]
    assert row["status"] == "stale" and row["approved_sha"] is None
    assert store.revision(jid)["created_at"]          # dated
    assert any(n["id"] == "brief_changed" for n in store.job(jid)["needs"])


def test_clipping_net_link_is_bookmark_and_asks_for_brief_once():
    r = intake.submit("https://clipping.net/bounties/abc-123")
    j = store.job(r["job_id"])
    assert j["url"] == "https://clipping.net/bounties/abc-123"
    needs = [n for n in j["needs"] if n["id"] == "paste_brief"]
    assert len(needs) == 1 and "Brief" in needs[0]["text"] and "Assets" in needs[0]["text"]
    intake.submit("https://clipping.net/bounties/abc-123")
    assert len([n for n in store.job(r["job_id"])["needs"] if n["id"] == "paste_brief"]) == 1


def test_short_instruction_kept_with_link():
    r = intake.submit("https://clipping.net/bounties/zzz-9\nOnly use the second half, no profanity")
    assert "profanity" in store.revision(r["job_id"])["raw_text"]


def test_scout_inbox_and_desk_route_return_same_job():
    c = TestClient(app, headers={"X-HQ": "1"})
    text = BRIEF.replace("Neon Arcade", "Same Service Co")
    a = c.post("/api/scout/inbox", json={"text": text}).json()
    b = c.post("/api/desk/intake", json={"text": text, "origin": "chat"}).json()
    assert a["job_id"] == b["job_id"] and b["reopened"]
    assert a["status"] == b["status"]
    assert c.post("/api/desk/intake", json={"text": "x"}, headers={"X-HQ": ""}).status_code == 403


def test_boss_chat_tool_uses_same_service():
    from hq import boss
    out, err = boss.run_tool("campaign_intake", {"text": BRIEF.replace("Neon Arcade", "Chat Co")})
    assert not err and json.loads(out)["job_id"]
    out2, _ = boss.run_tool("campaign_intake", {"text": BRIEF.replace("Neon Arcade", "Chat Co")})
    assert json.loads(out2)["job_id"] == json.loads(out)["job_id"] and json.loads(out2)["reopened"]


def test_ai_restriction_holds_only_that_job():
    held = intake.submit(BRIEF.replace("Neon Arcade", "No AI Co") + "\nNo AI-generated or AI-assisted edits allowed.")
    ok = intake.submit(BRIEF.replace("Neon Arcade", "Fine Co"))
    pipeline.advance(held["job_id"])
    pipeline.advance(ok["job_id"])
    assert store.job(held["job_id"])["stage"] == "held"
    assert store.job(ok["job_id"])["stage"] != "held"
