"""End to end on an owned spoken source: intake -> rights -> moments -> render -> qc -> approve -> Ready to Post -> post -> submit."""

import json
import shutil
from pathlib import Path

import pytest

from hq import db
from hq.desk import accounts, intake, needs, pipeline, qc, rights, store, tracker
from hq.desk.fixture import make_spoken_fixture


@pytest.fixture(scope="module")
def spoken(tmp_path_factory):
    db.init()
    d = tmp_path_factory.mktemp("pipe")
    return make_spoken_fixture(d, seconds=70)


def teardown_module(_):
    # leave the shared test database as other test files expect (joined campaigns and queued tasks would leak into them)
    db.init()
    for table in ("tasks", "scout_inbox", "scout_seen", "campaigns"):
        db.execute(f"DELETE FROM {table}")


def transcriber_for(spoken):
    t = json.loads(Path(spoken["transcript_path"]).read_text())
    calls = []

    def fn(path):
        calls.append(path)
        return t
    fn.calls = calls
    return fn


def brief_text(name, source, disclosure="Disclose every post with #ad and the paid partnership label."):
    return (f"Campaign: {name}\nBounty: Launch week\nSource footage: {source}\nPost to TikTok. Clips must be 15-40 seconds with captions.\n"
            f"{disclosure}\nInclude #{name.replace(' ', '')}.\nSubmit within 48 hours of posting. Deadline: December 28, 2026 11:59 PM PST.\n"
            "Do not use copyrighted music. US-based audience, 1,000+ followers.\nPays $2 per 1,000 views.")


def test_full_path(spoken, tmp_path, monkeypatch):
    monkeypatch.setenv("CHADCLIP_DROP_ROOT", str(tmp_path / "drop"))
    monkeypatch.setenv("CHADCLIP_FIXTURE_MODE", "0")
    src = tmp_path / "aurora-episode.mp4"
    shutil.copy(spoken["path"], src)
    tr = transcriber_for(spoken)
    r = intake.submit(brief_text("Aurora Studios", "aurora-episode.mp4"), origin="chat")
    jid = r["job_id"]
    store.touch(jid, title="Aurora Studios")      # not a fixture job: Ready to Post is real in this test

    # No footage yet: one specific ask with the drop folder; membership is asked separately first.
    out = pipeline.advance(jid, transcriber=tr)
    assert [n["kind"] for n in out["needs"]] == ["membership"]
    rights.set_membership(jid, "joined")
    out = pipeline.advance(jid, transcriber=tr)
    need = next(n for n in out["needs"] if n["kind"] == "assets")
    assert "aurora-episode.mp4" in need["text"] and need["path"].startswith(str(tmp_path / "drop"))

    # The file arrives in the drop folder: the same job resumes.
    shutil.copy(src, Path(need["path"]) / "aurora-episode.mp4")
    out = pipeline.advance(jid, transcriber=tr)
    a = db.rows("SELECT * FROM desk_assets WHERE job_id = ?", jid)
    assert len(a) == 1 and a[0]["rights"] == "cleared" and "aurora-episode" in a[0]["rights_evidence"]
    assert len(tr.calls) == 1
    renders = db.rows("SELECT * FROM desk_renders WHERE job_id = ?", jid)
    assert renders and all(x["status"] == "rendered" and x["qc"] for x in renders), renders
    assert any(n["kind"] == "approve" for n in out["needs"])

    # Account gap: approving can't deliver until an eligible, verified handle exists.
    x = renders[0]
    qc.approve(x["id"], x["sha256"], "Steven")
    out = pipeline.advance(jid, transcriber=tr)
    assert any(n["id"] == "account_setup" for n in out["needs"])
    assert db.rows("SELECT status FROM desk_renders WHERE id = ?", x["id"])[0]["status"] == "approved"
    aid = accounts.add("tiktok", "aurora_clips_demo", audience="US", followers=1500, verified=True, linked_clipping=True)
    accounts.set_campaign_status(aid, jid, "approved")
    ready = tmp_path / "Ready"
    monkeypatch.setenv("CHADCLIP_READY_ROOT", str(ready))
    out = pipeline.advance(jid, transcriber=tr)
    row = db.rows("SELECT * FROM desk_renders WHERE id = ?", x["id"])[0]
    assert row["status"] == "delivered"
    pkg = Path(row["delivered_path"])
    card = json.loads((pkg / "posting-card.json").read_text())
    assert card["destination_handle"] == "aurora_clips_demo" and "#ad" in card["caption"].lower() and card["sha256"] == row["sha256"]
    assert len(list(ready.rglob("*.mp4"))) == 1

    # Posting and submission use the real post time.
    res = tracker.record_post(x["id"], "https://www.tiktok.com/@aurora_clips_demo/video/7300000000000000001", "2026-12-10T12:00:00+00:00")
    assert res["submit_by"].startswith("2026-12-12T12:00")
    assert any(n["kind"] == "submit" for n in needs.needs_me())

    # Replaying the same pipeline step makes no second package.
    pipeline.advance(jid, transcriber=tr)
    assert len(list(ready.rglob("*.mp4"))) == 1


