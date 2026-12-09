"""Posting accounts: who can post a bounty, and kits for setting up a new account. Steven does signup himself."""

import hashlib
import re
import subprocess
from pathlib import Path

from .. import db
from . import brief as briefmod
from . import store

PLATFORMS = ("tiktok", "instagram", "youtube", "x")
COUNTRY_ALIASES = {"us": "us", "usa": "us", "united states": "us", "uk": "uk", "united kingdom": "uk",
                   "canada": "ca", "australia": "au"}
# Account-job statuses. 'used' means approved and already posted from for this job (counts toward account caps).
STATUSES = ("pending", "approved", "denied", "used")
FLAGS = ("audience", "followers", "verified", "linked_clipping", "notes", "handle")

_SIGNUP = {
    "tiktok": ("https://www.tiktok.com/signup", r"[A-Za-z0-9_.]{2,24}", "2 to 24 characters: letters, numbers, underscores, periods; cannot end with a period"),
    "instagram": ("https://www.instagram.com/accounts/emailsignup/", r"[A-Za-z0-9_.]{1,30}", "1 to 30 characters: letters, numbers, periods, underscores"),
    "x": ("https://x.com/i/flow/signup", r"[A-Za-z0-9_]{4,15}", "4 to 15 characters: letters, numbers, underscores"),
    "youtube": ("https://www.youtube.com/create_channel", r"[A-Za-z0-9_.\-]{3,30}", "3 to 30 characters: letters, numbers, underscores, hyphens, periods"),
}


def _platform(p: str) -> str:
    p = (p or "").strip().lower()
    if p not in PLATFORMS:
        raise ValueError(f"unknown platform {p!r}; use one of {', '.join(PLATFORMS)}")
    return p


def add(platform, handle, audience=None, followers=None, verified=False, linked_clipping=False) -> int:
    platform = _platform(platform)
    handle = (handle or "").strip().lstrip("@")
    if not handle:
        raise ValueError("handle is required")
    ex = store.one("SELECT id FROM desk_accounts WHERE platform = ? AND LOWER(handle) = LOWER(?)", platform, handle)
    if ex:
        return ex["id"]
    return db.execute("INSERT INTO desk_accounts (platform, handle, audience, followers, verified, linked_clipping, created_at) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)", platform, handle, audience, followers, int(bool(verified)),
                      int(bool(linked_clipping)), db.now())


def get(account_id: int) -> dict | None:
    return store.one("SELECT * FROM desk_accounts WHERE id = ?", account_id)


def set_flag(account_id: int, **flags) -> None:
    bad = [k for k in flags if k not in FLAGS + ("linked_clipping",)]
    if bad:
        raise ValueError(f"cannot set {', '.join(bad)}")
    if not flags:
        return
    vals = [int(bool(v)) if k in ("verified", "linked_clipping") else v for k, v in flags.items()]
    db.execute(f"UPDATE desk_accounts SET {', '.join(k + ' = ?' for k in flags)} WHERE id = ?", *vals, account_id)


