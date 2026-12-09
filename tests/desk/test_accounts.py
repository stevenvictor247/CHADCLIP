import re
from pathlib import Path

from hq import db
from hq.desk import accounts, store

from .op_helpers import make_job

BRIEF = dict(platforms=["tiktok"], audience={"country": "US", "min_followers": 1000, "min_age": 18})


def good(handle, followers=5000, platform="tiktok", **kw):
    a = accounts.add(platform, handle, audience="US, 18+", followers=followers, verified=True, linked_clipping=True)
    return a


def setup_function(_):
    db.init()
    store.init()
    db.execute("DELETE FROM desk_accounts")
    db.execute("DELETE FROM desk_account_status")


def test_eligible_sorted_best_first():
    j = make_job(**BRIEF)
    a, b = good("small", 2000), good("big", 9000)
    for x in (a, b):
        accounts.set_campaign_status(x, j, "approved")
    m = accounts.match(j)
    assert [x["handle"] for x in m["eligible"]] == ["big", "small"]
    assert m["best"]["handle"] == "big" and not m["gap"]


def test_ineligible_reasons_and_gap():
    j = make_job(**BRIEF)
    wrong_country = accounts.add("tiktok", "uk", audience="UK, 18+", followers=5000, verified=True, linked_clipping=True)
    few = accounts.add("tiktok", "few", audience="US, 18+", followers=10, verified=True, linked_clipping=True)
    unver = accounts.add("tiktok", "unver", audience="US, 18+", followers=5000, linked_clipping=True)
    unlinked = accounts.add("tiktok", "unlinked", audience="US, 18+", followers=5000, verified=True)
    denied = good("denied")
    wrong_plat = good("ig", platform="instagram")
    for x in (wrong_country, few, unver, unlinked, wrong_plat):
        accounts.set_campaign_status(x, j, "approved")
    accounts.set_campaign_status(denied, j, "denied")
    m = accounts.match(j)
    assert m["gap"] and m["eligible"] == [] and m["best"] is None
    why = {i["account"]["handle"]: " | ".join(i["reasons"]) for i in m["ineligible"]}
    assert "wrong audience country" in why["uk"]
    assert "too few followers" in why["few"]
    assert "not verified" in why["unver"]
    assert "not linked" in why["unlinked"]
    assert "denied" in why["denied"]
    assert "does not allow instagram" in why["ig"]


def test_no_approval_yet_is_not_eligible():
    j = make_job(**BRIEF)
    good("pend")
    assert "not yet approved" in accounts.match(j)["ineligible"][0]["reasons"][0]


def test_account_cap_reached():
    j = make_job(account_caps={"accounts": 1}, platforms=["tiktok"])
    used, other = good("used"), good("other")
    accounts.set_campaign_status(used, j, "used")
    accounts.set_campaign_status(other, j, "approved")
    m = accounts.match(j)
    assert [x["handle"] for x in m["eligible"]] == ["used"]
    assert any("cap reached" in r for r in m["ineligible"][0]["reasons"])


def test_set_flag():
    j = make_job(**BRIEF)
    a = accounts.add("tiktok", "x", audience="US, 18+", followers=5000)
    accounts.set_campaign_status(a, j, "approved")
    assert accounts.match(j)["gap"]
    accounts.set_flag(a, verified=True, linked_clipping=True)
    assert not accounts.match(j)["gap"]


def test_setup_kit_files_and_no_secrets():
    j = make_job(title="Acme Show clips", **BRIEF)
    k = accounts.setup_kit("tiktok", "US", "football", job_id=j)
    assert len(k["handles"]) == 5 and all(re.fullmatch(r"[A-Za-z0-9_.]{2,24}", h) for h in k["handles"])
    assert not any("acme" in h for h in k["handles"])
    png = Path(k["avatar"])
    assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    text = Path(k["kit_path"]).read_text().lower()
    assert "https://www.tiktok.com/signup" in text and "clipping.net" in text and "two-factor" in text
    assert not re.search(r"password\s*[:=]|api[_ ]?key|secret|token\s*[:=]|[0-9a-f]{32,}", text)
    assert set(k["checklist"]) == {"signup", "verification", "campaign_approval", "payout_setup"}
    assert Path(k["kit_path"]).parent == store.desk_dir("setup-kits")
