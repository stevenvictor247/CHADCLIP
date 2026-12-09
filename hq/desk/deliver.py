"""Ready to Post packages: an approved render plus a posting card, built in a hidden sibling dir and swapped in whole."""

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import db
from . import brief as briefmod
from . import store

DEFAULT_ROOT = "~/Desktop/CHADCLIP/Ready to Post"
FIXTURE_ENV = "CHADCLIP_FIXTURE_MODE"

DISCLOSURE_LABELS = {
    "tiktok": ("Content disclosure setting", "On the post screen turn on \"Content disclosure setting\", then choose "
               "\"Promotional content\" / branded content (paid partnership) before posting."),
    "instagram": ("Paid partnership label", "Before sharing, open Advanced settings (or \"Add label\") and turn on the "
                  "\"Paid partnership\" label."),
    "youtube": ("Includes paid promotion", "In the upload details choose \"Altered content/Paid promotion\" and tick "
                "\"Includes paid promotion\"."),
}
DISCLOSURE_LABELS["x"] = ("Plain-text disclosure", "X has no paid-partnership toggle: keep #ad (or the brief's exact wording) in the post text.")
SOUND_NATIVE = {
    "x": "X has no in-app sound library: post the video exactly as exported.",
    "tiktok": "Add a sound from TikTok's Commercial Music Library inside the app.",
    "instagram": "Add audio from Instagram's music library for business accounts inside the app.",
    "youtube": "Add a track from the YouTube Audio Library inside YouTube.",
}


def _copy(src, dst) -> None:
    """The byte copy. Its own function so a test can simulate a crash halfway through."""
    shutil.copyfile(src, dst)


def _clean(name: str, fallback: str) -> str:
    s = re.sub(r"[^\w .\-]+", " ", name or "").strip(" .")
    return re.sub(r"\s+", " ", s)[:60] or fallback


def _root(root, fixture: bool) -> Path:
    base = Path(root or os.environ.get("CHADCLIP_READY_ROOT") or DEFAULT_ROOT).expanduser()
    return base.parent / "Fixture Drafts" if fixture else base


def _is_fixture(j: dict, assets: list[dict]) -> bool:
    if os.environ.get(FIXTURE_ENV) == "1" or (j.get("title") or "").startswith("[FIXTURE]"):
        return True
    return any((a["name"] or "").startswith("[FIXTURE]") or "/fixture" in (a["path"] or "").lower() for a in assets)


def _local(utc_iso, tz: str | None) -> str:
    if not utc_iso:
        return "not stated in the brief"
    dt = datetime.fromisoformat(utc_iso)
    zone = ZoneInfo(tz) if tz else timezone.utc
    return f"{dt.astimezone(zone).strftime('%Y-%m-%d %H:%M %Z')} / {dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"


def build_card(render: dict, j: dict, b: dict, handle: str) -> dict:
    plat = render["platform"]
    val = lambda n: briefmod.value(b, n)
    disc = val("disclosure")
    wants_disc = bool(disc) and not re.search(r"\bno disclosure\b", disc, re.I)
    plain = [t for t in dict.fromkeys(re.findall(r"#\w+", disc or ""))] if wants_disc else []
    plain = [t for t in plain if t.lower() not in {x.lower() for x in (val("required_tags") or [])}]
    tags = list(dict.fromkeys(val("required_tags") or []))
    label_name, label_how = DISCLOSURE_LABELS[plat]
    cand = store.one("SELECT hook FROM desk_candidates WHERE id = ?", render["candidate_id"]) or {}
    caption = " ".join(x for x in [(cand.get("hook") or "").strip()] + [t for t in tags + plain if t] if x)
    caption = " ".join(dict.fromkeys(caption.split(" ")))
    music = val("music_rights")
    sound = (f"{SOUND_NATIVE[plat]} Never use a downloaded track or a song file from outside the app. "
             "The video itself has no music baked in.") if music else \
        "No music needed. Post the video exactly as exported."
    tz = val("timezone")
    deadline = j.get("deadline_at") or val("deadline")
    window = val("submit_window_hours")
    return {
        "render_id": render["id"], "job_id": j["id"], "platform": plat, "destination_handle": handle,
        "caption": caption, "tags": tags, "plain_text_tags": plain,
        "disclosure": {"required": wants_disc, "brief_wording": disc if wants_disc else None,
                       "platform_label": label_name if wants_disc else None, "how": label_how if wants_disc else None},
        "sound": sound, "bounty_link": j.get("url") or j.get("url_key"),
        "submission_note": (f"Submit within {window} hours of posting. " if window else "") +
                           "Submit on Clipping.net yourself; the Desk never submits for you.",
        "deadline_local_and_utc": _local(deadline, tz), "deadline_utc": deadline, "timezone": tz,
        "brief_rev": render["brief_rev"], "sha256": render["sha256"],
        "campaign": j.get("campaign"), "bounty": j.get("bounty"),
    }


