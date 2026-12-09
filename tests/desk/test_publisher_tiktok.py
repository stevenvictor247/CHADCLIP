"""TikTok routes: signed media links, Buffer (fake http), the Metricool operator hand-off, and the manual adapter."""

import json

import pytest

from hq.desk import media_url, store
from hq.desk import publishers as pubs
from hq.desk.publishers import metricool
from hq.desk.publishers.base import Attempt, PreSendError, ProviderUnknown, Result

TOKEN = "buf_SECRET_TOKEN_98765"
ACCT = {"id": 1, "platform": "tiktok", "handle": "gwill.cuts", "channel_id": "ch1", "publisher": "buffer"}
LINK = "https://www.tiktok.com/@gwill.cuts/video/7123456789012345678"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    store.init()
    monkeypatch.setenv("BUFFER_TOKEN", TOKEN)
    monkeypatch.setenv("HQ_PUBLIC_BASE_URL", "https://tunnel.example.com")
    monkeypatch.delenv("HQ_MEDIA_SIGNING_KEY", raising=False)
    store.desk_dir("buffer").joinpath("channels.json").unlink(missing_ok=True)


@pytest.fixture
def clip():
    d = store.desk_dir("renders", 9001)
    p = d / "clip.mp4"
    p.write_bytes(b"video-bytes-1")
    return p


# ---- media_url ---------------------------------------------------------------------------------------------------------

def test_media_roundtrip_and_url(clip):
    tok, path = media_url.issue(clip)
    assert path.endswith(".mp4") and media_url.resolve(tok) == clip.resolve()
    assert media_url.resolve(tok + ".mp4") == clip.resolve()
    assert media_url.public_url(tok).startswith("https://tunnel.example.com/desk/media/")


def test_media_tamper_expiry_change_rejected(clip):
    tok, _ = media_url.issue(clip)
    payload, sig = tok.split(".")
    assert media_url.resolve(payload + "." + sig[:-2] + "AA") is None
    assert media_url.resolve(payload[:-2] + "AA." + sig) is None
    assert media_url.resolve("garbage") is None
    assert media_url.resolve(media_url.issue(clip, ttl_seconds=-1)[0]) is None
    clip.write_bytes(b"video-bytes-CHANGED")
    assert media_url.resolve(tok) is None


def test_media_only_renders_and_never_fixtures(tmp_path):
    outside = tmp_path / "x.mp4"
    outside.write_bytes(b"x")
    with pytest.raises(PreSendError):
        media_url.issue(outside)
    fx = store.desk_dir("renders", "fixture-1") / "a.mp4"
    fx.write_bytes(b"x")
    with pytest.raises(PreSendError):
        media_url.issue(fx)


def test_media_requires_public_base(monkeypatch):
    monkeypatch.delenv("HQ_PUBLIC_BASE_URL")
    with pytest.raises(PreSendError, match="HQ_PUBLIC_BASE_URL"):
        media_url.public_url("t")
    monkeypatch.setenv("HQ_PUBLIC_BASE_URL", "http://insecure.example.com")
    with pytest.raises(PreSendError):
        media_url.public_url("t")


# ---- fake Buffer ---------------------------------------------------------------------------------------------------------

class Resp:
    def __init__(self, body, status=200):
        self._b, self.status_code = body, status

    def json(self):
        return self._b


class FakeBuffer:
    def __init__(self):
        self.calls = []
        self.channel = {"id": "ch1", "name": "gwill.cuts", "displayName": "G", "service": "tiktok",
                        "externalLink": "https://www.tiktok.com/@gwill.cuts", "organizationId": "org1",
                        "isDisconnected": False, "isLocked": False}
        self.post_status = ["scheduled", "sent"]
        self.post = {"id": "p1", "channelId": "ch1", "externalLink": LINK, "error": None}
        self.fail_on = None
        self.created = 0

    def post_(self, url, headers=None, json=None, timeout=None):
        self.calls.append((url, json))
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        if "uploads/url" in url:
            return Resp({"id": "a1", "status": "ready"})
        q = json["query"]
        if self.fail_on and self.fail_on in q:
            raise TimeoutError("read timed out")
        if "createPost" in q:
            self.created += 1
            return Resp({"data": {"createPost": {"post": {"id": "p1", "status": "scheduled"}}}})
        if "channel(" in q:
            return Resp({"data": {"channel": self.channel}})
        if "post(input" in q:
            st = self.post_status.pop(0) if len(self.post_status) > 1 else self.post_status[0]
            return Resp({"data": {"post": {**self.post, "status": st}}})
        return Resp({"data": {}})

    post = post_


