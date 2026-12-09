"""Instagram publisher and per-handle connect, with a fake http (no network)."""

import pytest

from hq import instagram_auth as ia
from hq.desk.publishers import Attempt, PreSendError, ProviderUnknown, Result
from hq.desk.publishers.instagram import InstagramGraph

TOK = "SECRET-TOKEN-ONE-1234567890"
ACC = {"handle": "gwill.cuts", "platform": "instagram"}


class Resp:
    def __init__(self, data):
        self.data = data
        self.status_code = 200

    def json(self):
        return self.data


class Fake:
    """routes: list of (method, substring, response-or-exception-or-callable); first match wins, in order of use."""
    def __init__(self, *routes):
        self.routes, self.calls = list(routes), []

    def _do(self, method, url, **kw):
        self.calls.append((method, url, kw))
        for _i, (m, sub, out) in enumerate(self.routes):
            if m == method and sub in url:
                if isinstance(out, list):
                    out = out.pop(0) if len(out) > 1 else out[0]
                if isinstance(out, Exception):
                    raise out
                return Resp(out)
        raise AssertionError(f"unexpected {method} {url}")

    def get(self, url, **kw):
        return self._do("get", url, **kw)

    def post(self, url, **kw):
        return self._do("post", url, **kw)


@pytest.fixture(autouse=True)
def creds(monkeypatch):
    monkeypatch.setenv("IG_USER_ID_GWILL_CUTS", "111")
    monkeypatch.setenv("IG_ACCESS_TOKEN_GWILL_CUTS", TOK)
    monkeypatch.setenv("IG_USER_ID_OTHER", "222")
    monkeypatch.setenv("IG_ACCESS_TOKEN_OTHER", "OTHER-SECRET-TOKEN-999999")


@pytest.fixture
def clip(tmp_path):
    p = tmp_path / "c.mp4"
    p.write_bytes(b"x" * 100)
    return str(p)


def _pub(http):
    return InstagramGraph(http=http, sleep=lambda s: None)


def _attempt(clip, saved, **kw):
    return Attempt(pub_id=1, render_path=clip, caption="hi", account=ACC, platform="instagram",
                   checkpoint=saved.append, **kw)


# ---- auth --------------------------------------------------------------------------------------------------------------

def _fb(monkeypatch, pages):
    monkeypatch.setenv("IG_APP_ID", "app")
    monkeypatch.setenv("IG_APP_SECRET", "sec")
    saved = {}
    monkeypatch.setattr(ia.settings, "save", lambda v: saved.update(v) or list(v))

    def get(path, base=None, **p):
        return {"access_token": "LONG"} if path == "oauth/access_token" else {"data": pages}
    monkeypatch.setattr(ia, "_get", get)
    return saved


def _page(name, ig, user):
    return {"name": name, "access_token": f"PAGE-{name}", "instagram_business_account": {"id": ig, "username": user}}


def test_connect_picks_the_page_whose_instagram_matches(monkeypatch):
    saved = _fb(monkeypatch, [_page("A", "1", "first"), _page("B", "2", "Gwill.Cuts"), _page("C", "3", "third")])
    out = ia.connect("s" * 30, "@gwill.cuts")
    assert saved["IG_USER_ID_GWILL_CUTS"] == "2" and saved["IG_ACCESS_TOKEN_GWILL_CUTS"] == "PAGE-B"
    assert out["ig_user_id"] == "2" and "PAGE-B" not in str(out)


def test_connecting_account_two_keeps_account_one(monkeypatch):
    saved = _fb(monkeypatch, [_page("A", "1", "first"), _page("B", "2", "second")])
    ia.connect("s" * 30, "first")
    ia.connect("s" * 30, "second")
    assert saved["IG_USER_ID_FIRST"] == "1" and saved["IG_USER_ID_SECOND"] == "2"
    assert "IG_USER_ID_MAIN" not in saved


