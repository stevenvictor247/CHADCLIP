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
from . import store, treatments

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
    defects, needs, info, checks = [], [], {}, {"sha256": None, "performed": [], "skipped": []}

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
        tn, performed, skipped = _treatment_checks(row, path, sha, info["duration"], fail)
        needs += tn
        checks = {"sha256": sha, "performed": performed, "skipped": skipped}

    job = store.job(row["job_id"])
    if job and job["rev"] != row["brief_rev"]:
        fail(f"brief moved to revision {job['rev']}; this render is for revision {row['brief_rev']}")
    needs += _copy_review(row, brief, fail)
    for flag in _flags(row):
        needs.append(f"Check the cut: {flag}")

    ok = not any(x["severity"] == "fail" for x in defects)
    result = {"ok": ok, "defects": defects, "probe": info, "needs_human": needs, "sha256": sha, "brief_rev": row["brief_rev"],
              "checks": checks}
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


# ---------------------------------------------------------------- definition of finished: treatment checks

EDGE_RMS_DB = -38.0          # audio this loud in the first/last 30 ms means the cut landed inside a sound
CAPTION_SYNC_S = 0.35        # first/last caption may be this far from the first/last audible sound


def _frame_gray(path: str, t: float):
    try:
        import numpy as np
    except ImportError:
        return None
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(t, 0):.2f}", "-i", path, "-frames:v", "1", "-f", "rawvideo",
                        "-pix_fmt", "gray", "-"], capture_output=True)
    if len(r.stdout) != 1080 * 1920:
        return None
    return np.frombuffer(r.stdout, np.uint8).reshape(1920, 1080).astype(float)


def _pct(frame, rect, qs=(2, 50, 98)):
    import numpy as np
    x, y, w, h = [int(v) for v in rect]
    return [float(v) for v in np.percentile(frame[y:y + h, x:x + w], qs)]


def _edge_rms(path: str, start: float | None, dur: float = 0.03) -> float | None:
    cmd = ["ffmpeg", "-hide_banner", "-nostats"] + (["-ss", f"{start:.3f}"] if start else []) + ["-i", path, "-t", str(dur),
                                                                                                    "-vn", "-af", "astats", "-f", "null", "-"]
    m = re.findall(r"RMS level dB:\s+(-?[\d.]+|-inf)", _run(*cmd).stderr)
    if not m:
        return None
    return -120.0 if m[-1] == "-inf" else float(m[-1])


def _sound_span(path: str, d: float) -> tuple[float, float] | None:
    """(first audible time, last audible time) of the export, by silencedetect at -45 dB."""
    log = _filter_log(path, af="silencedetect=noise=-45dB:d=0.05")
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    on = ends[0] if starts and starts[0] <= 0.02 and ends else 0.0
    off = starts[-1] if starts and len(starts) > len(ends) - (1 if starts[0] <= 0.02 else 0) and starts[-1] > on else d
    return on, off


