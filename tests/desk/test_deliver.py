import json
import sys
import types

import pytest

from hq import db
from hq.desk import deliver, store

from .op_helpers import make_job, make_render

try:
    from hq.desk import qc
except ImportError:  # the qc module is written by someone else; a stub keeps these tests independent
    qc = types.ModuleType("hq.desk.qc")
    qc.is_approved = lambda render_id: False
    sys.modules["hq.desk.qc"] = qc
    import hq.desk
    hq.desk.qc = qc

BRIEF = dict(platforms=["tiktok"], disclosure="Disclose paid partnerships. Add #ad to the caption.", music_rights="Music must be licensed.",
             required_tags=["#acmeshow"], deadline="2026-12-20T07:59:00+00:00", timezone="America/Los_Angeles", submit_window_hours=48)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db.init()
    store.init()
    monkeypatch.setattr(qc, "is_approved", lambda rid: True)
    monkeypatch.delenv(deliver.FIXTURE_ENV, raising=False)
    mp4 = tmp_path / "src.mp4"
    mp4.write_bytes(b"fake video bytes" * 5000)
    j = make_job(**BRIEF)
    return types.SimpleNamespace(job=j, mp4=mp4, render=make_render(j, mp4), root=tmp_path / "Ready to Post")


def test_refuses_unapproved(env, monkeypatch):
    monkeypatch.setattr(qc, "is_approved", lambda rid: False)
    with pytest.raises(ValueError, match="not approved"):
        deliver.deliver(env.render, root=env.root)
    assert not env.root.exists()


def test_refuses_held_job(env):
    store.touch(env.job, stage="held", hold_reason="rights unclear")
    with pytest.raises(ValueError, match="held: rights unclear"):
        deliver.deliver(env.render, root=env.root)


def test_delivers_complete_package(env):
    out = deliver.deliver(env.render, root=env.root)
    assert out.parent == env.root / "Acme Show" / "Week 1"
    assert sorted(p.name for p in out.iterdir()) == ["clip.mp4", "posting-card.json", "posting-card.md"]
    assert store.sha256_file(out / "clip.mp4") == store.sha256_file(env.mp4)
    card = json.loads((out / "posting-card.json").read_text())
    assert card["sha256"] == store.sha256_file(env.mp4) and card["brief_rev"] == 1
    assert card["disclosure"]["platform_label"] == "Content disclosure setting"
    assert "#ad" in card["plain_text_tags"] and "#ad" in card["caption"] and "#acmeshow" in card["caption"]
    assert "Commercial Music Library" in card["sound"] and "never" in card["sound"].lower()
    assert card["bounty_link"] == "https://clipping.net/b/123"
    assert "UTC" in card["deadline_local_and_utc"] and "PST" in card["deadline_local_and_utc"]
    md = (out / "posting-card.md").read_text()
    assert "Content disclosure setting" in md
    r = store.one("SELECT * FROM desk_renders WHERE id = ?", env.render)
    assert r["status"] == "delivered" and r["delivered_path"] == str(out)
    assert not list(out.parent.glob(".partial-*"))


def test_platform_labels_and_no_music(tmp_path, monkeypatch):
    db.init()
    monkeypatch.setattr(qc, "is_approved", lambda rid: True)
    mp4 = tmp_path / "a.mp4"
    mp4.write_bytes(b"x" * 100)
    j = make_job(disclosure="Use the paid partnership label.", platforms=["instagram", "youtube"])
    labels = {}
    for plat in ("instagram", "youtube"):
        out = deliver.deliver(make_render(j, mp4, plat), root=tmp_path / "R")
        card = json.loads((out / "posting-card.json").read_text())
        labels[plat] = card["disclosure"]["platform_label"]
        assert card["plain_text_tags"] == [] and "No music" in card["sound"]
    assert labels == {"instagram": "Paid partnership label", "youtube": "Includes paid promotion"}


def test_crash_mid_copy_leaves_no_half_package_and_retry_is_one(env, monkeypatch):
    real = deliver._copy

    def crash(src, dst):
        with open(dst, "wb") as f:
            f.write(b"half")
        raise OSError("disk went away")
    monkeypatch.setattr(deliver, "_copy", crash)
    with pytest.raises(OSError):
        deliver.deliver(env.render, root=env.root)
    parent = env.root / "Acme Show" / "Week 1"
    assert list(parent.iterdir()) == []           # no final dir, no leftover partial
    # a stale partial from a hard kill is cleaned on retry
    stale = parent / f".partial-{env.render}-old"
    stale.mkdir()
    (stale / "clip.mp4").write_bytes(b"junk")
    monkeypatch.setattr(deliver, "_copy", real)
    out = deliver.deliver(env.render, root=env.root)
    assert [p.name for p in parent.iterdir()] == [out.name]
    assert (out / "clip.mp4").stat().st_size == env.mp4.stat().st_size
    assert deliver.deliver(env.render, root=env.root) == out   # idempotent
    assert [p.name for p in parent.iterdir()] == [out.name]


def test_fixture_jobs_never_land_in_ready_to_post(tmp_path, monkeypatch):
    db.init()
    monkeypatch.setattr(qc, "is_approved", lambda rid: True)
    mp4 = tmp_path / "a.mp4"
    mp4.write_bytes(b"x" * 100)
    root = tmp_path / "Desktop" / "Ready to Post"
    j = make_job(title="[FIXTURE] demo", **BRIEF)
    rid = make_render(j, mp4)
    with pytest.raises(ValueError, match="fixture"):
        deliver.deliver(rid, root=root)
    assert not root.exists() and not (tmp_path / "Desktop" / "Fixture Drafts").exists()
    out = deliver.deliver(rid, root=root, allow_fixture=True)
    assert "Fixture Drafts" in str(out) and not root.exists()
    # env flag and fixture-named assets also count
    j2 = make_job(**BRIEF)
    r2 = make_render(j2, mp4)
    monkeypatch.setenv(deliver.FIXTURE_ENV, "1")
    with pytest.raises(ValueError, match="fixture"):
        deliver.deliver(r2, root=root)
    monkeypatch.delenv(deliver.FIXTURE_ENV)
    db.execute("INSERT INTO desk_assets (job_id, path, name, sha256, created_at) VALUES (?, 'p', '[FIXTURE] src', 'h', ?)", j2, db.now())
    with pytest.raises(ValueError, match="fixture"):
        deliver.deliver(r2, root=root)