def _card_md(c: dict, clip_name: str) -> str:
    d = c["disclosure"]
    L = [f"# Posting card: {c['campaign'] or 'campaign'} / {c['bounty'] or 'bounty'}", "",
         f"Platform: {c['platform']}", f"Post to: @{c['destination_handle']}", f"File: {clip_name}.mp4", "",
         "## Caption (copy as is)", c["caption"] or "(no caption text)", "", "## Tags"]
    L += [f"- {t}" for t in c["tags"] + c["plain_text_tags"]] or ["- none required"]
    L += ["", "## Disclosure"]
    if d["required"]:
        L += [f"Brief says: {d['brief_wording']}", f"Platform label: {d['platform_label']}", d["how"]]
        if c["plain_text_tags"]:
            L += [f"Also keep the plain-text tag in the caption: {' '.join(c['plain_text_tags'])}"]
    else:
        L += ["The brief asks for no disclosure."]
    L += ["", "## Sound", c["sound"], "", "## Bounty", f"Link: {c['bounty_link'] or 'not recorded'}", c["submission_note"],
          f"Deadline: {c['deadline_local_and_utc']}", "", "## Checks", f"Brief revision: {c['brief_rev']}", f"SHA-256: {c['sha256']}"]
    return "\n".join(L) + "\n"


def _complete(final: Path, sha: str) -> bool:
    card, mp4 = final / "posting-card.json", final / "clip.mp4"
    try:
        return (final / "posting-card.md").exists() and mp4.exists() and json.loads(card.read_text())["sha256"] == sha \
            and store.sha256_file(mp4) == sha
    except Exception:
        return False


def deliver(render_id: int, root=None, allow_fixture: bool = False) -> Path:
    from . import qc  # written by another module; imported late so this one loads on its own
    r = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not r:
        raise ValueError(f"no render {render_id}")
    j = store.job(r["job_id"])
    if j["stage"] == "held":
        raise ValueError(f"job is held: {j['hold_reason'] or 'no reason given'}. Release the hold first.")
    if not qc.is_approved(render_id):
        raise ValueError("render is not approved (or changed since approval); approve the current file first")
    r = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    src = Path(r["path"] or "")
    if not src.is_file() or store.sha256_file(src) != r["sha256"]:
        raise ValueError("the rendered file is missing or does not match its recorded checksum")
    assets = db.rows("SELECT * FROM desk_assets WHERE job_id = ?", j["id"])
    fixture = _is_fixture(j, assets)
    if fixture and not allow_fixture:
        raise ValueError("this job uses fixture material and is never delivered to Ready to Post "
                         "(pass allow_fixture=True to write a draft to Fixture Drafts)")
    b = store.revision(j["id"], r["brief_rev"])["brief"]
    handle = j.get("handle")
    if not handle:
        from . import accounts
        best = accounts.match(j["id"])["best"]
        handle = (best or {}).get("handle") or "(choose a matching account)"
    clip = f"clip-{render_id}-{r['platform']}"
    parent = _root(root, fixture) / _clean(j.get("campaign"), "Campaign") / _clean(j.get("bounty"), "Bounty")
    final = parent / clip
    parent.mkdir(parents=True, exist_ok=True)
    for stale in parent.glob(f".partial-{render_id}-*"):
        shutil.rmtree(stale, ignore_errors=True)
    if not _complete(final, r["sha256"]):
        part = parent / f".partial-{render_id}-{clip}"
        part.mkdir()
        try:
            card = build_card(r, j, b, handle)
            dst = part / "clip.mp4"
            _copy(src, dst)
            if store.sha256_file(dst) != r["sha256"]:
                raise ValueError("copy did not match the checksum; nothing was delivered")
            (part / "posting-card.md").write_text(_card_md(card, "clip"), encoding="utf-8")
            (part / "posting-card.json").write_text(json.dumps(card, indent=2), encoding="utf-8")
            if final.exists():
                shutil.rmtree(final)  # an older, incomplete or outdated package at the final path
            os.replace(part, final)
        except BaseException:
            shutil.rmtree(part, ignore_errors=True)
            raise
    db.execute("UPDATE desk_renders SET status = 'delivered', delivered_path = ?, updated_at = ? WHERE id = ?",
               str(final), db.now(), render_id)
    return final