def _treatment_checks(row, path: str, sha: str, d: float, fail) -> tuple[list[str], list[str], list[dict]]:
    """Muted-phone readability, decisive frame, first/last syllable timing, chopped-audio edges, headline vs export.
    Returns (needs_human lines, checks performed, checks skipped with the reason). Soft findings go to needs_human."""
    needs, done, skipped = [], [], []
    side = store.desk_dir("renders", row["job_id"]) / f"{row['id']}-{row['platform']}.json"
    meta = {}
    try:
        meta = json.loads(side.read_text())
    except (OSError, ValueError):
        pass
    pl = meta.get("plan")
    if not pl:
        skipped.append({"check": "treatment checks", "reason": "no treatment plan recorded for this render (rendered before treatments)"})
        return needs, done, skipped
    if meta.get("sha256") != sha:
        skipped.append({"check": "treatment checks", "reason": "render sidecar does not describe this file"})
        return needs, done, skipped
    rects = pl.get("rects", {})
    for n in pl.get("notes", []):
        needs.append(n)

    # safe area (geometry of everything burned in)
    bad = [k for k in ("headline", "premise", "captions") if k in rects and not treatments.inside_safe(rects[k])]
    for k in bad:
        fail(f"{k} sits outside the platform safe area")
    done.append("safe_area")

    # headline words vs the transcript, and the bar actually present in the exported frames
    if pl.get("headline"):
        asset = store.one("SELECT a.sha256 FROM desk_candidates c JOIN desk_assets a ON a.id = c.asset_id WHERE c.id = ?",
                          row["candidate_id"])
        try:
            tw = json.loads((store.desk_dir("transcripts") / f"{asset['sha256']}.json").read_text()).get("words", [])
            window = [w["text"] for w in tw if meta["start"] - 0.1 <= w["start"] < meta["end"] + 0.6]
            probs = treatments.audit_headline(pl["headline"], window, pl.get("speaker"), meta.get("corrections", []))
            for p in probs:
                fail(f"headline does not match the footage: {p}")
            done.append("headline_matches_transcript")
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            skipped.append({"check": "headline_matches_transcript", "reason": "cached transcript not found"})
    else:
        skipped.append({"check": "headline_matches_transcript", "reason": "no headline in this render"})

    # frame sampling: contrast of headline/premise and captions as burned into the file
    events = pl.get("events", [])
    probe_t = [min(max(d * f, 0.3), d - 0.3) for f in (0.15, 0.5, 0.85)]
    frames = {t: _frame_gray(path, t) for t in probe_t}
    if all(f is None for f in frames.values()):
        skipped.append({"check": "muted_readability", "reason": "numpy or frame grab unavailable"})
    else:
        weak = []
        for t, fr in frames.items():
            if fr is None:
                continue
            for name in ("headline", "premise"):
                if name in rects:
                    lo, mid, hi = _pct(fr, rects[name])
                    ok = (lo <= 70 and mid >= 170) if name == "headline" else (hi >= 200 and mid <= 90)
                    if not ok:
                        weak.append(f"{name} at {_ts(t)}")
            live = [e for e in events if e["t0"] <= t < e["t1"]]
            if live and "captions" in rects:
                lo, _, hi = _pct(fr, rects["captions"])
                if hi < 215 or lo > 70:
                    weak.append(f"captions at {_ts(t)}")
        if weak:
            needs.append("Muted check: low contrast or missing text at " + ", ".join(weak) + " (view at phone size)")
        done.append("muted_readability")
        # decisive frame (reaction layouts): face and game panels carry real picture, text clear of their cores
        if pl.get("effective") == "reaction" and pl.get("decisive_t") is not None:
            fr = _frame_gray(path, min(pl["decisive_t"], d - 0.1))
            if fr is None:
                skipped.append({"check": "decisive_frame", "reason": "frame grab unavailable"})
            else:
                import numpy as np
                msgs = []
                for name in ("face", "game"):
                    x, y, w, h = rects[name]
                    core = [x + w * 0.2, y + h * 0.2, w * 0.6, h * 0.6]
                    if float(np.std(fr[int(core[1]):int(core[1] + core[3]), int(core[0]):int(core[0] + core[2])])) < 8:
                        msgs.append(f"{name} panel looks flat at the decisive frame")
                    for t in ("headline", "captions"):
                        if t in rects:
                            tx, ty, tw_, th = rects[t]
                            if tx < core[0] + core[2] and tx + tw_ > core[0] and ty < core[1] + core[3] and ty + th > core[1]:
                                msgs.append(f"{t} covers the {name} panel centre")
                for m in msgs:
                    needs.append(f"Decisive frame {_ts(pl['decisive_t'])}: {m}")
                done.append("decisive_frame")
    if pl.get("effective") == "reaction":
        needs.append("Play the decisive moment: game action and face are both visible and not under a caption")

    # first/last syllable: caption timing against the audible span; abrupt audio at the edges (chopped syllable)
    span = _sound_span(path, d)
    if events and span:
        first_cap, last_cap = events[0]["t0"], events[-1]["t1"]
        if abs(first_cap - span[0]) > CAPTION_SYNC_S:
            needs.append(f"First caption appears at {first_cap:.2f}s but speech starts near {span[0]:.2f}s: check the first syllable")
        if abs(last_cap - span[1]) > CAPTION_SYNC_S + 0.4:
            needs.append(f"Last caption ends at {last_cap:.2f}s but sound ends near {span[1]:.2f}s: check the last syllable")
        done.append("caption_edge_timing")
    else:
        skipped.append({"check": "caption_edge_timing", "reason": "no caption events or no audio"})
    head_rms, tail_rms = _edge_rms(path, None), _edge_rms(path, max(d - 0.03, 0))
    for label, v in (("start", head_rms), ("end", tail_rms)):
        if v is not None and v > EDGE_RMS_DB:
            needs.append(f"Audio is already loud at the {label} of the clip ({v:.0f} dB): listen for a chopped syllable")
    done.append("audio_edges")

    needs.append("Watch muted at phone size, then play with sound: premise clear, captions on the spoken word, ending intentional")
    return needs, done, skipped