def test_changed_brief_sends_edits_back_to_review(spoken, tmp_path, monkeypatch):
    monkeypatch.setenv("CHADCLIP_DROP_ROOT", str(tmp_path / "drop"))
    src = tmp_path / "bright-show.mp4"
    shutil.copy(spoken["path"], src)
    tr = transcriber_for(spoken)
    text = "https://bounties.example.com/b/55\n" + brief_text("Bright Show", "bright-show.mp4")
    jid = intake.submit(text, files=[str(src)])["job_id"]
    store.touch(jid, title="Bright Show")
    rights.set_membership(jid, "joined")
    pipeline.advance(jid, transcriber=tr)
    x = db.rows("SELECT * FROM desk_renders WHERE job_id = ?", jid)[0]
    qc.approve(x["id"], x["sha256"], "Steven")
    assert qc.is_approved(x["id"])
    r2 = intake.submit(text.replace("15-40 seconds", "15-25 seconds"))
    assert r2["revised"] and r2["flagged"] >= 1
    assert not qc.is_approved(x["id"])
    pipeline.advance(jid, transcriber=tr)
    new = db.rows("SELECT * FROM desk_renders WHERE job_id = ? AND brief_rev = 2", jid)
    assert new and new[0]["status"] in ("rendered", "approved") and not new[0]["approved_sha"]
    assert (new[0]["render_seconds"] or 0) > 0


def test_missing_rights_hold_and_other_jobs_move(spoken, tmp_path, monkeypatch):
    monkeypatch.setenv("CHADCLIP_DROP_ROOT", str(tmp_path / "drop"))
    other = tmp_path / "unnamed-clip.mp4"
    shutil.copy(spoken["path"], other)
    tr = transcriber_for(spoken)
    bad = intake.submit(brief_text("Rights Gap", "somefile.mp4"), files=[str(other)])["job_id"]
    store.touch(bad, title="Rights Gap")
    rights.set_membership(bad, "joined")
    out = pipeline.advance(bad, transcriber=tr)
    assert any(n["kind"] == "rights" for n in out["needs"])      # file not named by the brief: not cleared
    assert tr.calls == [] and not db.rows("SELECT 1 FROM desk_renders WHERE job_id = ?", bad)
    rights.grant_asset(db.rows("SELECT id FROM desk_assets WHERE job_id = ?", bad)[0]["id"], "Sponsor DM 12/9: ok to clip this file")
    out = pipeline.advance(bad, transcriber=tr)
    assert db.rows("SELECT 1 FROM desk_renders WHERE job_id = ?", bad)


def test_join_is_not_permission_for_every_source_url():
    from hq import campaigns
    db.init()
    cid = campaigns.propose({"name": "Join Test", "creator": "Someone"}, "https://x.example/c", ["https://youtu.be/aaa", "https://youtu.be/bbb"], "manual")
    campaigns.decide(cid, "join")
    assert not [c for c in campaigns.as_creators() if c["campaign_id"] == cid]
    campaigns.clear_source(cid, "https://youtu.be/aaa", "Brief: 'use the episode 4 VOD'")
    got = [c for c in campaigns.as_creators() if c["campaign_id"] == cid][0]
    assert got["sources"] == ["https://youtu.be/aaa"]


def _setup_job(name, spoken, tmp_path, monkeypatch, followers=1500, verified=True, extra=""):
    monkeypatch.setenv("CHADCLIP_DROP_ROOT", str(tmp_path / "drop"))
    src = tmp_path / f"{name.lower().replace(' ', '-')}.mp4"
    shutil.copy(spoken["path"], src)
    text = "https://bounties.example.com/b/" + name.replace(" ", "-") + "\n" + brief_text(name, src.name) + extra
    jid = intake.submit(text, files=[str(src)])["job_id"]
    store.touch(jid, title=name)
    rights.set_membership(jid, "joined")
    return jid


def test_ineligible_account_blocks_delivery_but_not_editing(spoken, tmp_path, monkeypatch):
    ready = tmp_path / "Ready"
    monkeypatch.setenv("CHADCLIP_READY_ROOT", str(ready))
    tr = transcriber_for(spoken)
    jid = _setup_job("Small Account Co", spoken, tmp_path, monkeypatch)
    aid = accounts.add("tiktok", "tiny_account_demo", audience="US", followers=200, verified=True, linked_clipping=True)
    pipeline.advance(jid, transcriber=tr)
    x = db.rows("SELECT * FROM desk_renders WHERE job_id = ?", jid)[0]
    qc.approve(x["id"], x["sha256"], "Steven")
    out = pipeline.advance(jid, transcriber=tr)
    need = next(n for n in out["needs"] if n["id"] == "account_setup")
    assert "followers" in need["text"].lower() and need["path"]
    assert not list(ready.rglob("*.mp4"))


