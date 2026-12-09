import json
import subprocess

import pytest

from hq.desk import moments, qc, render, store, treatments

from .helpers import ffprobe, make_brief, make_job, spoken  # noqa: F401  (spoken is a fixture)

BRIEF_STORY = make_brief()


def W(text, start, dur=0.3, gap=0.05):
    """Words from a string, evenly timed."""
    out, t = [], start
    for tok in text.split():
        out.append({"start": round(t, 2), "end": round(t + dur, 2), "text": tok})
        t += dur + gap
    return out


# ---------------------------------------------------------------- selection

def test_default_is_conversation_and_story_marker_picks_story():
    b = make_brief()
    assert treatments.choose(b, [], "Always read the brief before you cut.")["treatment"] == "conversation"
    c = treatments.choose(b, [], "So one time this guy walked into the gym and everybody left.")
    assert c["treatment"] == "story" and c["source"] == "heuristic"


def test_facecam_or_gaming_cues_pick_reaction():
    b = make_brief()
    assert treatments.choose(b, ["facecam:0.7,0.05,0.28,0.25"], "ok")["treatment"] == "reaction"
    gaming = make_brief(creative=["Gameplay reaction clips from the stream, clutch moments."])
    assert treatments.choose(gaming, [], "ahh almost almost")["treatment"] == "reaction"


def test_brief_overrides_candidate_overrides_heuristic():
    b = make_brief(creative=["Treatment: story. Speaker: Max Dole. Facecam: 0.70,0.05,0.28,0.25"])
    c = treatments.choose(b, ["treatment:conversation"], "plain words")
    assert c["treatment"] == "story" and c["source"] == "brief" and c["speaker"] == "Max Dole"
    assert c["facecam"] == [0.7, 0.05, 0.28, 0.25]
    c2 = treatments.choose(make_brief(), ["treatment:reaction", "speaker:Ann"], "plain words")
    assert c2["treatment"] == "reaction" and c2["source"] == "candidate" and c2["speaker"] == "Ann"
    assert treatments.parse_facecam("Facecam: x=0.7 y=0.1 w=0.2 h=0.2") == [0.7, 0.1, 0.2, 0.2]
    assert treatments.parse_facecam("facecam 960,0,320,180", 1280, 720) == [0.75, 0.0, 0.25, 0.25]


def test_settings_are_stored_on_the_candidate(spoken):
    ids = make_job(spoken, "tr-store")
    flags = treatments.set_candidate(ids["cand"], treatment="story", speaker="Max", facecam=(0.7, 0.05, 0.28, 0.25))
    assert "treatment:story" in flags and "facecam:0.7,0.05,0.28,0.25" in flags
    treatments.set_candidate(ids["cand"], treatment="reaction")
    parsed = treatments.parse_flags(store.jl(store.one("SELECT flags FROM desk_candidates WHERE id = ?", ids["cand"])["flags"], []))
    assert parsed["treatment"] == "reaction" and parsed["speaker"] == "Max" and parsed["facecam"] == [0.7, 0.05, 0.28, 0.25]
    with pytest.raises(ValueError):
        treatments.set_candidate(ids["cand"], treatment="nonsense")


# ---------------------------------------------------------------- headline

TEXT = ("Welcome back everybody. Clavicular said you should never drink alcohol, not even one beer. "
        "Honestly I think it costs about 3000 dollars a year. Do you know why?")


def test_headline_uses_only_transcript_words_and_exact_quotes():
    words = W(TEXT, 0)
    transcript = [w["text"] for w in words]
    for kind in ("conversation", "story", "reaction"):
        h = treatments.headline(words, "Max", kind)
        assert h["text"], kind
        assert treatments.audit_headline(h["text"], transcript, "Max") == [], (kind, h["text"])
        assert h["quote"].replace(",", "") in " ".join(transcript).replace(",", "")
    h = treatments.headline(words, "Max", "conversation")
    assert "Welcome" not in h["text"]               # greetings are not headline material
    assert "never" in h["text"].lower()             # negation/number-bearing sentence wins and is kept whole


def test_headline_audit_catches_invented_words_and_inexact_quotes():
    tr = "he did not win the round".split()
    assert treatments.audit_headline("Max says: “he did not win”", tr, "Max") == []
    assert treatments.audit_headline("Max says: “he did win”", tr, "Max")                    # dropped the 'not'
    assert treatments.audit_headline("Max says: “he did not win” shockingly", tr, "Max")    # invented word outside the quote
    assert treatments.audit_headline("Max says: “he lost”", tr, "Max")


