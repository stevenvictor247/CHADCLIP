import ast
import json
import subprocess
from pathlib import Path

import pytest

from hq import db
from hq.desk import qc, render, store

from .helpers import bump_rev, make_brief, make_job, spoken  # noqa: F401  (spoken is a fixture)


@pytest.fixture(scope="module")
def good(spoken):
    """One real render (job, render id) reused by the read-only checks."""
    ids = make_job(spoken, "qc-good")
    rid = render.ensure_renders(ids["job"])[0]
    render.render_variant(rid)
    return {**ids, "render": rid}


def _row(rid):
    return store.one("SELECT * FROM desk_renders WHERE id = ?", rid)


def _bad_render(spoken, tmp_path, n, vf, extra=()):
    """A render row pointing at a deliberately bad file: wrong size, silent audio, black stretch."""
    ids = make_job(spoken, n)
    rid = render.ensure_renders(ids["job"])[0]
    bad = tmp_path / f"{n}.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=20",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "20", "-vf", vf, "-pix_fmt", "yuv420p",
                    "-c:v", "libx264", "-c:a", "aac", *extra, str(bad)], check=True)
    db.execute("UPDATE desk_renders SET path = ?, sha256 = ?, status = 'rendered' WHERE id = ?",
               str(bad), store.sha256_file(bad), rid)
    return rid


def test_qc_does_not_import_render():
    tree = ast.parse(Path(qc.__file__).read_text())
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {(n.module or "") + "." + a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert not any(x.endswith("render") for x in names)


def test_good_render_passes(good):
    res = qc.check(good["render"])
    assert res["ok"], res["defects"]
    assert res["probe"]["video"]["width"] == 1080 and -23 <= res["probe"]["lufs"] <= -12
    assert any("caption" in n.lower() for n in res["needs_human"])      # captions need a human glance
    assert any("Posting copy" in n for n in res["needs_human"])          # no copy file yet
    assert _row(good["render"])["status"] == "rendered" and json.loads(_row(good["render"])["qc"])["ok"]


def test_bad_file_fails_with_timestamped_defects(spoken, tmp_path):
    rid = _bad_render(spoken, tmp_path, "qc-bad", "drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable='between(t,5,7)'")
    res = qc.check(rid)
    whats = " | ".join(d["what"] for d in res["defects"])
    assert not res["ok"] and _row(rid)["status"] == "qc_failed"
    assert "resolution is 640x360" in whats
    assert "silent" in whats or "digital silence" in whats
    assert "black frames 0:05" in whats
    assert any(d["t"] is not None and d["severity"] == "fail" for d in res["defects"])


def test_duration_outside_brief_range_fails(spoken, tmp_path):
    rid = _bad_render(spoken, tmp_path, "qc-long", "scale=640:360")
    db.execute("UPDATE desk_revisions SET brief = ? WHERE job_id = (SELECT job_id FROM desk_renders WHERE id = ?)",
               json.dumps(make_brief(duration={"min": 25, "max": 30})), rid)
    assert any("under the brief minimum" in d["what"] for d in qc.check(rid)["defects"])


def test_copy_must_carry_required_tags_and_disclosure(spoken):
    ids = make_job(spoken, "qc-copy")
    rid = render.ensure_renders(ids["job"])[0]
    render.render_variant(rid)
    copy = store.desk_dir("renders", ids["job"]) / f"{rid}-tiktok.copy.txt"
    copy.write_text("Great trailer reaction!")
    whats = [d["what"] for d in qc.check(rid)["defects"]]
    assert any("#AuroraClips" in w for w in whats) and any("disclosure" in w for w in whats)
    copy.write_text("Great trailer reaction! #ad #AuroraClips")
    assert qc.check(rid)["ok"]


def test_approve_is_tied_to_exact_file_and_revision(spoken):
    ids = make_job(spoken, "qc-approve")
    rid = render.ensure_renders(ids["job"])[0]
    res = render.render_variant(rid)
    with pytest.raises(ValueError, match="QC has not passed"):
        qc.approve(rid, res["sha256"], "steven")
    assert qc.check(rid)["ok"]
    with pytest.raises(ValueError, match="not the one"):
        qc.approve(rid, "0" * 64, "steven")
    assert not qc.is_approved(rid)
    qc.approve(rid, res["sha256"], "steven")
    row = _row(rid)
    assert (row["status"], row["approved_sha"], row["approved_rev"], row["approved_by"]) == ("approved", res["sha256"], 1, "steven")
    assert qc.is_approved(rid)

    # the file changes -> approval no longer holds
    with open(res["path"], "ab") as f:
        f.write(b"\0")
    assert not qc.is_approved(rid) and _row(rid)["status"] == "rendered"


def test_brief_revision_change_revokes_approval(spoken):
    ids = make_job(spoken, "qc-rev")
    rid = render.ensure_renders(ids["job"])[0]
    res = render.render_variant(rid)
    qc.check(rid)
    qc.approve(rid, res["sha256"], "steven")
    assert qc.is_approved(rid)
    bump_rev(ids["job"])
    assert not qc.is_approved(rid) and _row(rid)["status"] == "stale"
    with pytest.raises(ValueError):
        qc.approve(rid, res["sha256"], "steven")