def set_campaign_status(account_id: int, job_id: int, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    db.execute("INSERT INTO desk_account_status (account_id, job_id, status) VALUES (?, ?, ?) "
               "ON CONFLICT(account_id, job_id) DO UPDATE SET status = excluded.status", account_id, job_id, status)


def _country(text) -> str | None:
    t = (text or "").lower()
    for k in sorted(COUNTRY_ALIASES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(k)}\b", t):
            return COUNTRY_ALIASES[k]
    return None


def _age(text) -> int | None:
    m = re.search(r"(\d{2})\s*\+", text or "")
    return int(m.group(1)) if m else None


def _brief_for(job_id: int) -> dict:
    j = store.job(job_id)
    if not j:
        raise ValueError(f"no job {job_id}")
    r = store.revision(job_id, j["rev"]) or store.revision(job_id)
    if not r:
        raise ValueError(f"job {job_id} has no brief yet")
    return r["brief"]


def _reasons(a: dict, b: dict, status: str | None, used: set, job_id: int) -> list[str]:
    out = []
    plats = briefmod.value(b, "platforms")
    if plats and a["platform"] not in plats:
        out.append(f"the brief does not allow {a['platform']} (allowed: {', '.join(plats)})")
    aud = briefmod.value(b, "audience") or {}
    if aud.get("country"):
        want = _country(aud["country"])
        have = _country(a["audience"])
        if not have:
            out.append(f"account audience country is not recorded (brief needs {aud['country']})")
        elif have != want:
            out.append(f"wrong audience country (brief needs {aud['country']}, account is {a['audience']})")
    if aud.get("min_followers"):
        if a["followers"] is None:
            out.append(f"follower count not recorded (brief needs {aud['min_followers']:,})")
        elif a["followers"] < aud["min_followers"]:
            out.append(f"too few followers ({a['followers']:,}; brief needs {aud['min_followers']:,})")
    if aud.get("min_age"):
        have = _age(a["audience"])
        if have is None:
            out.append(f"audience age is not recorded (brief needs {aud['min_age']}+)")
        elif have < aud["min_age"]:
            out.append(f"audience age too low ({have}+; brief needs {aud['min_age']}+)")
    if not a["verified"]:
        out.append("ownership not verified on the platform")
    if not a["linked_clipping"]:
        out.append("not linked on Clipping.net")
    if status == "denied":
        out.append("campaign approval was denied")
    elif status not in ("approved", "used"):
        out.append("not yet approved for this campaign")
    cap = (briefmod.value(b, "account_caps") or {}).get("accounts")
    if cap and a["id"] not in used and len(used) >= cap:
        out.append(f"account cap reached ({len(used)} of {cap} accounts already used on this job)")
    return out


def match(job_id: int) -> dict:
    """Which accounts may post this job. Never picks silently: eligible is sorted by followers (desc), `best` is the first."""
    b = _brief_for(job_id)
    status = {r["account_id"]: r["status"] for r in db.rows("SELECT * FROM desk_account_status WHERE job_id = ?", job_id)}
    used = {aid for aid, s in status.items() if s == "used"}
    eligible, ineligible = [], []
    for a in db.rows("SELECT * FROM desk_accounts"):
        why = _reasons(a, b, status.get(a["id"]), used, job_id)
        a["campaign_status"] = status.get(a["id"])
        (ineligible.append({"account": a, "reasons": why}) if why else eligible.append(a))
    eligible.sort(key=lambda a: (-(a["followers"] or 0), a["id"]))
    return {"eligible": eligible, "ineligible": ineligible, "gap": not eligible, "best": eligible[0] if eligible else None}


# ---- setup kit ---------------------------------------------------------------------------------------------------

def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-") or "kit"


def _brand_words(job_id) -> set[str]:
    if not job_id:
        return set()
    j = store.job(job_id) or {}
    words = set()
    for t in (j.get("campaign"), j.get("bounty"), j.get("title")):
        words |= {w for w in re.findall(r"[a-z0-9]{3,}", (t or "").lower())}
    return words - {"clip", "clips", "the", "and", "bounty", "campaign", "for", "with"}


def handle_options(platform: str, niche: str, audience: str, job_id=None, n: int = 5) -> list[str]:
    _, rx, _ = _SIGNUP[_platform(platform)]
    banned = _brand_words(job_id)
    base = [w for w in re.findall(r"[a-z0-9]+", (niche or "clips").lower()) if w not in banned] or ["clips"]
    base = "".join(base)[:12]
    cc = (_country(audience) or "").upper()
    tail = hashlib.sha256(f"{platform}{niche}{audience}".encode()).hexdigest()
    ideas = [f"{base}daily", f"{base}.hq", f"the{base}feed", f"{base}_{cc.lower() or 'now'}", f"{base}clipsnow",
             f"daily{base}", f"{base}.{tail[:3]}", f"{base}_{tail[3:6]}", f"{base}spot{tail[6:8]}"]
    out = []
    for h in ideas:
        h = h.strip("._-")
        if re.fullmatch(rx, h) and not h.endswith(".") and not (set(re.findall(r"[a-z0-9]{3,}", h)) & banned) \
                and not any(b in h for b in banned if len(b) >= 4) and h not in out:
            out.append(h)
    return out[:n]


def _avatar(path: Path, seed: str) -> None:
    """Abstract original artwork: flat colour field with a few blocks. No text, logos or faces."""
    d = hashlib.sha256(seed.encode()).digest()
    col = lambda i: "0x%02x%02x%02x" % (40 + d[i] % 180, 40 + d[i + 1] % 180, 40 + d[i + 2] % 180)
    boxes = []
    for k in range(3):
        x, y, s = (d[3 + k * 3] % 300), (d[4 + k * 3] % 300), 120 + d[5 + k * 3] % 120
        boxes.append(f"drawbox=x={x}:y={y}:w={s}:h={s}:color={col(10 + k * 3)}@0.85:t=fill")
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={col(0)}:s=512x512:d=1", "-vf", ",".join(boxes),
           "-frames:v", "1", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not path.exists():
        raise RuntimeError(f"could not make the avatar image: {r.stderr.strip()[:200]}")


def setup_kit(platform, audience="US", niche="clips", job_id=None) -> dict:
    platform = _platform(platform)
    url, _, rules = _SIGNUP[platform]
    handles = handle_options(platform, niche, audience, job_id)
    slug = _slug(f"{niche}-{audience}")
    d = store.desk_dir("setup-kits")
    avatar = d / f"{platform}-{slug}-avatar.png"
    _avatar(avatar, f"{platform}|{niche}|{audience}")
    bio = f"Daily {niche} for a {audience} audience. New clips every day."
    steps = [f"Open {url} and sign up with an email address that only you control.",
             f"Pick one of the handle options below (format: {rules}).",
             "Set the profile photo to the avatar file in this kit and paste the bio.",
             "Switch the account to the type the campaign needs (creator or business) in the app settings if the brief says so.",
             "Confirm the email or phone number the platform asks for."]
    clipping = ["Sign in to Clipping.net yourself.", f"Open your linked accounts and add this {platform} account using its handle.",
                "Finish the ownership check Clipping.net shows (a code in the bio or a login confirmation).",
                "Apply to the campaign with this account and tell the Desk the result (approved or denied)."]
    steven = ["Signup and the email or phone confirmation", "Creating and storing the login credentials (never send them to the Desk)",
              "Recovery email or phone and two-factor sign-in", "Ownership verification on Clipping.net", "Applying to the campaign",
              "Payout setup on Clipping.net"]
    checklist = {k: False for k in ("signup", "verification", "campaign_approval", "payout_setup")}
    lines = [f"# {platform.title()} account kit: {niche} ({audience})", "",
             f"Audience: {audience}", "", "## Handle options (check each is free when you sign up)"]
    lines += [f"{i}. @{h}" for i, h in enumerate(handles, 1)]
    lines += ["", "## Bio", bio, "", "## Avatar", f"Original abstract image, no logos or faces: `{avatar}`", "",
              f"## Sign up on {platform.title()} (official page: {url})"]
    lines += [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    lines += ["", "## Link it on Clipping.net"] + [f"{i}. {s}" for i, s in enumerate(clipping, 1)]
    lines += ["", "## Steven does these himself"] + [f"- {s}" for s in steven]
    lines += ["", "## Status checklist"] + [f"- [ ] {k}" for k in checklist]
    kit = d / f"{platform}-{slug}.md"
    kit.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"platform": platform, "audience": audience, "niche": niche, "handles": handles, "bio": bio, "avatar": str(avatar),
            "kit_path": str(kit), "signup_url": url, "steps": steps, "clipping_steps": clipping, "steven_does": steven,
            "checklist": checklist}