def _mk(fb):
    from hq.desk.publishers.buffer import Buffer
    return Buffer(http=type("H", (), {"post": staticmethod(fb.post_)}), sleep=lambda s: None)


def attempt(clip, checkpoints, disclosure=None, media=True, handle="gwill.cuts"):
    a = dict(ACCT, handle=handle)
    return Attempt(pub_id=5, render_path=str(clip), caption="Great clip #AuroraClips", account=a, platform="tiktok",
                   disclosure=disclosure or {}, media_url=(lambda: "https://tunnel.example.com/desk/media/t.mp4") if media else None,
                   checkpoint=checkpoints.append)


def verified(b):
    r = b.verify_channel(ACCT)
    assert r["ok"], r
    return b


def test_capability_needs_token_channel_and_verified_identity():
    fb = FakeBuffer()
    b = _mk(fb)
    assert b.capability(ACCT)["ready"] is False and "verify_channel" in b.capability(ACCT)["why"]
    assert b.capability({**ACCT, "channel_id": None})["ready"] is False
    verified(b)
    assert b.capability(ACCT)["ready"] is True and b.capability(ACCT)["method"] == "public_direct"
    assert b.capability({**ACCT, "handle": "someone.else"})["ready"] is False      # identity is per handle
    assert b.capability({**ACCT, "channel_id": "ch2"})["ready"] is False


def test_capability_no_token(monkeypatch):
    monkeypatch.delenv("BUFFER_TOKEN")
    assert _mk(FakeBuffer()).capability(ACCT)["ready"] is False


def test_channel_handle_mismatch_blocks(clip):
    fb = FakeBuffer()
    fb.channel.update(name="other.person", displayName="Other", externalLink="https://www.tiktok.com/@other.person")
    b = _mk(fb)
    r = b.verify_channel(ACCT)
    assert r["ok"] is False and "other.person" in r["why"]
    assert b.capability(ACCT)["ready"] is False
    with pytest.raises(PreSendError):
        b.publish(attempt(clip, []))
    assert fb.created == 0


def test_channel_wrong_service_or_disconnected():
    fb = FakeBuffer()
    fb.channel["service"] = "instagram"
    assert _mk(fb).verify_channel(ACCT)["ok"] is False
    fb.channel.update(service="tiktok", isDisconnected=True)
    assert _mk(fb).verify_channel(ACCT)["ok"] is False


def test_publish_checkpoints_before_polling_and_publishes(clip):
    fb = FakeBuffer()
    b = verified(_mk(fb))
    cps = []
    seen_at_cp = []
    orig = fb.post_

    def spy(url, headers=None, json=None, timeout=None):
        if json and "post(input" in json.get("query", ""):
            seen_at_cp.append(list(cps))
        return orig(url, headers=headers, json=json, timeout=timeout)
    fb.post_ = spy
    b = _mk(fb)
    res = b.publish(attempt(clip, cps))
    assert cps == ["pending:5", "p1"]
    assert all("p1" in s for s in seen_at_cp)             # the post id was recorded before any status poll
    assert res.state == "published" and res.permalink == LINK and res.author_handle == "gwill.cuts"
    assert fb.created == 1
    v = b.verify(res, ACCT)
    assert v["ok"] and v["permalink"] == LINK


def test_disclosure_required_sets_branded_content(clip):
    fb = FakeBuffer()
    b = verified(_mk(fb))
    b.publish(attempt(clip, [], disclosure={"required": True, "platform_label": "Paid partnership"}))
    mutation = next(j["query"] for _, j in fb.calls if j and "createPost" in j.get("query", ""))
    assert "isBrandedContent: true" in mutation


def test_disclosure_unsupported_sends_nothing(clip):
    fb = FakeBuffer()
    b = verified(_mk(fb))
    n = len(fb.calls)
    res = b.publish(attempt(clip, [], disclosure={"required": True, "platform_label": "Gifted product toggle"}))
    assert res.state == "needs_steven" and len(fb.calls) == n


def test_timeout_after_accepted_post_is_provider_unknown(clip):
    fb = FakeBuffer()
    b = verified(_mk(fb))
    fb.fail_on = "post(input"
    cps = []
    with pytest.raises(ProviderUnknown) as e:
        b.publish(attempt(clip, cps))
    assert cps[-1] == "p1" and TOKEN not in str(e.value)
    assert fb.created == 1


def test_timeout_on_createpost_is_unknown_with_pending_marker(clip):
    fb = FakeBuffer()
    b = verified(_mk(fb))
    fb.fail_on = "createPost"
    cps = []
    with pytest.raises(ProviderUnknown):
        b.publish(attempt(clip, cps))
    assert cps == ["pending:5"]