def test_headline_keeps_numbers_and_hedges_when_shortening():
    words = W("Look at this long setup that goes on and on, I think it was probably 3000 dollars, but who knows.", 0)
    h = treatments.headline(words, None, "conversation")
    assert "3000" in h["text"] or "probably" in h["text"]
    assert treatments.audit_headline(h["text"], [w["text"] for w in words]) == []


def test_headline_fits_two_lines():
    words = W(TEXT, 0)
    h = treatments.headline(words, "Max", "conversation")
    lines, fs, fits = treatments.fit_text(h["text"])
    assert fits and len(lines) <= 2 and 40 <= fs <= 58


# ---------------------------------------------------------------- captions

def test_caption_groups_are_two_to_five_words_by_speech():
    words = W("so the first rule is simple", 0) + W("always read the brief before you cut a single frame.", 3.0) \
        + W("Done.", 8.0)
    groups = treatments.caption_groups(words, 0, 12)
    sizes = [len(g["words"]) for g in groups]
    assert sum(sizes) == len(words)
    for i, g in enumerate(groups):           # 2-5 words; a lone word only when silence isolates it
        assert len(g["words"]) <= 5
        if len(g["words"]) == 1:
            assert g["start"] - groups[i - 1]["end"] > 0.8 if i else True
    assert groups[0]["words"][-1]["text"] == "simple" or groups[0]["end"] <= 3.0   # the pause splits phrases


def test_accent_follows_the_spoken_word(spoken):
    words = [w for w in spoken["words"] if 10 <= w["start"] < 40]
    groups = treatments.caption_groups(words, 10, 40)
    events = treatments.caption_events(groups, 10)
    assert events
    for g in groups:
        for w in g["words"]:
            mid = (w["start"] + w["end"]) / 2 - 10
            live = [e for e in events if e["t0"] <= mid < e["t1"]]
            assert len(live) == 1
            assert live[0]["texts"][live[0]["word"]] == w["text"]      # the accent sits on the word being spoken
    # one stable event stream: phrases never overlap in time
    for a, b in zip(events, events[1:]):
        assert a["t1"] <= b["t0"] + 1e-6


def test_ass_has_one_accent_colour_and_one_position(tmp_path):
    words = W("always read the brief before you cut", 0)
    pl = treatments.plan(words, 0, 4, make_brief(), ["speaker:Max"], 1280, 720)
    p = tmp_path / "c.ass"
    n = treatments.write_ass(pl, 4, p)
    text = p.read_text(encoding="utf-8")
    assert n == len(pl["events"]) and text.count(treatments.ACCENT) == n
    assert "\\pos" not in text and "\\an" not in text          # one style-level position for every phrase


# ---------------------------------------------------------------- layout, safe area, fallback

@pytest.mark.parametrize("flags,treat", [(["treatment:conversation"], "conversation"), (["treatment:story"], "story"),
                                         (["treatment:reaction", "facecam:0.7,0.05,0.28,0.25"], "reaction")])
def test_everything_burned_in_stays_in_the_safe_area(flags, treat):
    words = W(TEXT, 0)
    pl = treatments.plan(words, 0, 12, make_brief(), flags + ["speaker:Max Dole"], 1280, 720)
    assert pl["treatment"] == treat and pl["effective"] == treat
    for k in ("headline", "premise", "captions"):
        if k in pl["rects"]:
            assert treatments.inside_safe(pl["rects"][k]), (k, pl["rects"][k])
    assert not any("safe area" in n for n in pl["notes"])
    assert ("premise" in pl["rects"]) == (treat == "story")


def test_reaction_without_facecam_falls_back_to_blur_and_says_so():
    pl = treatments.plan(W(TEXT, 0), 0, 12, make_brief(), ["treatment:reaction"], 1280, 720)
    assert pl["treatment"] == "reaction" and pl["effective"] == "blur" and pl["facecam"] is None
    assert any("facecam" in n.lower() and "blur" in n.lower() for n in pl["notes"])
    assert "[bg][fg]overlay" in treatments.filter_graph(pl, 1280, 720, None)


def test_reaction_layout_panels_do_not_overlap_text_cores():
    pl = treatments.plan(W(TEXT, 0), 0, 12, make_brief(), ["treatment:reaction", "facecam:0.7,0.05,0.28,0.25"], 1280, 720)
    g, f = pl["rects"]["game"], pl["rects"]["face"]
    assert g[1] + g[3] <= f[1] and f[1] + f[3] <= treatments.SAFE[3]
    assert pl["decisive_t"] is not None and any("Decisive" in n for n in pl["notes"])


