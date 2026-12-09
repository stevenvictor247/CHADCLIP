"""The executor's failure modes, through the normal entry point: one publish per clip and account, holds after doubt, no secrets."""

import json
import os

import pytest

from hq import db
from hq.desk import accounts, executor, publishing, qc, store
from hq.desk import publishers as pubs
from hq.desk.publishers.base import Publisher, ProviderUnknown, Result, register

from .op_helpers import make_job

SECRET = "tok_SUPER_SECRET_12345"
CALLS = {"publish": 0, "reconcile": 0}


@register
class FakeLive(Publisher):
    """A scripted live publisher. `mode` picks what publish() does."""
    name = "fake_live"
    platforms = ("tiktok", "instagram", "x")
    mode = "ok"
    author = None
    remote = {}

    def capability(self, account):
        ok = bool(os.environ.get(f"FAKE_TOKEN_{account['handle'].upper()}"))
        return {"method": "public_direct", "ready": ok, "why": None if ok else f"@{account['handle']} has no credential"}

    def publish(self, attempt):
        CALLS["publish"] += 1
        attempt.checkpoint("prov-1")
        if self.mode == "timeout":
            FakeLive.remote["prov-1"] = "published"          # the provider accepted it before the connection died
            raise ProviderUnknown(f"connection dropped using {SECRET}")
        if self.mode == "pre":
            raise RuntimeError("should not be reached")
        return self._res(attempt.account)

    def _res(self, account):
        return Result(state="published", provider_job_id="prov-1", platform_post_id="777",
                      permalink=f"https://www.tiktok.com/@{FakeLive.author or account['handle']}/video/777",
                      author_handle=FakeLive.author or account["handle"])

    def reconcile(self, provider_job_id, account):
        CALLS["reconcile"] += 1
        state = FakeLive.remote.get(provider_job_id)
        if state == "published":
            return self._res(account)
        return Result(state="failed", absent=True)

    def verify(self, result, account):
        return {"ok": True, "author": result.author_handle, "permalink": result.permalink}


def setup_module(_):
    db.init()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    CALLS.update(publish=0, reconcile=0)
    FakeLive.mode, FakeLive.author, FakeLive.remote = "ok", None, {}
    monkeypatch.setattr(qc, "is_approved", lambda r: True)
    monkeypatch.setattr(executor, "_lock_file", None)


def _setup(handle, platform="tiktok", title="Real campaign", permission="approved", token=True, monkeypatch=None):
    jid = make_job(platforms=[platform], audience={"country": "US"})
    store.touch(jid, title=title, campaign="Acme Show", url="https://clipping.net/b/1")
    now = db.now()
    cand = db.execute("INSERT INTO desk_candidates (job_id, rev, asset_id, start_s, end_s, hook, status, created_at) "
                      "VALUES (?, 1, 0, 0, 20, 'Read the brief first', 'picked', ?)", jid, now)
    rid = db.execute("INSERT INTO desk_renders (job_id, candidate_id, platform, brief_rev, status, path, sha256, created_at, updated_at) "
                     "VALUES (?, ?, ?, 1, 'approved', '/nowhere.mp4', 'abc', ?, ?)", jid, cand, platform, now, now)
    aid = accounts.add(platform, handle, audience="US", followers=5000, verified=True, linked_clipping=True)
    publishing.set_route(aid, publisher="fake_live", method="public_direct", permission=permission)
    accounts.set_campaign_status(aid, jid, "approved")
    if token:
        os.environ[f"FAKE_TOKEN_{handle.upper()}"] = SECRET
    return jid, rid, aid


def _blob(pid):
    return json.dumps(db.rows("SELECT * FROM desk_publish_jobs WHERE id = ?", pid) + db.rows("SELECT * FROM desk_events"))


def test_publishes_once_and_verifies_identity():
    jid, rid, aid = _setup("exec_ok")
    r = executor.publish_render(rid, aid)
    assert r["state"] == "published" and r["url"].endswith("/video/777")
    again = executor.publish_render(rid, aid)                       # a retry of the same job
    assert again["state"] == "duplicate" and CALLS["publish"] == 1
    assert publishing.result(jid)["copy_all"] == r["url"]


def test_timeout_after_acceptance_holds_and_never_duplicates_then_reconciles():
    FakeLive.mode = "timeout"
    jid, rid, aid = _setup("exec_timeout")
    r = executor.publish_render(rid, aid)
    assert r["state"] == "unknown"
    row = db.rows("SELECT * FROM desk_publish_jobs WHERE id = ?", r["pub_id"])[0]
    assert row["publisher_job_id"] == "prov-1" and row["status"] == "unknown"
    FakeLive.mode = "ok"
    assert executor.publish_render(rid, aid)["state"] == "duplicate"   # no second attempt while unsettled
    assert publishing.result(jid)["ready_to_submit"] == []              # unknown never counts
    with pytest.raises(ValueError):                                      # cannot switch publisher mid-doubt
        executor.assign_publisher(aid, "manual")
    settled = executor.reconcile(r["pub_id"])
    assert settled["state"] == "published" and CALLS["publish"] == 1
    assert SECRET not in _blob(r["pub_id"])


def test_absent_at_provider_becomes_retryable_not_published():
    FakeLive.mode = "timeout"
    jid, rid, aid = _setup("exec_absent")
    r = executor.publish_render(rid, aid)
    FakeLive.remote.clear()                                             # provider positively says: nothing was created
    assert executor.reconcile(r["pub_id"])["state"] == "failed"
    assert publishing.result(jid)["ready_to_submit"] == []
    FakeLive.mode = "ok"
    assert executor.publish_render(rid, aid)["state"] == "published"    # only now may the owner retry