def test_no_public_url_is_presend(clip, monkeypatch):
    fb = FakeBuffer()
    b = verified(_mk(fb))
    with pytest.raises(PreSendError):
        b.publish(attempt(clip, [], media=False))
    assert fb.created == 0


def test_reconcile_never_posts_and_absent_only_on_not_found():
    fb = FakeBuffer()
    b = verified(_mk(fb))
    r = b.reconcile("p1", ACCT)
    assert r.state == "processing" or r.state == "published"
    assert fb.created == 0 and not any("mutation" in (j or {}).get("query", "") for _, j in fb.calls if "uploads" not in _)
    orig = fb.post_

    def nf(url, headers=None, json=None, timeout=None):
        return Resp({"data": None, "errors": [{"message": "nope", "extensions": {"code": "NOT_FOUND"}}]})
    fb.post_ = nf
    assert _mk(fb).reconcile("p1", ACCT).absent is True

    def boom(url, headers=None, json=None, timeout=None):
        raise ConnectionError("down")
    fb.post_ = boom
    assert _mk(fb).reconcile("p1", ACCT).absent is False
    fb.post_ = orig


def test_verify_rejects_wrong_handle_and_non_tiktok_link():
    b = _mk(FakeBuffer())
    other = Result(state="published", permalink="https://www.tiktok.com/@someone/video/7123456789012345678", provider_job_id="p1")
    assert b.verify(other, ACCT)["ok"] is False
    assert b.verify(Result(state="published", permalink="https://example.com/x"), ACCT)["ok"] is False
    assert b.verify(Result(state="published"), ACCT)["ok"] is False


# ---- Metricool operator hand-off ------------------------------------------------------------------------------------------

def test_metricool_handoff_and_reconcile(clip):
    m = pubs.get("metricool")
    acct = {**ACCT, "publisher": "metricool", "channel_id": "brand-77"}
    assert m.capability(acct)["method"] == "inbox_draft" and m.capability(acct)["ready"]
    assert m.capability({**acct, "channel_id": None})["ready"] is False
    cps = []
    att = Attempt(pub_id=31, render_path=str(clip), caption="cap", account=acct, platform="tiktok",
                  disclosure={"required": True, "platform_label": "Paid partnership"},
                  media_url=lambda: "https://tunnel.example.com/desk/media/t.mp4", checkpoint=cps.append)
    res = m.publish(att)
    assert res.state == "processing" and res.provider_job_id == "operator:31" and cps == ["operator:31"]
    doc = json.loads((store.desk_dir("operator-queue") / "metricool-31.json").read_text())
    assert doc["brand_id"] == "brand-77" and doc["handle"] == "gwill.cuts" and doc["disclosure"]["required"]
    assert m.reconcile("operator:31", acct).state == "processing"
    metricool.record_outcome(31, "published", permalink=LINK, author_handle="gwill.cuts")
    r = m.reconcile("operator:31", acct)
    assert r.state == "published" and m.verify(r, acct)["ok"]
    assert m.reconcile("operator:999", acct).absent is True
    bad = Result(state="published", permalink=LINK, author_handle="intruder")
    assert m.verify(bad, acct)["ok"] is False
    m.publish(att)                                        # a repeat never overwrites the recorded outcome
    assert m.reconcile("operator:31", acct).state == "published"


# ---- manual -------------------------------------------------------------------------------------------------------------------

def test_manual_publish_and_verify(clip):
    m = pubs.get("manual")
    assert m.capability(ACCT)["method"] == "manual"
    res = m.publish(Attempt(pub_id=1, render_path=str(clip), caption="my caption", account=ACCT, platform="tiktok"))
    assert res.state == "needs_steven" and str(clip) in res.note and "my caption" in res.note and "@gwill.cuts" in res.note
    ok = m.verify(Result(state="published", permalink=LINK), ACCT)
    assert ok["ok"] and ok["author"] == "gwill.cuts"
    assert not m.verify(Result(state="published", permalink="https://www.tiktok.com/@other/video/7123456789012345678"), ACCT)["ok"]
    assert not m.verify(Result(state="published", permalink="https://www.instagram.com/reel/abc123/"), ACCT)["ok"]
    assert not m.verify(Result(state="published", permalink="not a url"), ACCT)["ok"]


# ---- secrets ---------------------------------------------------------------------------------------------------------------------

def test_no_secrets_in_outputs(clip):
    fb = FakeBuffer()
    b = verified(_mk(fb))
    res = b.publish(attempt(clip, []))
    blob = json.dumps([res.__dict__, b.capability(ACCT), b.verify(res, ACCT)])
    blob += (store.desk_dir("buffer") / "channels.json").read_text()
    assert TOKEN not in blob
    tok, path = media_url.issue(clip)
    assert TOKEN not in tok + path