def test_fixture_jobs_never_reach_ready_to_post(spoken, tmp_path, monkeypatch):
    ready = tmp_path / "Desk" / "Ready to Post"
    monkeypatch.setenv("CHADCLIP_READY_ROOT", str(ready))
    tr = transcriber_for(spoken)
    jid = _setup_job("Fixture Co", spoken, tmp_path, monkeypatch)
    store.touch(jid, title="[FIXTURE] Fixture Co")
    aid = accounts.add("tiktok", "fixture_demo_handle", audience="US", followers=5000, verified=True, linked_clipping=True)
    accounts.set_campaign_status(aid, jid, "approved")
    pipeline.advance(jid, transcriber=tr)
    x = db.rows("SELECT * FROM desk_renders WHERE job_id = ?", jid)[0]
    qc.approve(x["id"], x["sha256"], "Steven")
    pipeline.advance(jid, transcriber=tr)
    assert not list(ready.rglob("*.mp4"))
    assert list((tmp_path / "Desk" / "Fixture Drafts").rglob("*.mp4"))


def test_restart_during_render_then_retry_delivers_one_package(spoken, tmp_path, monkeypatch):
    ready = tmp_path / "Ready"
    monkeypatch.setenv("CHADCLIP_READY_ROOT", str(ready))
    tr = transcriber_for(spoken)
    jid = _setup_job("Restart Co", spoken, tmp_path, monkeypatch)
    aid = accounts.add("tiktok", "restart_demo_handle", audience="US", followers=9000, verified=True, linked_clipping=True)
    accounts.set_campaign_status(aid, jid, "approved")
    from hq.desk import render, moments
    rights.evaluate_assets(jid)
    moments.shortlist(jid, transcriber=tr)
    rid = render.ensure_renders(jid)[0]
    # Simulate a crash mid-render: row says 'rendering', a half-written .part file is on disk, and the lock file is stale.
    d = store.desk_dir("renders", jid)
    (d / f"{rid}-tiktok.mp4.part").write_bytes(b"half a file")
    db.execute("UPDATE desk_renders SET status = 'rendering' WHERE id = ?", rid)
    store.desk_dir("locks")
    pipeline.advance(jid, transcriber=tr)
    x = db.rows("SELECT * FROM desk_renders WHERE id = ?", rid)[0]
    assert x["status"] == "rendered" and not (d / f"{rid}-tiktok.mp4.part").exists()
    qc.approve(rid, x["sha256"], "Steven")
    for _ in range(3):      # the worker retries the same task: still one complete package
        pipeline.advance(jid, transcriber=tr)
    assert len(list(ready.rglob("*.mp4"))) == 1
    assert len(list(ready.rglob("posting-card.json"))) == 1
    assert not list(ready.rglob("*.partial*"))


def test_batch_reviews_one_representative_first(spoken, tmp_path, monkeypatch):
    tr = transcriber_for(spoken)
    jid = _setup_job("Batch Co", spoken, tmp_path, monkeypatch, extra="\nPost to TikTok and Instagram Reels.")
    pipeline.advance(jid, transcriber=tr)
    rows = db.rows("SELECT * FROM desk_renders WHERE job_id = ? ORDER BY id", jid)
    assert len(rows) >= 2 and rows[0]["status"] == "rendered" and all(x["status"] == "queued" for x in rows[1:])
    assert any(n["id"].startswith(("review:", "approve:")) for n in store.job(jid)["needs"])
    qc.approve(rows[0]["id"], rows[0]["sha256"], "Steven")
    store.event(jid, "rep_approved", render_id=rows[0]["id"])
    pipeline.advance(jid, transcriber=tr)
    after = db.rows("SELECT * FROM desk_renders WHERE job_id = ? ORDER BY id", jid)
    assert all(x["status"] in ("rendered", "approved") and x["qc"] for x in after)   # rest rendered and independently checked


def test_ten_campaigns_board_needs_me_and_stats(spoken):
    db.init()
    for i in range(10):
        r = intake.submit(brief_text(f"Ten Co {i}", f"ten{i}.mp4").replace("December 28", f"December {10 + i * 2}"))
        if i % 2 == 0:
            rights.set_membership(r["job_id"], "joined")
    b = needs.board()
    ten = [row for row in b if (row["campaign"] or "").startswith("Ten Co")]
    assert len(ten) == 10
    assert all(row["deadline"] and row["next_action"] and "bounty" in row for row in ten)
    joined_first = [row["membership"] for row in ten]
    assert joined_first[:5] == ["joined"] * 5                       # eligible work ranks first
    soonest = [row for row in ten if row["membership"] == "joined"]
    assert soonest[0]["hours_left"] <= soonest[-1]["hours_left"]      # then by time left
    mine = needs.needs_me()
    assert mine and all("job_id" in n and "campaign" in n for n in mine)
    assert any(s["campaign"].startswith("Ten Co") for s in needs.stats())