# ---------------------------------------------------------------- cut rules

def test_tighten_window_skips_greeting_and_dead_air():
    words = W("Hey everybody welcome back.", 10.0) + W("Never trust a clip without the brief.", 14.0) + W("That is the rule.", 18.0)
    s, e, notes = moments.tighten_window(words, 10.0, 25.0)
    assert 13.5 < s <= 14.0 and e < 20.5 and notes          # starts at the first useful word, stops after the last
    s2, e2, _ = moments.tighten_window(words, 14.0, 19.3)
    assert s2 == 14.0 and e2 >= words[-1]["end"]            # an already-tight cut is left alone, last word is finished


# ---------------------------------------------------------------- real renders

def _render(spoken, n, flags, brief=None):
    ids = make_job(spoken, n, brief=brief)
    treatments.set_candidate(ids["cand"], speaker="Max Dole", **flags)
    rid = render.ensure_renders(ids["job"])[0]
    res = render.render_variant(rid)
    print(f"{n}: render {res['render_seconds']}s")
    side = json.loads((store.desk_dir("renders", ids["job"]) / f"{rid}-tiktok.json").read_text())
    return rid, res, side


def _check_file(res):
    p = ffprobe(res["path"])
    assert (p["v"]["codec_name"], p["v"]["width"], p["v"]["height"], p["v"]["pix_fmt"]) == ("h264", 1080, 1920, "yuv420p")
    assert p["a"]["codec_name"] == "aac" and p["a"]["sample_rate"] == "48000"
    assert 8 <= float(p["format"]["duration"]) <= 41


def test_render_conversation(spoken):
    rid, res, side = _render(spoken, "tr-conv", {"treatment": "conversation"})
    _check_file(res)
    assert side["plan"]["effective"] == "conversation" and side["plan"]["headline"].startswith("Max Dole")
    q = qc.check(rid)
    assert q["ok"], q["defects"]
    assert q["checks"]["sha256"] == res["sha256"]
    assert {"safe_area", "muted_readability", "audio_edges", "headline_matches_transcript"} <= set(q["checks"]["performed"])


def test_render_story_with_insert(spoken, tmp_path):
    img = tmp_path / "insert.png"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=640x480", "-frames:v", "1", str(img)], check=True)
    rid, res, side = _render(spoken, "tr-story", {"treatment": "story", "insert": f"{img}@14-18"})
    _check_file(res)
    assert side["plan"]["effective"] == "story" and "premise" in side["plan"]["rects"] and side["plan"]["insert"]
    q = qc.check(rid)
    assert q["ok"], q["defects"]


def test_render_reaction_with_facecam(spoken):
    rid, res, side = _render(spoken, "tr-react", {"treatment": "reaction", "facecam": (0.7, 0.05, 0.28, 0.25)})
    _check_file(res)
    assert side["plan"]["effective"] == "reaction"
    q = qc.check(rid)
    assert q["ok"], q["defects"]
    assert "decisive_frame" in q["checks"]["performed"]
    assert any("Decisive" in n or "decisive" in n for n in q["needs_human"])


def test_render_reaction_without_facecam_is_blur_fill_with_needs_human(spoken):
    rid, res, side = _render(spoken, "tr-fallback", {"treatment": "reaction"})
    _check_file(res)
    assert side["plan"]["effective"] == "blur"
    q = qc.check(rid)
    assert q["ok"], q["defects"]
    assert any("facecam" in n.lower() and "blur-fill" in n.lower() for n in q["needs_human"])


def test_qc_records_checks_against_the_exact_sha(spoken):
    rid, res, _ = _render(spoken, "tr-sha", {"treatment": "conversation"})
    q = qc.check(rid)
    assert q["checks"]["sha256"] == q["sha256"] == res["sha256"] and q["checks"]["performed"]
    stored = json.loads(store.one("SELECT qc FROM desk_renders WHERE id = ?", rid)["qc"])
    assert stored["checks"]["sha256"] == res["sha256"]


def test_qc_fails_a_headline_with_invented_words(spoken):
    rid, res, side = _render(spoken, "tr-bad-head", {"treatment": "conversation"})
    f = store.desk_dir("renders", store.one("SELECT job_id FROM desk_renders WHERE id = ?", rid)["job_id"]) / f"{rid}-tiktok.json"
    side["plan"]["headline"] = "Max says: “totally invented claim about zebras”"
    f.write_text(json.dumps(side))
    q = qc.check(rid)
    assert not q["ok"] and any("headline does not match" in d["what"] for d in q["defects"])
