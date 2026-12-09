"""Platform variants of a picked candidate: 1080x1920 H.264/AAC with burned-in captions, restart-safe and idempotent.

Layout is blur-fill (like hq.agents.chad.editor). Output is written to <id>-<platform>.mp4.part and moved into place
with os.replace; a sidecar <id>-<platform>.json records the inputs hash so identical inputs reuse the finished file.
Nothing is added to the video but the source's own picture/speech and captions (no music, no artwork).
"""

import json
import os
import re
import subprocess
import time
from pathlib import Path

from .. import db
from ..agents.chad import editor
from . import brief as briefmod
from . import moments, store, treatments

W, H = 1080, 1920
SAFE_TOP, SAFE_BOTTOM = 150, 420          # px kept free of captions
CAPTION_MARGIN_V = 560                    # caption baseline sits this far above the bottom edge
VERSION = "r2"                            # bump when the look changes so old files are not reused
PLATFORMS = {
    "tiktok": {"w": W, "h": H, "max_s": 180, "label": "TikTok"},
    "instagram": {"w": W, "h": H, "max_s": 90, "label": "Instagram Reels"},
    "youtube": {"w": W, "h": H, "max_s": 60, "label": "YouTube Shorts"},
    "x": {"w": W, "h": H, "max_s": 140, "label": "X"},
}


def _brief(job_id: int, rev: int) -> dict:
    return (store.revision(job_id, rev) or store.revision(job_id))["brief"]


def ensure_renders(job_id: int) -> list[int]:
    """One render row per picked candidate (current revision) x brief platform; older-revision renders go 'stale'."""
    job = store.job(job_id)
    rev = job["rev"]
    db.execute("UPDATE desk_renders SET status = 'stale', updated_at = ? WHERE job_id = ? AND brief_rev < ? "
               "AND status NOT IN ('stale', 'delivered')", db.now(), job_id, rev)
    platforms = [p for p in (briefmod.value(_brief(job_id, rev), "platforms") or []) if p in PLATFORMS] or ["tiktok"]
    ids = []
    for cand in db.rows("SELECT id FROM desk_candidates WHERE job_id = ? AND rev = ? AND status = 'picked' ORDER BY id",
                        job_id, rev):
        for p in platforms:
            now = db.now()
            db.execute("INSERT OR IGNORE INTO desk_renders (job_id, candidate_id, platform, brief_rev, created_at, updated_at) "
                       "VALUES (?, ?, ?, ?, ?, ?)", job_id, cand["id"], p, rev, now, now)
            ids.append(store.one("SELECT id FROM desk_renders WHERE candidate_id = ? AND platform = ? AND brief_rev = ?",
                                 cand["id"], p, rev)["id"])
    return ids


def parse_corrections(brief: dict) -> dict[str, str]:
    """'Corrections: aurora -> Aurora Studios' style pairs from the creative text (arrows only, case-insensitive keys)."""
    text = " ".join(briefmod.value(brief, "creative") or [])
    return {a.strip().lower(): b.strip() for a, b in re.findall(r"([\w' ]{2,40}?)\s*(?:->|=>|→)\s*([\w' .-]{1,60})", text)}


def _cached_words(asset: dict) -> list[dict]:
    """Words from the cached transcript for this source (moments.transcript_for reads the same cache)."""
    f = store.desk_dir("transcripts") / f"{asset['sha256']}.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")).get("words", [])
    except (OSError, ValueError):
        return []


def _corrected(words: list[dict], fixes: dict[str, str]) -> list[dict]:
    out = []
    for w in words:
        key = w["text"].strip(".,?!;:").lower()
        out.append({**w, "text": fixes[key] if key in fixes else w["text"]})
    return out


def write_ass(words: list[dict], start: float, end: float, path: Path) -> int:
    """Captions, 3 words at a time, bottom-aligned with CAPTION_MARGIN_V so they clear the bottom 420 px. Returns events."""
    clip = editor.caption_words(words, start, end)
    header = (
        f"[Script Info]\nScriptType: v4.00+\nPlayResX: {W}\nPlayResY: {H}\nWrapStyle: 0\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV\n"
        f"Style: Chad,Arial Black,60,&H00FFFFFF,&H00000000,&H64000000,-1,1,5,0,2,90,90,{CAPTION_MARGIN_V}\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lines = []
    for i in range(0, len(clip), 3):
        g = clip[i:i + 3]
        text = " ".join(w["text"] for w in g).upper().replace("{", "").replace("}", "")
        lines.append(f"Dialogue: 0,{editor._ass_time(g[0]['start'] - start)},{editor._ass_time(g[-1]['end'] - start)},"
                     f"Chad,,0,0,0,,{text}")
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


def _probe(path: str) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height", "-of", "json", path],
                       capture_output=True, text=True, check=True)
    j = json.loads(r.stdout)
    return {"duration": float(j["format"]["duration"]),
            "audio": any(s["codec_type"] == "audio" for s in j["streams"]),
            "w": next((s.get("width") for s in j["streams"] if s["codec_type"] == "video"), 1280) or 1280,
            "h": next((s.get("height") for s in j["streams"] if s["codec_type"] == "video"), 720) or 720}