def test_handle_mismatch_blocks_and_names_what_was_seen(monkeypatch):
    saved = _fb(monkeypatch, [_page("A", "1", "first"), _page("B", "2", "second")])
    with pytest.raises(ia.InstagramError) as e:
        ia.connect("s" * 30, "nobody")
    assert "@nobody" in str(e.value) and "@first" in str(e.value) and "B" in str(e.value)
    assert not saved


def test_two_pages_matching_is_refused(monkeypatch):
    saved = _fb(monkeypatch, [_page("A", "1", "dup"), _page("B", "2", "dup")])
    with pytest.raises(ia.InstagramError, match="More than one"):
        ia.connect("s" * 30, "dup")
    assert not saved


def test_instagram_login_route_checks_identity(monkeypatch):
    saved = {}
    monkeypatch.setattr(ia.settings, "save", lambda v: saved.update(v) or list(v))
    monkeypatch.setattr(ia, "_get", lambda path, base=None, **p: {"user_id": "9", "username": "Zed"})
    out = ia.connect("t" * 30, "zed", ig_user_id="9")
    assert saved["IG_ACCESS_TOKEN_ZED"] == "t" * 30 and saved["IG_ROUTE_ZED"] == "instagram_login" and "t" * 30 not in str(out)
    with pytest.raises(ia.InstagramError):
        ia.connect("t" * 30, "someone_else", ig_user_id="9")


# ---- capability --------------------------------------------------------------------------------------------------------

def test_capability_needs_its_own_secrets_and_never_leaks():
    p = _pub(Fake())
    ok = p.capability(ACC)
    assert ok == {"method": "public_direct", "ready": True, "why": None}
    c = p.capability({"handle": "@brand_new", "platform": "instagram"})     # OTHER's secrets must not count
    assert c["method"] == "disconnected" and not c["ready"] and "brand_new" in c["why"]
    assert TOK not in str(c) and "OTHER-SECRET" not in str(c)


# ---- publish -----------------------------------------------------------------------------------------------------------

def _happy(extra=()):
    return Fake(("post", "/111/media_publish", {"id": "M1"}), ("post", "/111/media", {"id": "C1"}),
                ("post", "rupload", {"success": True}),
                ("get", "/C1", [{"status_code": "IN_PROGRESS"}, {"status_code": "FINISHED"}]),
                ("get", "/M1", {"permalink": "https://www.instagram.com/reel/abc/", "username": "gwill.cuts"}), *extra)


def test_publish_happy_path_checkpoints_before_processing(clip):
    http, saved = _happy(), []
    seen_at_poll = []
    orig = http.get

    def get(url, **kw):
        if url.endswith("/C1"):
            seen_at_poll.append(list(saved))
        return orig(url, **kw)
    http.get = get
    r = _pub(http).publish(_attempt(clip, saved))
    assert seen_at_poll[0] == ["C1"]                          # container already recorded when polling began
    assert saved == ["C1", "M1"]
    assert (r.state, r.platform_post_id, r.author_handle) == ("published", "M1", "gwill.cuts")
    assert r.permalink.endswith("/reel/abc/")
    assert not any(TOK in u for _, u, _ in http.calls)        # token travels in a header, never the URL


def test_network_timeout_after_container_is_unknown_with_checkpoint(clip):
    http = Fake(("post", "/111/media", {"id": "C1"}), ("post", "rupload", {"success": True}),
                ("get", "/C1", TimeoutError(f"read timed out {TOK}")))
    saved = []
    with pytest.raises(ProviderUnknown) as e:
        _pub(http).publish(_attempt(clip, saved))
    assert saved == ["C1"] and TOK not in str(e.value)


