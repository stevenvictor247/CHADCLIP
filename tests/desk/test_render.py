import subprocess
import time

import numpy as np
import pytest

from hq import db
from hq.agents.chad import editor
from hq.desk import render, store

from .helpers import bump_rev, ffprobe, make_brief, make_job, spoken  # noqa: F401  (spoken is a fixture)


def _frame(path, t) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1", "-f", "rawvideo",
                          "-pix_fmt", "gray", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(1920, 1080).astype(float)


def test_fixture_has_known_words_and_audio(spoken):
    assert spoken["words"] and "captions" in spoken["known_words"]
    assert ffprobe(spoken["path"])["a"]["codec_name"] == "aac"
    assert float(ffprobe(spoken["path"])["format"]["duration"]) >= 75


def test_ensure_renders_makes_one_row_per_platform_and_is_idempotent(spoken):
    ids = make_job(spoken, "ensure")
    a = render.ensure_renders(ids["job"])
    assert len(a) == 2 and render.ensure_renders(ids["job"]) == a
    assert {r["platform"] for r in db.rows("SELECT platform FROM desk_renders WHERE job_id = ?", ids["job"])} == {"tiktok", "instagram"}


def test_render_is_vertical_h264_aac_with_safe_captions(spoken):
    ids = make_job(spoken, "format")
    rid = render.ensure_renders(ids["job"])[0]
    res = render.render_variant(rid)
    print(f"fixture render took {res['render_seconds']}s")
    p = ffprobe(res["path"])
    assert (p["v"]["codec_name"], p["v"]["width"], p["v"]["height"], p["v"]["pix_fmt"]) == ("h264", 1080, 1920, "yuv420p")
    assert (p["a"]["codec_name"], p["a"]["sample_rate"], p["a"]["channels"]) == ("aac", "48000", 2)
    assert 15 <= float(p["format"]["duration"]) <= 40
    assert res["status"] == "rendered" and res["sha256"] == store.sha256_file(res["path"])
    assert res["captions"]["events"] > 5

    # Captions: the style margin keeps them above the bottom 420 px ...
    ass = (store.desk_dir("renders", ids["job"]) / f"{rid}-tiktok.ass")
    assert not ass.exists()   # temp file cleaned up; check the style via a fresh write
    path = store.desk_dir("renders", ids["job"]) / "check.ass"
    render.write_ass(spoken["words"], 10, 40, path)
    margin_v = int(path.read_text().split("Style: Chad,")[1].split("\n")[0].split(",")[-1])
    assert margin_v >= render.SAFE_BOTTOM + 100
    # ... and in the pixels: against the same cut without captions, only the caption band differs.
    ref = editor.render(spoken["path"], 10, 40, store.desk_dir("renders", ids["job"]) / "ref.mp4", words=None)
    t = 2.0
    a, b = _frame(res["path"], t), _frame(ref, t)
    diff = np.abs(a - b)
    assert diff[:150].mean() < 3 and diff[-420:].mean() < 3
    assert diff[1920 - render.CAPTION_MARGIN_V - 200:1920 - render.CAPTION_MARGIN_V].mean() > 3 * max(diff[:150].mean(), 0.2)


def test_second_render_reuses_file(spoken):
    ids = make_job(spoken, "reuse")
    rid = render.ensure_renders(ids["job"])[0]
    first = render.render_variant(rid)
    t0 = time.monotonic()
    second = render.render_variant(rid)
    assert time.monotonic() - t0 < 2 and second["reused"] and not first["reused"]
    assert second["sha256"] == first["sha256"] and second["path"] == first["path"]


def test_crash_leftovers_are_recovered(spoken):
    ids = make_job(spoken, "crash")
    rid = render.ensure_renders(ids["job"])[0]
    out = store.desk_dir("renders", ids["job"])
    # crash mid-render: half-written .part, row stuck in 'rendering'
    (out / f"{rid}-tiktok.mp4.part").write_bytes(b"garbage")
    db.execute("UPDATE desk_renders SET status = 'rendering' WHERE id = ?", rid)
    res = render.render_variant(rid)
    assert res["status"] == "rendered" and not res["reused"] and not list(out.glob(f"{rid}-*.part"))
    assert ffprobe(res["path"])["v"]["height"] == 1920
    # crash after the file landed but before the row was updated: reused, not re-encoded
    db.execute("UPDATE desk_renders SET status = 'rendering', path = NULL, sha256 = NULL WHERE id = ?", rid)
    again = render.render_variant(rid)
    assert again["reused"] and again["status"] == "rendered" and again["sha256"] == res["sha256"]


def test_changed_brief_makes_old_renders_stale(spoken):
    ids = make_job(spoken, "stale")
    old = render.ensure_renders(ids["job"])
    render.render_variant(old[0])
    bump_rev(ids["job"])
    assert render.ensure_renders(ids["job"]) == []   # candidate is still on rev 1, nothing new picked yet
    assert {r["status"] for r in db.rows("SELECT status FROM desk_renders WHERE job_id = ?", ids["job"])} == {"stale"}
    with pytest.raises(ValueError, match="older brief"):
        render.render_variant(old[0])


def test_duration_is_trimmed_to_brief_max(spoken):
    ids = make_job(spoken, "long", start=5, end=65)   # 60 s cut, brief max is 40
    res = render.render_variant(render.ensure_renders(ids["job"])[0])
    assert float(ffprobe(res["path"])["format"]["duration"]) <= 40.3


def test_corrections_from_brief_fix_caption_spelling():
    b = make_brief(creative=["Captions required. Corrections: Aurora -> Aurora Studios, trailer -> Trailer."])
    fixes = render.parse_corrections(b)
    assert fixes["aurora"] == "Aurora Studios"
    words = render._corrected([{"start": 0, "end": 1, "text": "Aurora,"}, {"start": 1, "end": 2, "text": "wow"}], fixes)
    assert words[0]["text"] == "Aurora Studios" and words[1]["text"] == "wow"


def test_uncleared_asset_is_refused(spoken):
    ids = make_job(spoken, "rights")
    db.execute("UPDATE desk_assets SET rights = 'unknown' WHERE id = ?", ids["asset"])
    with pytest.raises(ValueError, match="not cleared"):
        render.render_variant(render.ensure_renders(ids["job"])[0])
