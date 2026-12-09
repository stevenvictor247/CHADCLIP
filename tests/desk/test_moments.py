import json
from pathlib import Path

from hq import db
from hq.desk import brief, moments, store

BRIEF = ("Campaign: Wildlife\nBounty: Quokka\nClips must feature the quokka rescue story.\n"
         "Videos should be 15-59 seconds.\nDo not use copyrighted music.\n")


def setup_module(_):
    db.init()
    store.init()


def long_transcript(hot=(), after=None, total=2400):
    """~40 min of 5 s filler segments, with strong 40 s stories starting at each `hot` time."""
    segs = [{"start": float(t), "end": float(t + 5), "text": f"We walked around block number {t} for a while."}
            for t in range(0, total, 5)]
    for h in hot:
        for _k, s in enumerate(segs):
            if h <= s["start"] < h + 40:
                n = int((s["start"] - h) // 5)
                s["text"] = {0: "Why does nobody talk about the Quokka rescue plan?",
                             7: "And that's why the rescue works."}.get(n, f"The rescue team moved carefully on step {n}.")
    for t, text in (after or {}).items():
        segs[int(t // 5)]["text"] = text
    return {"segments": segs, "words": [{"start": s["start"], "end": s["end"], "text": w}
                                         for s in segs for w in s["text"].split()][:50]}


class Fake:
    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, path):
        self.calls.append(path)
        return self.table[Path(path).read_text()]


def make_job(tmp_path, tag, content, name="ep.mp4", rights="cleared", ranges=None, extra_assets=()):
    d = tmp_path / tag
    d.mkdir(exist_ok=True)
    files = [(name, content, rights, ranges)] + list(extra_assets)
    now = db.now()
    b = brief.extract(BRIEF)
    jid = db.execute("INSERT INTO desk_jobs (fingerprint, title, rev, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                     f"{tag}-{now}-{id(d)}", tag, now, now)
    db.execute("INSERT INTO desk_revisions (job_id, rev, raw_text, text_sha, brief, created_at) VALUES (?, 1, ?, ?, ?, ?)",
               jid, BRIEF, store.sha256_text(BRIEF), json.dumps(b), now)
    aids = []
    for n, c, r, rg in files:
        p = d / n
        p.write_text(c)
        aids.append(db.execute(
            "INSERT INTO desk_assets (job_id, path, name, sha256, rights, ranges, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            jid, str(p), n, store.sha256_file(p), r, json.dumps(rg or []), now))
    return jid, aids


def cands(jid):
    return db.rows("SELECT * FROM desk_candidates WHERE job_id = ? AND status != 'dropped' ORDER BY start_s", jid)


def test_cache_by_sha_even_for_renamed_copy(tmp_path):
    fake = Fake({"cache-a": long_transcript()})
    j1, (a1,) = make_job(tmp_path, "c1", "cache-a")
    j2, (a2,) = make_job(tmp_path, "c2", "cache-a", name="renamed copy.mov")
    assert moments.transcript_for(a1) is None
    assert moments.transcribe_asset(a1, fake)["source"] == "fresh"
    assert moments.transcribe_asset(a1, fake)["source"] == "cache"
    assert moments.transcribe_asset(a2, fake)["source"] == "cache"
    assert len(fake.calls) == 1
    assert len(moments.transcript_for(a2)["segments"]) == 480


def test_single_strong_cut_fields_and_idempotent(tmp_path):
    fake = Fake({"one": long_transcript(hot=[600])})
    jid, _ = make_job(tmp_path, "one", "one")
    ids = moments.shortlist(jid, transcriber=fake)
    assert len(ids) == 1   # only one earns it
    c = cands(jid)[0]
    assert (c["start_s"], c["end_s"]) == (600, 640) and c["status"] == "picked"
    assert "Quokka" in c["hook"] and "Quokka" in c["context"]
    assert "rescue works" in c["payoff"] and "quokka" in c["fit"].lower()
    assert json.loads(c["flags"]) == []
    assert moments.shortlist(jid, transcriber=fake) == ids
    assert len(cands(jid)) == 1


def test_ranges_restrict_search(tmp_path):
    t = long_transcript(hot=[600, 1500])
    jid, _ = make_job(tmp_path, "rng", "rng", ranges=[[1450, 1600]])
    moments.shortlist(jid, transcriber=Fake({"rng": t}))
    assert [(c["start_s"], c["end_s"]) for c in cands(jid)] == [(1500, 1540)]


def test_rights_uncleared_skipped(tmp_path):
    fake = Fake({"ok": long_transcript(hot=[600]), "nope": long_transcript(hot=[900])})
    jid, _ = make_job(tmp_path, "rts", "ok", extra_assets=[("b.mp4", "nope", "unknown", None)])
    moments.shortlist(jid, transcriber=fake)
    assert len(fake.calls) == 1
    assert [c["start_s"] for c in cands(jid)] == [600]


def test_misleading_cut_flag_not_picked(tmp_path):
    t = long_transcript(hot=[600, 1500], after={1540: "Just kidding, none of that is true."})
    jid, _ = make_job(tmp_path, "mis", "mis")
    moments.shortlist(jid, transcriber=Fake({"mis": t}))
    by = {c["start_s"]: c for c in cands(jid)}
    assert by[600]["status"] == "picked" and json.loads(by[600]["flags"]) == []
    assert any(f.startswith("misleading_cut") and "kidding" in f for f in json.loads(by[1500]["flags"]))
    assert by[1500]["status"] == "shortlist"


def test_not_true_flag(tmp_path):
    t = long_transcript(hot=[600], after={640: "That is not true, by the way."})
    jid, _ = make_job(tmp_path, "nt", "nt")
    moments.shortlist(jid, transcriber=Fake({"nt": t}))
    assert any(f.startswith("misleading_cut") for f in json.loads(cands(jid)[0]["flags"]))


def test_overlap_flag_across_jobs(tmp_path):
    t = {"ov": long_transcript(hot=[600])}
    j1, _ = make_job(tmp_path, "ov1", "ov")
    j2, _ = make_job(tmp_path, "ov2", "ov", name="same-but-renamed.mp4")
    moments.shortlist(j1, transcriber=Fake(t))
    moments.shortlist(j2, transcriber=Fake(t))
    assert f"overlap:{j1}" in json.loads(cands(j2)[0]["flags"])
    assert json.loads(cands(j1)[0]["flags"]) == []


def test_editorial_packet(tmp_path):
    jid, _ = make_job(tmp_path, "pk", "pk")
    moments.shortlist(jid, transcriber=Fake({"pk": long_transcript(hot=[600])}))
    text = moments.editorial_packet(jid)
    assert "copyrighted music" in text and "Do not use" in text
    assert "[9:40]" in text and "[10:00]" in text and "[10:40]" in text   # 20 s of context each side
    assert "> [10:00] Why does nobody" in text
    assert (store.desk_dir("packets") / f"job-{jid}.md").read_text() == text