def test_processing_timeout_returns_processing_with_job_id(clip):
    http = Fake(("post", "/111/media", {"id": "C1"}), ("post", "rupload", {"success": True}),
                ("get", "/C1", {"status_code": "IN_PROGRESS"}))
    p = _pub(http)
    p.max_polls = 3
    r = p.publish(_attempt(clip, []))
    assert r.state == "processing" and r.provider_job_id == "C1"
    assert not any("media_publish" in u for _, u, _ in http.calls)


def test_missing_credentials_and_file_are_presend(clip, monkeypatch):
    with pytest.raises(PreSendError):
        _pub(Fake()).publish(Attempt(pub_id=1, render_path=clip, caption="", account={"handle": "ghost"}, platform="instagram"))
    with pytest.raises(PreSendError):
        _pub(Fake()).publish(_attempt("/nope.mp4", []))


def test_paid_partnership_label_stops_before_sending(clip):
    http = Fake()
    r = _pub(http).publish(_attempt(clip, [], disclosure={"required": True, "platform_label": "Paid partnership"}))
    assert r.state == "needs_steven" and "Paid partnership" in r.note and http.calls == []


def test_meta_rejection_is_failed_without_secrets(clip):
    http = Fake(("post", "/111/media", {"error": {"message": f"bad token {TOK}", "code": 190}}))
    r = _pub(http).publish(_attempt(clip, []))
    assert r.state == "failed" and TOK not in r.note


# ---- reconcile / verify ------------------------------------------------------------------------------------------------

def test_reconcile_never_publishes_and_reads_each_state():
    for status, state in (("IN_PROGRESS", "processing"), ("FINISHED", "processing"), ("ERROR", "failed")):
        http = Fake(("get", "/C1", {"status_code": status, "status": "x"}))
        assert _pub(http).reconcile("C1", ACC).state == state
        assert all(m == "get" and "media_publish" not in u for m, u, _ in http.calls)
    http = Fake(("get", "/M1", {"permalink": "https://www.instagram.com/reel/abc/", "username": "gwill.cuts"}))
    http.routes.insert(0, ("get", "/M1", [{"error": {"message": "Tried accessing nonexisting field (status_code)", "code": 100}},
                                           {"permalink": "https://www.instagram.com/reel/abc/", "username": "gwill.cuts"}]))
    r = _pub(http).reconcile("M1", ACC)
    assert r.state == "published" and r.author_handle == "gwill.cuts" and r.permalink


def test_reconcile_absent_only_when_meta_says_so_with_a_good_token():
    gone = {"error": {"message": "Object with ID 'C9' does not exist", "code": 100, "error_subcode": 33}}
    http = Fake(("get", "/C9", gone), ("get", "/111", {"username": "gwill.cuts"}))
    assert _pub(http).reconcile("C9", ACC).absent is True
    http = Fake(("get", "/C9", gone), ("get", "/111", {"error": {"message": "expired", "code": 190}}))
    assert _pub(http).reconcile("C9", ACC).absent is False
    http = Fake(("get", "/C9", TimeoutError()))
    r = _pub(http).reconcile("C9", ACC)
    assert r.absent is False and r.state == "unknown"


def test_verify_rejects_another_username_and_missing_link():
    link = "https://www.instagram.com/reel/abc/"
    res = Result(state="published", platform_post_id="M1")
    assert _pub(Fake(("get", "/M1", {"permalink": link, "username": "GWILL.cuts"}))).verify(res, ACC)["ok"] is True
    bad = _pub(Fake(("get", "/M1", {"permalink": link, "username": "someone_else"}))).verify(res, ACC)
    assert bad["ok"] is False and "someone_else" in bad["why"]
    assert _pub(Fake(("get", "/M1", {"username": "gwill.cuts"}))).verify(res, ACC)["ok"] is False


def test_secrets_never_in_unknown_or_error_text(clip):
    http = Fake(("post", "/111/media", ConnectionError(f"https://x?access_token={TOK}")))
    with pytest.raises(ProviderUnknown) as e:
        _pub(http).publish(_attempt(clip, []))
    assert TOK not in str(e.value)
