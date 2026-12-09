"""The publishing queue: one publish per (clip, account), live prechecks, verified URLs only, roster import without secrets."""

import json
import zipfile

import pytest

from hq import db
from hq.desk import accounts, publishing, store
from .op_helpers import make_job


def setup_module(_):
    db.init()


def _render(job_id, platform="tiktok", status="approved"):
    now = db.now()
    cand = db.execute("INSERT INTO desk_candidates (job_id, rev, asset_id, start_s, end_s, hook, status, created_at) "
                      "VALUES (?, 1, 0, 0, 20, 'Read the brief first', 'picked', ?)", job_id, now)
    return db.execute("INSERT INTO desk_renders (job_id, candidate_id, platform, brief_rev, status, created_at, updated_at) "
                      "VALUES (?, ?, ?, 1, ?, ?, ?)", job_id, cand, platform, status, now, now)


def _ready_account(handle="clip_demo_a", platform="tiktok", followers=5000):
    aid = accounts.add(platform, handle, audience="US", followers=followers, verified=True, linked_clipping=True)
    publishing.set_route(aid, publisher="metricool", channel_id="6921614", method="public_direct", permission="approved")
    return aid


def test_claim_is_unique_per_clip_and_account():
    jid = make_job(platforms=["tiktok"])
    rid, aid = _render(jid), _ready_account("claim_a")
    first = publishing.claim(rid, aid)
    assert first and publishing.claim(rid, aid) is None           # a second worker is refused
    publishing.fail(first, "upload timed out")
    assert publishing.claim(rid, aid) == first                    # only a failed job can be retried, by the one claimer
    assert publishing.claim(rid, aid) is None


def test_precheck_blocks_fixtures_unapproved_and_unready_accounts(monkeypatch):
    from hq.desk import qc
    jid = make_job(platforms=["tiktok"], audience={"country": "US"})
    rid = _render(jid)
    aid = _ready_account("precheck_a")
    accounts.set_campaign_status(aid, jid, "approved")
    monkeypatch.setattr(qc, "is_approved", lambda r: False)
    assert any("not approved" in w for w in publishing.precheck(rid, aid))
    monkeypatch.setattr(qc, "is_approved", lambda r: True)
    store.touch(jid, title="[FIXTURE] demo")
    assert any("fixture" in w for w in publishing.precheck(rid, aid))
    store.touch(jid, title="Real campaign")
    assert publishing.precheck(rid, aid) == []
    publishing.set_route(aid, permission="paused")
    assert any("permission" in w for w in publishing.precheck(rid, aid))
    drafts = accounts.add("tiktok", "inbox_only_a", audience="US", followers=9000, verified=True, linked_clipping=True)
    publishing.set_route(drafts, publisher="metricool", method="inbox_draft", permission="approved")
    assert any("inbox_draft" in w for w in publishing.precheck(rid, drafts))


def test_verify_requires_matching_public_post_and_lists_only_verified(monkeypatch):
    jid = make_job(platforms=["tiktok"])
    store.touch(jid, campaign="Acme Show", url="https://clipping.net/bounties/acme")
    rid, aid = _render(jid), _ready_account("verify_a")
    pid = publishing.claim(rid, aid)
    url = "https://www.tiktok.com/@verify_a/video/7300000000000000009"
    with pytest.raises(ValueError):                                # wrong handle in the link
        publishing.verify(pid, "https://www.tiktok.com/@someone_else/video/7300000000000000009",
                          fetch=lambda u, p: {"ok": True, "author": "someone_else"})
    with pytest.raises(ValueError):                                # link does not open
        publishing.verify(pid, url, fetch=lambda u, p: {"ok": False, "why": "404"})
    with pytest.raises(ValueError):                                # author mismatch from the platform
        publishing.verify(pid, url, fetch=lambda u, p: {"ok": True, "author": "other"})
    assert publishing.result(jid)["ready_to_submit"] == []
    publishing.verify(pid, url, fetch=lambda u, p: {"ok": True, "author": "verify_a"})
    r = publishing.result(jid)
    assert r["copy_all"] == url and r["ready_to_submit"][0]["handle"] == "verify_a"
    text = publishing.format_result(jid)
    assert text.startswith("Acme Show — https://clipping.net/bounties/acme") and "Ready to submit" in text and "Needs Steven" in text


def test_blocked_account_does_not_stop_others_and_stays_out_of_links():
    jid = make_job(platforms=["tiktok", "x"])
    r1, r2 = _render(jid, "tiktok"), _render(jid, "x")
    a1, a2 = _ready_account("ok_tt"), _ready_account("ok_x", "x")
    p1, p2 = publishing.claim(r1, a1), publishing.claim(r2, a2)
    publishing.needs_steven(p1, "TikTok asks you to approve the Direct Post permission")
    publishing.verify(p2, "https://x.com/ok_x/status/1800000000000000001", fetch=lambda u, p: {"ok": True})
    r = publishing.result(jid)
    assert [x["handle"] for x in r["ready_to_submit"]] == ["ok_x"]
    assert any("Direct Post" in n for n in r["needs_steven"])
    assert "ok_tt" not in r["copy_all"]


def test_roster_import_skips_template_prompts_and_never_reads_secrets(tmp_path):
    def block(kind, n, handle=None, method="Public Direct Post"):
        h = handle or "@username"
        return (f"{kind} account {n} of 10 | Exact handle | {h} | Public profile URL | Paste the profile link | "
                f"Password manager entry | hunter2-entry | Posting permission | approved campaign clips | "
                f"Publishing method | {method if handle else 'Inbox upload, public Direct Post, or manual'} | ")
    body = "".join(f"<w:p><w:t>{part.strip()}</w:t></w:p>" for b in (block("TikTok", 1, "@real_clips_01"), block("TikTok", 2),
                                                                       block("Instagram", 1, "@real.clips.ig", "Manual"))
                   for part in b.split("|"))
    path = tmp_path / "roster.docx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f"<w:document>{body}</w:document>")
    ids = publishing.import_roster(path)
    assert len(ids) == 2
    rows = db.rows("SELECT * FROM desk_accounts WHERE handle IN ('real_clips_01', 'real.clips.ig')")
    assert {r["platform"] for r in rows} == {"tiktok", "instagram"}
    dumped = json.dumps(rows)
    assert "hunter2" not in dumped
    tt = next(r for r in rows if r["platform"] == "tiktok")
    assert tt["method"] == "public_direct" and tt["permission"] == "approved"
    assert not publishing.capability(tt)["public_ready"]            # unverified and no publisher yet: says what to do
    assert "Connect tiktok" in publishing.capability(tt)["next_action"]
