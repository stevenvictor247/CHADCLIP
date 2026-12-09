"""Independent checks on a finished export, plus approval tied to the exact file and brief revision.

Deliberately does not import render.py: it probes the file itself with ffprobe/ffmpeg and judges it against the brief.
Copy file (optional): any <render_id>-*.txt / .md next to the render, holding the posting caption.
"""

import json
import os
import re
import subprocess

from .. import db
from . import brief as briefmod
from . import store

LUFS_MIN, LUFS_MAX = -23.0, -12.0
MAX_SILENCE_S, MAX_BLACK_S, DUR_SLACK = 1.5, 0.5, 0.35
DISCLOSURE_WORDS = re.compile(r"#ad\b|#sponsored|paid partnership|branded content|sponsored|#clippingad", re.I)


def _run(*cmd) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True)


def probe(path: str) -> dict:
    r = _run("ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name,width,height,pix_fmt,sample_rate,channels,avg_frame_rate",
             "-of", "json", path)
    j = json.loads(r.stdout or "{}")
    streams = j.get("streams", [])
    v = next((s for s in streams if s["codec_type"] == "video"), {})
    a = next((s for s in streams if s["codec_type"] == "audio"), {})
    return {"duration": float(j.get("format", {}).get("duration", 0) or 0),
            "video": {k: v.get(k) for k in ("codec_name", "width", "height", "pix_fmt", "avg_frame_rate")},
            "audio": {k: a.get(k) for k in ("codec_name", "sample_rate", "channels")} if a else None}


def _filter_log(path: str, vf=None, af=None) -> str:
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", path]
    cmd += ["-vf", vf, "-an"] if vf else ["-af", af, "-vn"]
    return _run(*cmd, "-f", "null", "-").stderr


def _loudness(path: str) -> float | None:
    log = _filter_log(path, af="ebur128")
    m = re.findall(r"I:\s+(-?[\d.]+|-inf)\s+LUFS", log)
    return float(m[-1]) if m and m[-1] != "-inf" else None


def _silences(path: str) -> list[tuple[float, float]]:
    log = _filter_log(path, af=f"silencedetect=noise=-60dB:d={MAX_SILENCE_S}")
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    return [(s, ends[i] if i < len(ends) else None) for i, s in enumerate(starts)]