def test_handle_mismatch_is_never_ready_to_submit():
    FakeLive.author = "someone_else"
    jid, rid, aid = _setup("exec_mismatch")
    r = executor.publish_render(rid, aid)
    assert r["state"] == "needs_steven" and "MISMATCH" in db.rows("SELECT note FROM desk_publish_jobs WHERE id = ?", r["pub_id"])[0]["note"]
    assert publishing.result(jid)["ready_to_submit"] == []


def test_paused_missing_permission_unconnected_and_fixture_never_publish():
    for handle, kw in (("exec_paused", {"permission": "paused"}), ("exec_noperm", {"permission": None}),
                       ("exec_notoken", {"token": False}), ("exec_fixture", {"title": "[FIXTURE] demo"})):
        jid, rid, aid = _setup(handle, **kw)
        r = executor.publish_render(rid, aid)
        assert r["state"] == "blocked", (handle, r)
    assert CALLS["publish"] == 0


def test_restart_recovers_unfinished_publish_without_duplicating():
    jid, rid, aid = _setup("exec_restart")
    now = db.now()
    pid = db.execute("INSERT INTO desk_publish_jobs (render_id, account_id, job_id, status, publisher, publisher_job_id, created_at, updated_at) "
                     "VALUES (?, ?, ?, 'publishing', 'fake_live', 'prov-1', ?, ?)", rid, aid, jid, now, now)
    FakeLive.remote["prov-1"] = "published"
    out = executor.recover(startup=True)
    assert any(o["pub_id"] == pid and o["state"] == "published" for o in out)
    assert CALLS["publish"] == 0                                        # recovery looks, it never posts
    assert executor.publish_render(rid, aid)["state"] == "duplicate"


def test_job_without_provider_id_stays_held_after_restart():
    jid, rid, aid = _setup("exec_noid")
    now = db.now()
    pid = db.execute("INSERT INTO desk_publish_jobs (render_id, account_id, job_id, status, publisher, created_at, updated_at) "
                     "VALUES (?, ?, ?, 'publishing', 'fake_live', ?, ?)", rid, aid, jid, now, now)
    executor.recover(startup=True)
    assert db.rows("SELECT status FROM desk_publish_jobs WHERE id = ?", pid)[0]["status"] == "unknown"
    assert CALLS["publish"] == 0


@pytest.mark.skipif(os.name == "nt", reason="the test holds the lock with fcntl; the Windows path uses msvcrt")
def test_second_instance_cannot_publish(tmp_path, monkeypatch):
    import fcntl
    from hq.config import DATA_DIR
    held = open(os.path.join(DATA_DIR, "publishing.lock"), "a+b")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)                    # "another process" holds the lock
    try:
        jid, rid, aid = _setup("exec_second")
        r = executor.publish_render(rid, aid)
        assert r["state"] == "blocked" and "lock" in r["note"] and CALLS["publish"] == 0
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()


def test_x_clip_goes_to_one_account_only():
    jid, rid, aid = _setup("exec_x1", "x")
    second = accounts.add("x", "exec_x2", audience="US", followers=5000, verified=True, linked_clipping=True)
    publishing.set_route(second, publisher="fake_live", method="public_direct", permission="approved")
    accounts.set_campaign_status(second, jid, "approved")
    os.environ["FAKE_TOKEN_EXEC_X2"] = SECRET
    FakeLive.mode = "timeout"
    executor.publish_render(rid, aid)
    assert executor.publish_render(rid, second)["state"] == "blocked"


def test_no_publisher_assigned_blocks():
    jid, rid, aid = _setup("exec_nopub")
    db.execute("UPDATE desk_accounts SET publisher = NULL WHERE id = ?", aid)
    assert executor.publish_render(rid, aid)["state"] == "blocked"
    assert "fake_live" in pubs.names()


def test_pipeline_publishes_delivered_clip_to_one_eligible_handle_only():
    from hq.desk import pipeline
    jid, rid, aid = _setup("pipe_a")
    second = accounts.add("tiktok", "pipe_b", audience="US", followers=9000, verified=True, linked_clipping=True)
    publishing.set_route(second, publisher="fake_live", method="public_direct", permission="approved")
    accounts.set_campaign_status(second, jid, "approved")
    os.environ["FAKE_TOKEN_PIPE_B"] = SECRET
    db.execute("UPDATE desk_renders SET status = 'delivered', delivered_path = '/tmp/pkg' WHERE id = ?", rid)
    x = db.rows("SELECT * FROM desk_renders WHERE id = ?", rid)[0]
    assert pipeline._publish(jid, x) is True
    assert pipeline._publish(jid, x) is False                          # second pass does nothing
    posts = db.rows("SELECT account_id FROM desk_publish_jobs WHERE render_id = ?", rid)
    assert len(posts) == 1 and CALLS["publish"] == 1                   # one handle per clip: the higher-follower account


def test_pipeline_leaves_package_and_says_why_when_no_handle_is_ready():
    from hq.desk import pipeline
    jid, rid, aid = _setup("pipe_paused", permission="paused")
    db.execute("UPDATE desk_renders SET status = 'delivered', delivered_path = '/tmp/pkg2' WHERE id = ?", rid)
    x = db.rows("SELECT * FROM desk_renders WHERE id = ?", rid)[0]
    assert pipeline._publish(jid, x) is False and CALLS["publish"] == 0
    assert any(n["kind"] == "publish" and "paused" in n["text"] for n in store.job(jid)["needs"])
