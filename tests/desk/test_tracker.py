import pytest

from hq import db
from hq.desk import store, tracker

from .op_helpers import make_job, make_render

BRIEF = dict(deadline="2026-12-20T07:59:00+00:00", timezone="America/Los_Angeles", submit_window_hours=48)


@pytest.fixture
def env(tmp_path):
    db.init()
    store.init()
    mp4 = tmp_path / "a.mp4"
    mp4.write_bytes(b"x" * 50)
    j = make_job(**BRIEF)
    return j, make_render(j, mp4)


URL = "https://www.tiktok.com/@chad/video/7312345678901234567"


def test_deadline_is_window_from_actual_post_time(env):
    j, r = env
    out = tracker.record_post(r, URL, "2026-12-10T12:00:00+00:00")
    assert out["submit_by"] == "2026-12-12T12:00:00+00:00"          # 48h after the real post, before the campaign deadline
    assert any(n["id"] == f"submit-{r}" for n in store.job(j)["needs"])


def test_campaign_deadline_caps_window(env):
    _, r = env
    out = tracker.record_post(r, URL, "2026-12-19T12:00:00+00:00")
    assert out["submit_by"] == "2026-12-20T07:59:00+00:00"          # window would run past the deadline


def test_naive_post_time_uses_brief_timezone(env):
    _, r = env
    out = tracker.record_post(r, URL, "2026-12-10 09:00:00")        # 09:00 Los Angeles = 17:00 UTC
    assert out["posted_at"] == "2026-12-10T17:00:00+00:00"
    assert out["submit_by"] == "2026-12-12T17:00:00+00:00"


@pytest.mark.parametrize("url", ["http://tiktok.com/@a/video/1", "https://example.com/@a/video/1", "https://www.tiktok.com/@a",
                                 "not a url", "https://www.youtube.com/", "https://www.tiktok.com/discover"])
def test_bad_urls_rejected(env, url):
    with pytest.raises(ValueError):
        tracker.record_post(env[1], url)


def test_platform_mismatch_and_good_urls():
    assert tracker.platform_of_url("https://www.instagram.com/reel/Cabc123xyz/") == "instagram"
    assert tracker.platform_of_url("https://www.youtube.com/shorts/abcdEFG1234") == "youtube"
    assert tracker.platform_of_url("https://youtu.be/abcdEFG1234") == "youtube"
    assert tracker.platform_of_url("https://vm.tiktok.com/ZMabcdef/") == "tiktok"


def test_wrong_platform_link_refused(env):
    with pytest.raises(ValueError, match="instagram link"):
        tracker.record_post(env[1], "https://www.instagram.com/reel/Cabc123xyz/")


def test_state_flow_and_hours_left(env):
    j, r = env
    tracker.record_post(r, URL, "2026-12-10T12:00:00+00:00")
    tracker.record_post(r, URL, "2026-12-10T12:00:00+00:00")        # same link again does not duplicate
    s = tracker.submission_status(j, now="2026-12-11T12:00:00+00:00")
    assert len(s) == 1 and s[0]["state"] == "posted" and s[0]["hours_left"] == 24.0
    tracker.mark_submitted(j, evidence="confirmation.png")
    assert tracker.submission_status(j)[0]["state"] == "submitted"
    assert not [n for n in store.job(j)["needs"] if n["id"].startswith("submit-")]
    tracker.mark_accepted(j)
    assert tracker.submission_status(j)[0]["state"] == "accepted"


def test_estimated_and_paid_separate_and_paid_needs_evidence(env):
    j, r = env
    tracker.record_post(r, URL, "2026-12-10T12:00:00+00:00")
    tracker.record_earning(j, "earned_est", 12.5)
    with pytest.raises(ValueError, match="evidence"):
        tracker.record_earning(j, "paid", 10)
    with pytest.raises(ValueError):
        tracker.record_earning(j, "paid", 10, "   ")
    with pytest.raises(ValueError):
        tracker.record_earning(j, "bonus", 1, "x")
    with pytest.raises(ValueError):
        tracker.record_earning(j, "earned_est", -3)
    tracker.record_earning(j, "paid", 8, "payout-screenshot.png")
    row = tracker.submission_status(j)[0]
    assert row["est"] == 12.5 and row["paid"] == 8
    assert tracker.totals(j) == {"earned_est": 12.5, "paid": 8.0}
    text = tracker.handoff(j, now="2026-12-11T12:00:00+00:00")
    assert URL in text and "yourself" in text and "estimated" in text and "$12.50" in text and "$8.00" in text
    assert "PST" in text and "24.0 hours left" in text