def _black(path: str) -> list[tuple[float, float]]:
    log = _filter_log(path, vf=f"blackdetect=d={MAX_BLACK_S}:pix_th=0.10")
    return [(float(a), float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", log)]


def _ts(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _copy_text(job_id: int, render_id: int) -> str | None:
    d = store.desk_dir("renders", job_id)
    files = sorted(list(d.glob(f"{render_id}-*.txt")) + list(d.glob(f"{render_id}-*.md")))
    return "\n".join(f.read_text(encoding="utf-8") for f in files) if files else None


def check(render_id: int) -> dict:
    """QC one render against its brief revision; stores the JSON in desk_renders.qc and sets the status."""
    row = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not row:
        raise ValueError(f"no render {render_id}")
    brief = (store.revision(row["job_id"], row["brief_rev"]) or store.revision(row["job_id"]))["brief"]
    defects, needs, info = [], [], {}

    def fail(what, t=None, sev="fail"):
        defects.append({"t": None if t is None else round(t, 2), "what": what, "severity": sev})

    path = row["path"]
    sha = None
    if not path or not os.path.exists(path):
        fail("render file is missing")
    else:
        sha = store.sha256_file(path)
        if sha != row["sha256"]:
            fail("file hash differs from the recorded hash (file changed after render)")
        info = probe(path)
        v, a = info["video"], info["audio"]
        if v.get("codec_name") != "h264":
            fail(f"video codec is {v.get('codec_name')}, expected h264")
        if (v.get("width"), v.get("height")) != (1080, 1920):
            fail(f"resolution is {v.get('width')}x{v.get('height')}, expected 1080x1920")
        if v.get("pix_fmt") != "yuv420p":
            fail(f"pixel format is {v.get('pix_fmt')}, expected yuv420p")
        if not a:
            fail("no audio track")
        elif a.get("codec_name") != "aac":
            fail(f"audio codec is {a.get('codec_name')}, expected aac")
        dur = briefmod.value(brief, "duration") or {}
        d = info["duration"]
        if dur.get("max") and d > dur["max"] + DUR_SLACK:
            fail(f"duration {d:.1f}s is over the brief maximum of {dur['max']}s", d)
        if dur.get("min") and d < dur["min"] - DUR_SLACK:
            fail(f"duration {d:.1f}s is under the brief minimum of {dur['min']}s", d)
        if a:
            lufs = _loudness(path)
            info["lufs"] = lufs
            if lufs is None:
                fail("audio is silent (no measurable loudness)", 0.0)
            elif not LUFS_MIN <= lufs <= LUFS_MAX:
                fail(f"loudness {lufs:.1f} LUFS is outside {LUFS_MIN:.0f} to {LUFS_MAX:.0f}")
            for s, e in _silences(path):
                fail(f"digital silence {_ts(s)}-{_ts(e if e is not None else d)} longer than {MAX_SILENCE_S}s", s)
        for s, e in _black(path):
            fail(f"black frames {_ts(s)}-{_ts(e)} longer than {MAX_BLACK_S}s", s)
        needs += _caption_review(row, brief, path, fail)

    job = store.job(row["job_id"])
    if job and job["rev"] != row["brief_rev"]:
        fail(f"brief moved to revision {job['rev']}; this render is for revision {row['brief_rev']}")
    needs += _copy_review(row, brief, fail)
    for flag in _flags(row):
        needs.append(f"Check the cut: {flag}")

    ok = not any(x["severity"] == "fail" for x in defects)
    result = {"ok": ok, "defects": defects, "probe": info, "needs_human": needs, "sha256": sha, "brief_rev": row["brief_rev"]}
    status = row["status"]
    if not ok:
        status = "stale" if job and job["rev"] != row["brief_rev"] else "qc_failed"
    elif status in ("queued", "rendering", "qc_failed", "stale"):
        status = "rendered"
    db.execute("UPDATE desk_renders SET qc = ?, status = ?, updated_at = ? WHERE id = ?",
               json.dumps(result), status, db.now(), render_id)
    return result


def _caption_review(row, brief, path, fail) -> list[str]:
    creative = " ".join(briefmod.value(brief, "creative") or []).lower()
    if not re.search(r"caption|subtitle", creative):
        return []
    side = store.desk_dir("renders", row["job_id"]) / f"{row['id']}-{row['platform']}.json"
    try:
        caps = json.loads(side.read_text()).get("captions", {})
    except (OSError, ValueError):
        caps = {}
    if not caps.get("events"):
        fail("brief wants captions but none were burned in (no transcript words for this cut)", None, "warn")
        return []
    return [f"Watch 0:00-0:05: caption spelling and timing ({caps['words']} words captioned)"]


def _copy_review(row, brief, fail) -> list[str]:
    text = _copy_text(row["job_id"], row["id"])
    needs_copy = bool(briefmod.value(brief, "required_tags") or briefmod.value(brief, "disclosure"))
    if text is None:
        return ["Posting copy not written yet: add the caption with required tags and disclosure"] if needs_copy else []
    low = text.lower()
    for tag in briefmod.value(brief, "required_tags") or []:
        if tag.lower() not in low:
            fail(f"posting copy is missing required tag {tag}")
    disc = briefmod.value(brief, "disclosure")
    if disc:
        own = re.findall(r"#\w+", brief["fields"]["disclosure"].get("quote") or "")
        if not (DISCLOSURE_WORDS.search(text) or any(t.lower() in low for t in own)):
            fail("posting copy has no disclosure (#ad / paid partnership / sponsored)")
    return []


def _flags(row) -> list[str]:
    c = store.one("SELECT flags FROM desk_candidates WHERE id = ?", row["candidate_id"])
    return [f for f in store.jl(c["flags"], []) if str(f).startswith("misleading_cut")] if c else []


def _current_sha(row) -> str | None:
    return store.sha256_file(row["path"]) if row["path"] and os.path.exists(row["path"]) else None


def approve(render_id: int, sha256: str, reviewer: str) -> None:
    """Approve exactly this file for the render's brief revision. ValueError (plain words) if it can't be."""
    row = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not row:
        raise ValueError(f"no render {render_id}")
    qc = store.jl(row["qc"], None)
    if not qc or not qc.get("ok"):
        raise ValueError("QC has not passed for this render")
    if row["status"] != "rendered":
        raise ValueError(f"render is '{row['status']}', only a rendered, QC-passed file can be approved")
    now = _current_sha(row)
    if not now or now != sha256 or qc.get("sha256") != sha256:
        raise ValueError("the file is not the one that was checked; run QC again and approve the new hash")
    job = store.job(row["job_id"])
    if job["rev"] != row["brief_rev"]:
        raise ValueError("the brief changed after this render; re-render for the new revision")
    db.execute("UPDATE desk_renders SET approved_sha = ?, approved_rev = ?, approved_by = ?, status = 'approved', "
               "updated_at = ? WHERE id = ?", sha256, row["brief_rev"], reviewer, db.now(), render_id)


def is_approved(render_id: int) -> bool:
    """True only while the file and the job's brief revision are exactly what was approved; otherwise demote and say False."""
    row = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not row or not row["approved_sha"]:
        return False
    job = store.job(row["job_id"])
    if job["rev"] != row["approved_rev"]:
        new = "stale"
    elif _current_sha(row) != row["approved_sha"]:
        new = "rendered"
    else:
        return True
    if row["status"] == "approved":
        db.execute("UPDATE desk_renders SET status = ?, updated_at = ? WHERE id = ?", new, db.now(), render_id)
    return False
