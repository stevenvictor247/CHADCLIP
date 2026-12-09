"""X publisher: fake HTTP only, no network."""

import json
import os

import pytest

from hq import db
from hq.desk import store, xcost
from hq.desk.publishers import base
from hq.desk.publishers import x as xmod
from hq.desk.publishers.base import Attempt, PreSendError, ProviderUnknown

SECRETS = ("tok-access-AAA", "tok-refresh-RRR", "client-secret-SSS", "new-access-NNN", "new-refresh-NNN")


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._b = status, body if body is not None else {}
        self.text = json.dumps(self._b)

    def json(self):
        return self._b


class FakeHttp:
    """Scripted responses keyed by 'METHOD path'; every call is recorded in order."""

    def __init__(self, routes=None, raise_on=None):
        self.calls, self.routes, self.raise_on = [], routes or {}, raise_on

    def _do(self, method, url, **kw):
        path = url.replace("https://api.x.com", "")
        key = f"{method} {path.split('?')[0]}"
        self.calls.append((key, kw))
        if self.raise_on and self.raise_on in key:
            raise TimeoutError("read timed out tok-access-AAA")
        v = self.routes.get(key)
        if callable(v):
            return v(kw)
        if isinstance(v, list):
            return v.pop(0) if len(v) > 1 else v[0]
        return v if v is not None else Resp(404, {})

    def post(self, url, **kw):
        return self._do("POST", url, **kw)

    def get(self, url, **kw):
        return self._do("GET", url, **kw)

    def keys(self):
        return [c[0] for c in self.calls]


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    db.init()
    store.init()
    xcost.init()
    db.execute("DELETE FROM desk_x_usage")
    for k in list(os.environ):
        if k.startswith("X_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("X_CLIENT_ID", "cid")
    monkeypatch.setenv("X_CLIENT_SECRET", "client-secret-SSS")
    monkeypatch.setenv("X_MONTHLY_CAP_USD", "10")
    saved = {}

    def fake_save(values):
        saved.update(values)
        for k, v in values.items():
            monkeypatch.setenv(k, v)
    monkeypatch.setattr(xmod, "_save", fake_save)
    monkeypatch.setattr(xmod, "CHUNK", 10)
    return saved


def connect(monkeypatch, handle="gwill_cuts", access="tok-access-AAA"):
    k = xmod._keys(handle)
    monkeypatch.setenv(k["access"], access)
    monkeypatch.setenv(k["refresh"], "tok-refresh-RRR")
    monkeypatch.setenv(k["user"], "42")


def acct(handle="gwill_cuts", **kw):
    return {"id": 1, "platform": "x", "handle": handle, "label": "Game clips", "notes": None, **kw}


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "clip.mp4"
    p.write_bytes(b"x" * 25)   # 3 chunks of 10
    return str(p)


def pub(http):
    p = xmod.XPublisher(http=http)
    p.sleep = lambda s: None
    return p


def happy_routes(author="gwill_cuts", tid="900", media="m1", fin=None, tweets=None):
    return {
        "POST /2/media/upload/initialize": Resp(200, {"data": {"id": media, "media_key": f"7_{media}"}}),
        f"POST /2/media/upload/{media}/append": Resp(200, {}),
        f"POST /2/media/upload/{media}/finalize": fin or Resp(200, {"data": {"processing_info": {"state": "pending", "check_after_secs": 1}}}),
        "GET /2/media/upload": [Resp(200, {"data": {"processing_info": {"state": "in_progress"}}}),
                                Resp(200, {"data": {"processing_info": {"state": "succeeded"}}})],
        "POST /2/tweets": tweets or Resp(201, {"data": {"id": tid, "text": "hi"}}),
        f"GET /2/tweets/{tid}": Resp(200, {"data": {"id": tid, "author_id": "42"},
                                           "includes": {"users": [{"id": "42", "username": author}], "media": [{"type": "video"}]}}),
    }


def attempt(video, log, handle="gwill_cuts", caption="Great play"):
    return Attempt(pub_id=7, render_path=video, caption=caption, account=acct(handle), platform="x",
                   checkpoint=lambda j: log.append(j))


# ---- connect -----------------------------------------------------------------------------------------------------------

def test_connect_url_is_pkce_with_scopes():
    c = pub(FakeHttp()).connect_url("@gwill_cuts")
    assert "code_challenge_method=S256" in c["url"] and "media.write" in c["url"] and "offline.access" in c["url"]
    assert c["verifier"] and c["state"]


def test_handle_mismatch_saves_nothing(env):
    http = FakeHttp({"POST /2/oauth2/token": Resp(200, {"access_token": "new-access-NNN", "refresh_token": "new-refresh-NNN"}),
                     "GET /2/users/me": Resp(200, {"data": {"id": "5", "username": "someone_else"}}),
                     "POST /2/oauth2/revoke": Resp(200, {})})
    with pytest.raises(PreSendError) as e:
        pub(http).exchange_code("@gwill_cuts", "code", "ver")
    assert env == {}
    assert not any(s in str(e.value) for s in SECRETS)


def test_exchange_saves_per_handle_when_match(env):
    http = FakeHttp({"POST /2/oauth2/token": Resp(200, {"access_token": "new-access-NNN", "refresh_token": "new-refresh-NNN"}),
                     "GET /2/users/me": Resp(200, {"data": {"id": "5", "username": "GWILL_cuts"}})})
    out = pub(http).exchange_code("@gwill_cuts", "code", "ver")
    assert env == {"X_ACCESS_TOKEN_GWILL_CUTS": "new-access-NNN", "X_REFRESH_TOKEN_GWILL_CUTS": "new-refresh-NNN", "X_USER_ID_GWILL_CUTS": "5"}
    assert out["user_id"] == "5" and "new-access-NNN" not in json.dumps(out)


def test_token_isolation_and_capability(monkeypatch):
    p = pub(FakeHttp())
    connect(monkeypatch, "gwill_cuts")
    assert p.capability(acct("gwill_cuts"))["ready"]
    other = p.capability(acct("other_acct"))
    assert not other["ready"] and "other_acct" in other["why"]
    monkeypatch.delenv("X_MONTHLY_CAP_USD")
    c = p.capability(acct("gwill_cuts"))
    assert not c["ready"] and "cap" in c["why"].lower()
    monkeypatch.setenv("X_MONTHLY_CAP_USD", "10")
    assert p.capability(acct("gwill_cuts"))["distinct_purpose"] == "Game clips"


def test_publish_uses_only_its_own_handles_token(monkeypatch, video):
    connect(monkeypatch, "gwill_cuts", access="tok-access-AAA")
    connect(monkeypatch, "other_acct", access="tok-access-OTHER")
    http = FakeHttp(happy_routes())
    pub(http).publish(attempt(video, []))
    assert {c[1]["headers"]["Authorization"] for c in http.calls} == {"Bearer tok-access-AAA"}


# ---- publish ---------------------------------------------------------------------------------------------------------------

def test_upload_checkpoint_then_post_order_and_tweet_checkpoint_before_author_lookup(monkeypatch, video):
    connect(monkeypatch)
    events = []
    http = FakeHttp(happy_routes())
    orig = http._do
    http._do = lambda m, u, **kw: (events.append(f"{m} {u.split('.com')[1].split('?')[0]}"), orig(m, u, **kw))[1]
    a = attempt(video, [])
    a.checkpoint = lambda j: events.append("CP " + j)
    r = pub(http).publish(a)
    assert r.state == "published" and r.platform_post_id == "900" and r.author_handle == "gwill_cuts"
    assert r.permalink == "https://x.com/gwill_cuts/status/900"
    i = events.index
    assert i("POST /2/media/upload/initialize") < i("CP media:m1") < i("POST /2/media/upload/m1/append")
    assert events.count("POST /2/media/upload/m1/append") == 3
    assert i("GET /2/media/upload") < i("CP ready:m1") < i("POST /2/tweets")   # polled to success before posting
    assert i("POST /2/tweets") < i("CP tweet:900") < i("GET /2/tweets/900")
    body = [c for c in http.calls if c[0] == "POST /2/tweets"][0][1]["json"]
    assert body == {"text": "Great play", "media": {"media_ids": ["m1"]}}


def test_timeout_after_post_created_is_unknown_with_checkpoint(monkeypatch, video):
    connect(monkeypatch)
    log = []
    http = FakeHttp(happy_routes(), raise_on="GET /2/tweets/900")
    with pytest.raises(ProviderUnknown) as e:
        pub(http).publish(attempt(video, log))
    assert log[-1] == "tweet:900"
    assert "tok-access-AAA" not in str(e.value)


def test_timeout_sending_post_is_unknown_not_failed(monkeypatch, video):
    connect(monkeypatch)
    log = []
    with pytest.raises(ProviderUnknown):
        pub(FakeHttp(happy_routes(), raise_on="POST /2/tweets")).publish(attempt(video, log))
    assert log[-1] == "ready:m1"


def test_processing_failure_posts_nothing(monkeypatch, video):
    connect(monkeypatch)
    routes = happy_routes(fin=Resp(200, {"data": {"processing_info": {"state": "failed", "error": {"message": "bad codec"}}}}))
    http = FakeHttp(routes)
    r = pub(http).publish(attempt(video, []))
    assert r.state == "failed" and "POST /2/tweets" not in http.keys()


def test_caption_over_limit_and_premium_limit(monkeypatch, video):
    connect(monkeypatch)
    http = FakeHttp(happy_routes())
    with pytest.raises(PreSendError):
        pub(http).publish(attempt(video, [], caption="a" * 281))
    assert http.calls == []
    a = attempt(video, [], caption="a" * 281)
    a.account["notes"] = "premium, char limit: 4000"
    assert pub(FakeHttp(happy_routes())).publish(a).state == "published"


def test_401_refreshes_once_and_saves_new_token(monkeypatch, video, env):
    connect(monkeypatch)
    routes = happy_routes()
    routes["POST /2/media/upload/initialize"] = [Resp(401, {}), Resp(200, {"data": {"id": "m1"}})]
    routes["POST /2/oauth2/token"] = Resp(200, {"access_token": "new-access-NNN", "refresh_token": "new-refresh-NNN"})
    assert pub(FakeHttp(routes)).publish(attempt(video, [])).state == "published"
    assert env["X_ACCESS_TOKEN_GWILL_CUTS"] == "new-access-NNN" and env["X_REFRESH_TOKEN_GWILL_CUTS"] == "new-refresh-NNN"


# ---- reconcile / verify ------------------------------------------------------------------------------------------------------

def test_reconcile_never_posts(monkeypatch):
    connect(monkeypatch)
    http = FakeHttp({"GET /2/tweets/900": Resp(404, {}), "GET /2/users/42/tweets": Resp(200, {"data": []}),
                     "GET /2/tweets/901": Resp(200, {"data": {"id": "901", "author_id": "42"}, "includes": {"users": [{"id": "42", "username": "gwill_cuts"}]}})})
    p = pub(http)
    assert p.reconcile("tweet:900", acct()).absent is True
    assert p.reconcile("tweet:901", acct()).state == "published"
    r = p.reconcile("ready:m1", acct())
    assert r.state == "unknown" and r.absent is False
    assert p.reconcile("media:m1", acct()).absent is True
    assert all(m == "GET" for m, _ in (k.split(" ", 1) for k in http.keys()))


def test_reconcile_not_absent_on_server_error_or_timeout(monkeypatch):
    connect(monkeypatch)
    assert pub(FakeHttp({"GET /2/tweets/900": Resp(503, {})})).reconcile("tweet:900", acct()).absent is False
    assert pub(FakeHttp(raise_on="GET")).reconcile("tweet:900", acct()).absent is False


def test_reconcile_finds_post_by_media_key(monkeypatch):
    connect(monkeypatch)
    http = FakeHttp({"GET /2/users/42/tweets": Resp(200, {"data": [{"id": "77", "attachments": {"media_keys": ["7_m1"]}}]})})
    r = pub(http).reconcile("ready:m1", acct())
    assert r.state == "published" and r.platform_post_id == "77"


def test_verify_checks_author_and_video(monkeypatch):
    connect(monkeypatch)
    r = base.Result("published", "tweet:900", "900")
    ok = pub(FakeHttp(happy_routes())).verify(r, acct())
    assert ok["ok"] and ok["author"] == "gwill_cuts"
    bad = pub(FakeHttp(happy_routes(author="intruder"))).verify(r, acct())
    assert not bad["ok"] and "intruder" in bad["why"]
    novid = happy_routes()
    novid["GET /2/tweets/900"] = Resp(200, {"data": {"id": "900", "author_id": "42"}, "includes": {"users": [{"id": "42", "username": "gwill_cuts"}]}})
    assert pub(FakeHttp(novid)).verify(r, acct())["why"] == "the post has no video"


# ---- cost ------------------------------------------------------------------------------------------------------------------

def test_estimate_url_surcharge_and_warning():
    plain = xcost.estimate_cost("nice clip", True, False)
    link = xcost.estimate_cost("nice clip https://x.co/a", True)
    assert link["parts"]["post"] == 0.2 and plain["parts"]["post"] == 0.015
    assert round(link["usd"] - plain["usd"], 3) == 0.185 and link["warnings"] and not plain["warnings"]


def test_no_cap_blocks_publish(monkeypatch, video):
    connect(monkeypatch)
    monkeypatch.delenv("X_MONTHLY_CAP_USD")
    http = FakeHttp(happy_routes())
    with pytest.raises(PreSendError):
        pub(http).publish(attempt(video, []))
    assert http.calls == []


def test_cap_enforced_including_url_surcharge(monkeypatch, video):
    connect(monkeypatch)
    plain = xcost.estimate_cost("Great play", True, False, 25)["usd"]
    link = xcost.estimate_cost("Great play https://example.com/x", True, None, 25)["usd"]
    monkeypatch.setenv("X_MONTHLY_CAP_USD", str(round(plain + 0.01, 4)))
    pub(FakeHttp(happy_routes())).publish(attempt(video, []))   # fits
    xcost.record("gwill_cuts", 0, kind="adjust")
    db.execute("DELETE FROM desk_x_usage")
    http = FakeHttp(happy_routes())
    with pytest.raises(PreSendError) as e:
        pub(http).publish(attempt(video, [], caption="Great play https://example.com/x"))   # surcharge pushes it over
    assert http.calls == [] and link > plain
    assert "cap" in str(e.value).lower()


def test_usage_summary_visible(monkeypatch, video):
    connect(monkeypatch)
    pub(FakeHttp(happy_routes())).publish(attempt(video, []))
    s = xcost.usage_summary()
    assert s["cap"] == 10 and s["spent"] > 0 and s["remaining"] == round(10 - s["spent"], 4)
    assert s["per_handle"]["gwill_cuts"]["posts"] == 1


def test_second_publish_stops_when_cap_used_up(monkeypatch, video):
    connect(monkeypatch)
    one = xcost.estimate_cost("Great play", True, False, 25)["usd"]
    monkeypatch.setenv("X_MONTHLY_CAP_USD", str(one * 1.5))
    pub(FakeHttp(happy_routes())).publish(attempt(video, []))
    with pytest.raises(PreSendError):
        pub(FakeHttp(happy_routes())).publish(attempt(video, []))


# ---- similarity -------------------------------------------------------------------------------------------------------------

def test_similar_helper():
    assert xmod.similar("Insane clutch from Gwill in the finals!", "insane CLUTCH from gwill in the finals")
    assert xmod.similar("Watch this https://a.co/1 now", "watch this now https://b.co/2")
    assert not xmod.similar("Insane clutch from Gwill in the finals", "Why the new patch ruins ranked play for everyone")
    assert not xmod.similar("clutch play", "clutch play of the year from an unknown streamer last night")


# ---- secrets -----------------------------------------------------------------------------------------------------------------

def test_secrets_never_in_result_notes_or_errors(monkeypatch, video):
    connect(monkeypatch)
    r = pub(FakeHttp(happy_routes(tweets=Resp(403, {"detail": "tok-access-AAA"})))).publish(attempt(video, []))
    assert r.state == "failed" and not any(s in (r.note or "") for s in SECRETS)
    with pytest.raises(ProviderUnknown) as e:
        pub(FakeHttp(happy_routes(), raise_on="POST /2/media/upload/m1/append")).publish(attempt(video, []))
    assert not any(s in str(e.value) for s in SECRETS)
    cap = pub(FakeHttp()).capability(acct())
    assert not any(s in json.dumps(cap) for s in SECRETS)


def test_registered_name():
    assert base.get("x_api").platforms == ("x",)