def _window(cand: dict, brief: dict, platform: str, src: dict, words: list[dict]) -> tuple[float, float]:
    """Cut times kept inside the brief's min/max (and the platform cap): trim at a word end, or run on past the end."""
    start, end, _ = moments.tighten_window(words, cand["start_s"], cand["end_s"], src.get("duration"))
    dur = briefmod.value(brief, "duration") or {}
    cap = min(PLATFORMS[platform]["max_s"], dur.get("max") or 10**6)
    if end - start > cap:
        ends = [w["end"] for w in words if start + 1 < w["end"] <= start + cap]
        end = max(ends) if ends else start + cap
    if dur.get("min") and end - start < dur["min"]:
        end = min(start + dur["min"] + 0.3, src["duration"], start + cap)
    return start, end


def render_variant(render_id: int) -> dict:
    """Render (or reuse) one variant. Returns {id, path, sha256, render_seconds, status, reused, duration, captions}."""
    row = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not row:
        raise ValueError(f"no render {render_id}")
    if row["status"] == "stale":
        raise ValueError("this render is for an older brief revision; run ensure_renders again")
    cand = store.one("SELECT * FROM desk_candidates WHERE id = ?", row["candidate_id"])
    asset = store.one("SELECT * FROM desk_assets WHERE id = ?", cand["asset_id"])
    if asset["rights"] != "cleared":
        raise ValueError(f"asset '{asset['name']}' rights are '{asset['rights']}', not cleared")
    brief = _brief(row["job_id"], row["brief_rev"])
    platform = row["platform"]
    words = _corrected(_cached_words(asset), parse_corrections(brief))
    src = _probe(asset["path"])
    start, end = _window(cand, brief, platform, src, words)

    flags = store.jl(cand["flags"], [])
    pl = treatments.plan(words, start, end, brief, flags, src["w"], src["h"], insert_exists=lambda p: Path(p).is_file())
    inputs = store.sha256_text(json.dumps([VERSION, asset["sha256"], round(start, 2), round(end, 2), platform,
                                           row["brief_rev"], editor.caption_words(words, start, end), pl], sort_keys=True))
    out_dir = store.desk_dir("renders", row["job_id"])
    final, part = out_dir / f"{render_id}-{platform}.mp4", out_dir / f"{render_id}-{platform}.mp4.part"
    side = final.with_suffix(".json")
    part.unlink(missing_ok=True)                       # leftover from a crash

    meta = _read_json(side)
    if final.exists() and meta.get("inputs") == inputs and store.sha256_file(final) == meta.get("sha256"):
        fields = {"path": str(final), "sha256": meta["sha256"], "render_seconds": meta["render_seconds"]}
        if row["status"] in ("queued", "rendering"):   # finished file but the row never got updated
            fields["status"] = "rendered"
        _update(render_id, **fields)
        return _result(render_id, meta, reused=True)

    _update(render_id, status="rendering")
    t0 = time.monotonic()
    ass = out_dir / f"{render_id}-{platform}.ass"
    events = treatments.write_ass(pl, end - start, ass) if (pl["events"] or pl["headline"]) else 0
    _ffmpeg(asset["path"], start, end, part, ass if events else None, src["audio"], pl, src)
    treatments.note_auto(cand["id"], pl["treatment"])
    ass.unlink(missing_ok=True)
    seconds = round(time.monotonic() - t0, 2)
    os.replace(part, final)
    sha = store.sha256_file(final)
    meta = {"inputs": inputs, "sha256": sha, "render_seconds": seconds, "start": start, "end": end,
            "duration": _probe(str(final))["duration"], "captions": {"events": events, "words": len(editor.caption_words(words, start, end))},
            "plan": pl, "corrections": list(parse_corrections(brief).values())}
    side.write_text(json.dumps(meta))
    _update(render_id, path=str(final), sha256=sha, render_seconds=seconds, status="rendered", qc=None)
    return _result(render_id, meta, reused=False)


def _ffmpeg(src: str, start: float, end: float, out: Path, ass: Path | None, has_audio: bool,
            pl: dict | None = None, info: dict | None = None) -> None:
    ins = (pl or {}).get("insert")
    if pl:   # treatment layout (reaction / conversation / story / blur-fill) with its headline and captions
        vf = treatments.filter_graph(pl, info["w"], info["h"], ass.name if ass else None, bool(ins))
    else:
        vf = (f"[0:v]split[a][b];[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},boxblur=6:2,scale={W}:{H}[bg];"
              f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=30,format=yuv420p")
        if ass:   # bare file name with cwd set to its folder, so odd characters in the path cannot break the filter
            vf += f",ass={ass.name}"
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-i", str(Path(src).resolve()), "-t", f"{end - start:.2f}"]
    n = 1
    if ins:
        cmd += ["-loop", "1", "-t", f"{end - start:.2f}", "-i", str(Path(ins[0]).resolve())]
        n += 1
    if has_audio:
        graph = vf + "[v];[0:a]loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo[a]"
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        graph = vf + "[v]"
    cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]" if has_audio else f"{n}:a", "-t", f"{end - start:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", "-f", "mp4", str(out)]
    subprocess.run(cmd, check=True, cwd=out.parent, capture_output=True)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _update(render_id: int, **fields) -> None:
    fields["updated_at"] = db.now()
    db.execute(f"UPDATE desk_renders SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", *fields.values(), render_id)


def _result(render_id: int, meta: dict, reused: bool) -> dict:
    row = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    return {"id": render_id, "path": row["path"], "sha256": row["sha256"], "render_seconds": row["render_seconds"],
            "status": row["status"], "reused": reused, "duration": meta.get("duration"), "captions": meta.get("captions")}
