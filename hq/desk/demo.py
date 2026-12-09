"""Labeled demo: two different bounties on an owned spoken recording, run through the whole desk with local Whisper.

    HQ_DATA_DIR=<scratch> HQ_WHISPER_MODEL=<model dir or name> python -m hq.desk.demo --root ~/Desktop/CHADCLIP

Everything here is a fixture: it lands in <root>/Fixture Drafts, never Ready to Post, and the approvals are marked demo.
"""

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path


def main(argv=None) -> dict:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(Path.home() / "Desktop" / "CHADCLIP"))
    ap.add_argument("--seconds", type=int, default=75)
    a = ap.parse_args(argv)
    root = Path(a.root).expanduser()
    os.environ["CHADCLIP_READY_ROOT"] = str(root / "Ready to Post")
    os.environ["CHADCLIP_DROP_ROOT"] = str(root / "Drop Here")

    from .. import db
    from . import accounts, fixture, intake, needs, pipeline, qc, rights, store
    db.init()
    t_all = time.monotonic()
    work = store.desk_dir("demo")
    t0 = time.monotonic()
    spoken = fixture.make_spoken_fixture(work / "recording", seconds=a.seconds)
    t_fixture = time.monotonic() - t0
    src = work / "demo-owned-recording.mp4"
    shutil.copy(spoken["path"], src)

    bounties = [
        ("Aurora Studios", "Trailer reactions",
         "Post to TikTok. Clips must be 15-40 seconds with captions. Disclose every post with #ad and the paid partnership label. "
         "Include #AuroraTrailer. Do not use copyrighted music. Submit within 48 hours of posting. Deadline: December 28, 2026 11:59 PM PST. "
         "US-based audience, 1,000+ followers. Pays $2 per 1,000 views."),
        ("Pixel Pantry", "Kitchen tips",
         "Post to TikTok and Instagram Reels. Clips must be 20-45 seconds. Disclose with #sponsored and the paid partnership label. "
         "Include #PixelPantry. Music must be added in the app from the platform's library. Submit within 24 hours of posting. "
         "Deadline: December 20, 2026 6:00 PM EST. Up to 2 accounts per clipper. Pays $3 per 1,000 views."),
    ]
    jobs = []
    for i, (camp, bounty, rules) in enumerate(bounties):
        text = (f"https://bounties.example.com/demo/{camp.lower().replace(' ', '-')}\nCampaign: {camp}\nBounty: {bounty}\n"
                f"Source footage: {src.name}\n{rules}")
        r = intake.submit(text, files=[str(src)], origin="dashboard" if i == 0 else "chat", title=camp)
        store.touch(r["job_id"], title=f"[FIXTURE] {camp}")
        rights.set_membership(r["job_id"], "joined")
        aid = accounts.add("tiktok" if i == 0 else "tiktok", f"demo_{camp.lower().replace(' ', '_')}", audience="US",
                           followers=2500, verified=True, linked_clipping=True)
        accounts.set_campaign_status(aid, r["job_id"], "approved")
        jobs.append(r["job_id"])

    # real local transcription, once per source hash
    from ..agents.chad.transcribe import transcribe
    calls = []

    def transcriber(path):
        calls.append(path)
        return transcribe(path)

    stage = {}
    for jid in jobs:
        t0 = time.monotonic()
        pipeline.advance(jid, transcriber=transcriber)
        stage[jid] = round(time.monotonic() - t0, 2)
    out = {"fixture_seconds": round(t_fixture, 2), "transcriber_calls": len(calls), "jobs": []}
    for jid in jobs:
        for x in db.rows("SELECT * FROM desk_renders WHERE job_id = ? ORDER BY id", jid):
            if x["status"] == "rendered" and x["qc"] and json.loads(x["qc"]).get("ok"):
                qc.approve(x["id"], x["sha256"], "demo (fixture only, not a person)")
                store.event(jid, "rep_approved", render_id=x["id"])
        pipeline.advance(jid, transcriber=transcriber)
        pipeline.advance(jid, transcriber=transcriber)
        rows = db.rows("SELECT * FROM desk_renders WHERE job_id = ? ORDER BY id", jid)
        for x in rows:
            if x["status"] == "rendered" and x["qc"] and json.loads(x["qc"]).get("ok"):
                qc.approve(x["id"], x["sha256"], "demo (fixture only, not a person)")
        pipeline.advance(jid, transcriber=transcriber)
        out["jobs"].append({"job": jid, "stage": store.job(jid)["stage"], "stage_seconds": stage[jid],
                            "renders": [{"id": x["id"], "platform": x["platform"], "status": x["status"],
                                         "render_seconds": x["render_seconds"], "sha256": x["sha256"],
                                         "delivered": x["delivered_path"], "qc_ok": bool(x["qc"] and json.loads(x["qc"])["ok"])}
                                        for x in db.rows("SELECT * FROM desk_renders WHERE job_id = ? ORDER BY id", jid)]})
    out["total_seconds"] = round(time.monotonic() - t_all, 2)
    out["needs_me"] = [{"job": n["job_id"], "text": n["text"][:120]} for n in needs.needs_me()]
    print(json.dumps(out, indent=2))
    return out


if __name__ == "__main__":
    main()
