"""Editing treatments for a picked candidate: reaction, conversation, story. Plain code, no paid APIs.

Steven's standard (CHADCLIP Editing Prompt) turned into data: which treatment fits, a headline/premise built only from the
transcript's own words, caption phrases of 2-5 words with one accent word synced to speech, and the layout rectangles the
renderer draws and qc re-checks. Nothing here touches ffmpeg except filter_graph(), which only builds a string.

Per-candidate settings live in the candidate's existing `flags` JSON list as 'key:value' strings
(treatment:, facecam:, speaker:, focus:, decisive:, insert:); the brief can override via lines such as
'Treatment: story', 'Facecam: 0.70,0.05,0.28,0.25' (fractions of the source), 'Speaker: Max', 'Focus: 0.4'.
"""

import json
import re

from .. import db
from . import brief as briefmod
from . import store

W, H = 1080, 1920
SAFE = (60, 150, 1020, 1500)                 # x0, y0, x1, y1: nothing burned in may leave this box
TREATMENTS = ("reaction", "conversation", "story")
ACCENT = "&H005C3BFF"                        # pink-red (ASS is BGR): #FF3B5C
CAP_FONT, CAP_SIZE = "Arial Black", 62
PRE_ROLL, POST_ROLL = 0.15, 0.40
CONNECTIVES = {"says", "asks", "tells", "the", "story", "on"}   # the only words a headline may add around a quote
GAP_BREAK = 0.35

_NEG = re.compile(r"^(not|no|never|don't|didn't|doesn't|isn't|wasn't|won't|can't|cannot|couldn't|wouldn't|nobody|none)$")
_HEDGE = re.compile(r"^(maybe|might|probably|perhaps|think|guess|apparently|allegedly|supposedly|roughly|about|around)$")
_BOLD = re.compile(r"^(never|always|nobody|everyone|biggest|best|worst|secret|truth|crazy|insane|wrong|mistake|only|"
                   r"million|billion|shocking)$")
_GAME = re.compile(r"\b(game|gameplay|gaming|stream|streamer|twitch|fortnite|valorant|warzone|minecraft|clutch|facecam|"
                   r"reaction|react|ranked|lobby|squad|respawn|headshot|speedrun)\b", re.I)
_STORY = re.compile(r"\b(one time|this one time|story|i remember|this guy|this dude|when i was|back in|last week|"
                    r"he told me|she told me|and then he|and then she|so basically|years ago|used to)\b", re.I)
_REACT_SAY = re.compile(r"\b(almost|no way|oh my god|let's go|lets go|what the|are you kidding|nooo+|ahh+)\b", re.I)


def toks(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _t(w: dict) -> str:
    return w["text"].strip()


# ---------------------------------------------------------------- settings (flags + brief)

def _brief_text(brief: dict) -> str:
    parts = []
    for n in ("creative", "campaign", "bounty"):
        try:
            v = briefmod.value(brief, n)
        except KeyError:
            continue
        parts.append("\n".join(v) if isinstance(v, list) else str(v or ""))
    return "\n".join(parts)


def _rect(nums: list[float], src_w=None, src_h=None):
    if len(nums) != 4:
        return None
    x, y, w, h = nums
    if max(nums) > 1.0:
        if not (src_w and src_h):
            return None
        x, y, w, h = x / src_w, y / src_h, w / src_w, h / src_h
    if w <= 0.02 or h <= 0.02 or x < 0 or y < 0 or x + w > 1.001 or y + h > 1.001:
        return None
    return [round(x, 4), round(y, 4), round(w, 4), round(h, 4)]


def parse_facecam(text: str, src_w=None, src_h=None):
    m = re.search(r"facecam\s*[:=]?\s*((?:[xywh]\s*=\s*)?[\d.]+(?:\s*[,\s]\s*(?:[xywh]\s*=\s*)?[\d.]+){3})", text, re.I)
    return _rect([float(n) for n in re.findall(r"[\d.]+", re.sub(r"[xywh]\s*=", "", m.group(1)))], src_w, src_h) if m else None


def parse_flags(flags) -> dict:
    """{'treatment':..,'facecam':[..],'speaker':..,'focus':..,'decisive':..,'insert':(path,t0,t1)} from 'key:value' flag strings."""
    out = {}
    for f in flags or []:
        k, _, v = str(f).partition(":")
        v = v.strip()
        if k == "treatment" and v in TREATMENTS:
            out["treatment"] = v
        elif k == "facecam":
            r = _rect([float(n) for n in re.findall(r"[\d.]+", v)])
            if r:
                out["facecam"] = r
        elif k == "speaker" and v:
            out["speaker"] = v
        elif k in ("focus", "decisive"):
            try:
                out[k] = float(v)
            except ValueError:
                pass
        elif k == "insert":
            m = re.match(r"(.+)@([\d.]+)-([\d.]+)$", v)
            if m:
                out["insert"] = (m.group(1), float(m.group(2)), float(m.group(3)))
    return out


def parse_brief(brief: dict, src_w=None, src_h=None) -> dict:
    text = _brief_text(brief)
    out = {}
    m = re.search(r"(?:treatment|layout|style)\s*[:=]\s*(reaction|conversation|story)\b", text, re.I)
    if m:
        out["treatment"] = m.group(1).lower()
    fc = parse_facecam(text, src_w, src_h)
    if fc:
        out["facecam"] = fc
    m = re.search(r"(?i:speaker|creator)\s*:\s*([A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2})", text)
    if m:
        out["speaker"] = m.group(1)
    m = re.search(r"focus\s*[:=]\s*([\d.]+)", text, re.I)
    if m and 0 <= float(m.group(1)) <= 1:
        out["focus"] = float(m.group(1))
    return out


def parse_corrections(brief: dict) -> dict[str, str]:
    text = " ".join(briefmod.value(brief, "creative") or [])
    return {a.strip().lower(): b.strip() for a, b in re.findall(r"([\w' ]{2,40}?)\s*(?:->|=>|→)\s*([\w' .-]{1,60})", text)}


def set_candidate(cand_id: int, **kw) -> list[str]:
    """Store explicit settings on the candidate (its flags JSON): treatment=, facecam=(x,y,w,h), speaker=, focus=, decisive=, insert=."""
    row = store.one("SELECT flags FROM desk_candidates WHERE id = ?", cand_id)
    if not row:
        raise ValueError(f"no candidate {cand_id}")
    flags = store.jl(row["flags"], [])
    for k, v in kw.items():
        if v is None:
            continue
        if k == "treatment" and v not in TREATMENTS:
            raise ValueError(f"treatment must be one of {', '.join(TREATMENTS)}")
        flags = [f for f in flags if not str(f).startswith(k + ":")]
        flags.append(f"{k}:{','.join(str(x) for x in v) if isinstance(v, (list, tuple)) and k == 'facecam' else v}")
    db.execute("UPDATE desk_candidates SET flags = ? WHERE id = ?", json.dumps(flags), cand_id)
    return flags


def note_auto(cand_id: int, treatment: str) -> None:
    """Remember the heuristic choice on the candidate (treatment_auto:x); an explicit treatment: flag always wins."""
    row = store.one("SELECT flags FROM desk_candidates WHERE id = ?", cand_id)
    if not row:
        return
    flags = store.jl(row["flags"], [])
    new = [f for f in flags if not str(f).startswith("treatment_auto:")] + [f"treatment_auto:{treatment}"]
    if new != flags:
        db.execute("UPDATE desk_candidates SET flags = ? WHERE id = ?", json.dumps(new), cand_id)


# ---------------------------------------------------------------- choosing

def choose(brief: dict, flags, window_text: str, src_w=None, src_h=None) -> dict:
    """Pick the treatment. Order: brief override, candidate flag, heuristics. Returns settings with a 'source' of the choice."""
    b, f = parse_brief(brief, src_w, src_h), parse_flags(flags)
    facecam = f.get("facecam") or b.get("facecam")
    out = {"facecam": facecam, "speaker": f.get("speaker") or b.get("speaker"), "focus": f.get("focus", b.get("focus")),
           "decisive": f.get("decisive"), "insert": f.get("insert")}
    if b.get("treatment"):
        out.update(treatment=b["treatment"], source="brief")
    elif f.get("treatment"):
        out.update(treatment=f["treatment"], source="candidate")
    else:
        cues = len(_GAME.findall(_brief_text(brief))) + len(_GAME.findall(window_text)) + len(_REACT_SAY.findall(window_text))
        if facecam or cues >= 3:
            t = "reaction"
        elif _STORY.search(window_text):
            t = "story"
        else:
            t = "conversation"
        out.update(treatment=t, source="heuristic")
    return out


# ---------------------------------------------------------------- headline / premise

def _sentences(words: list[dict]) -> list[list[dict]]:
    out, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        gap = words[i + 1]["start"] - w["end"] if i + 1 < len(words) else 9
        if _t(w)[-1:] in ".?!" or gap > 0.8:
            out.append(cur)
            cur = []
    return out + ([cur] if cur else [])


_GREET = re.compile(r"^(hey|hi|hello|yo|welcome|what's up|whats up|good morning|good evening|good afternoon|"
                    r"thanks for|thank you for|subscribe|like and)\b", re.I)


def _score(ws: list[dict]) -> int:
    ts = [t for w in ws for t in toks(_t(w))]
    text = " ".join(_t(w) for w in ws)
    s = 3 * ("?" in text) + 3 * any(c.isdigit() for c in text) + 3 * any(_BOLD.match(t) for t in ts)
    s += 2 * any(_NEG.match(t) for t in ts) + 1 * any(_HEDGE.match(t) for t in ts) + 2 * (4 <= len(ts) <= 14)
    return s - 6 * bool(_GREET.match(text.strip()))


def _clean(ws: list[dict]) -> str:
    return " ".join(_t(w) for w in ws).strip().rstrip(",;:-").strip()


def pick_phrase(words: list[dict], max_words: int = 10, first: bool = False) -> tuple[str, bool]:
    """(exact transcript words, shortened?) of the most headline-worthy sentence, or the first real one if `first`."""
    sents = [s for s in _sentences(words) if toks(_clean(s))]
    if not sents:
        return "", False
    if first:
        sents = [s for s in sents if not _GREET.match(_clean(s))] or sents
        best = sents[0]
    else:
        best = max(sents, key=lambda s: (_score(s), -sents.index(s)))
    if len(best) <= max_words + 2:
        return _clean(best), False
    # long sentence: clauses at commas, keep one that carries a negation/number/hedge if the sentence has one
    clauses, cur = [], []
    for w in best:
        cur.append(w)
        if _t(w)[-1:] in ",;:":
            clauses.append(cur)
            cur = []
    if cur:
        clauses.append(cur)
    sensitive = {t for w in best for t in toks(_t(w)) if _NEG.match(t) or _HEDGE.match(t) or t.isdigit()}
    cands = [c for c in clauses if len(c) <= max_words + 2] or [best[:max_words]]
    pick = max(cands, key=lambda c: (_score(c) + 4 * bool(sensitive & {t for w in c for t in toks(_t(w))}), -cands.index(c)))
    short = len(pick) < len(best)
    return _clean(pick), short


def _name(speaker) -> str:
    return (speaker or "").strip()


def headline(words: list[dict], speaker: str | None, kind: str) -> dict:
    """{'text', 'quote', 'shortened'}: only exact transcript words inside quotes, plus says/asks/tells/the/story/on around them.

    reaction: the quoted line alone. conversation: Speaker says/asks: "line". story: premise box, Speaker tells the story: "first line"."""
    for mw in (10, 8, 6, 5):          # shorten the quote until the bar can hold it in two lines
        out = _headline(words, speaker, kind, mw)
        if not out["text"] or fit_text(out["text"])[2]:
            break
    return out


def _headline(words, speaker, kind, max_words) -> dict:
    quote, short = pick_phrase(words, max_words, first=(kind == "story"))
    if not quote:
        return {"text": "", "quote": "", "shortened": False}
    q = quote.rstrip(".!,;:")
    if short:
        q += "…"
    q = q.replace('"', "").replace("“", "").replace("”", "")
    name = _name(speaker)
    if kind == "reaction" or not name:
        text = f"“{q}”"
    elif kind == "story":
        text = f"{name} tells the story: “{q}”"
    else:
        text = f"{name} {'asks' if q.rstrip('…').endswith('?') else 'says'}: “{q}”"
    return {"text": text, "quote": quote, "shortened": short}


def audit_headline(text: str, transcript_words: list[str], speaker: str | None = None, extra: list[str] = ()) -> list[str]:
    """Words in a headline that the transcript does not back: quotes must be exact contiguous transcript words, the rest
    may only be connectives, the speaker's name, or brief corrections. Empty list means clean."""
    tt = toks(" ".join(transcript_words))
    allowed = CONNECTIVES | set(toks(speaker or "")) | set(toks(" ".join(extra)))
    problems = []
    inside = re.findall(r"[“\"]([^”\"]*)[”\"]", text)
    for q in inside:
        qt = toks(q.replace("…", ""))
        ok = any(tt[i:i + len(qt)] == qt for i in range(len(tt) - len(qt) + 1)) if qt else True
        ex = set(toks(" ".join(extra)))
        if not ok and ex & set(qt):   # a brief correction may have rewritten a word: every other word must still be transcript
            ok = all(t in set(tt) | ex for t in qt)
        if not ok:
            problems.append(f"quote is not exact transcript words: {q}")
    outside = re.sub(r"[“\"][^”\"]*[”\"]", " ", text)
    for t in toks(outside):
        if t not in allowed:
            problems.append(f"word not in transcript: {t}")
    return problems


# ---------------------------------------------------------------- captions

def caption_groups(words: list[dict], start: float, end: float, max_words: int = 4) -> list[dict]:
    """Phrases of 2-5 words grouped by speech: break at pauses and punctuation, never a lone word unless it stands alone.
    Each group: {words:[{text,start,end}], start, end} in source seconds, words clamped to the cut."""
    ws = [{**w, "text": _t(w), "end": min(w["end"], end + 0.6)} for w in words
          if w.get("text") and start <= w["start"] < end and w["end"] <= end + 0.6]
    groups, cur = [], []
    for i, w in enumerate(ws):
        cur.append(w)
        nxt = ws[i + 1] if i + 1 < len(ws) else None
        gap = nxt["start"] - w["end"] if nxt else 9
        stop = len(cur) >= max_words or gap > GAP_BREAK or (len(cur) >= 2 and w["text"][-1:] in ".?!,;:")
        if len(cur) == 1 and w["text"][-1:] in ".?!,;:" and gap <= 0.8:
            stop = False          # do not strand one word when the next follows right away
        if stop or nxt is None:
            groups.append(cur)
            cur = []
    for i in range(len(groups) - 1, 0, -1):   # a stranded single word joins its neighbour when that stays within 5 words
        g = groups[i]
        if len(g) == 1 and len(groups[i - 1]) <= 4 and g[0]["start"] - groups[i - 1][-1]["end"] <= 0.8:
            groups[i - 1] += groups.pop(i)
    return [{"words": g, "start": g[0]["start"], "end": g[-1]["end"]} for g in groups]


def _ass_time(t: float) -> str:
    t = max(t, 0.0)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def caption_events(groups: list[dict], start: float) -> list[dict]:
    """One event per spoken word: the whole phrase stays up, the current word wears the accent. Times are output seconds."""
    ev = []
    for gi, g in enumerate(groups):
        nxt_start = groups[gi + 1]["start"] if gi + 1 < len(groups) else None
        g_end = g["end"] + 0.12
        if nxt_start is not None:
            g_end = min(g_end, nxt_start)
        for i, w in enumerate(g["words"]):
            t0 = w["start"]
            t1 = g["words"][i + 1]["start"] if i + 1 < len(g["words"]) else g_end
            t1 = max(t1, t0 + 0.05)
            ev.append({"group": gi, "word": i, "t0": round(t0 - start, 3), "t1": round(t1 - start, 3),
                       "texts": [x["text"] for x in g["words"]], "word_start": round(w["start"] - start, 3),
                       "word_end": round(w["end"] - start, 3)})
    return ev


# ---------------------------------------------------------------- layout

def fit_text(text: str, max_w: int = 900, font_max: int = 58, font_min: int = 40, max_lines: int = 2):
    """Greedy wrap by character budget; shrink the font until it fits. Returns (lines, font_size, fits)."""
    words = text.split()
    for fs in range(font_max, font_min - 1, -2):
        budget = int(max_w / (0.64 * fs))
        lines, cur = [], ""
        for w in words:
            if cur and len(cur) + 1 + len(w) > budget:
                lines.append(cur)
                cur = w
            else:
                cur = f"{cur} {w}".strip()
        lines.append(cur)
        if len(lines) <= max_lines and all(len(x) <= budget for x in lines):
            return lines, fs, True
    return lines, font_min, False


def inside_safe(rect) -> bool:
    x, y, w, h = rect
    return x >= SAFE[0] and y >= SAFE[1] and x + w <= SAFE[2] and y + h <= SAFE[3]


def layout_for(treatment: str, effective: str) -> dict:
    """Pixel geometry per layout (x, y, w, h). Captions: baseline y is the bottom of the 2-line caption box."""
    if effective == "reaction":
        return {"game": [0, 150, 1080, 790], "face": [0, 940, 1080, 560], "caption_bottom": 980,
                "headline_y": 170}
    if effective == "story":
        return {"caption_bottom": 1060, "premise_y": 1200, "headline_y": None}
    return {"caption_bottom": 1360, "headline_y": 170}     # conversation and blur-fill fallback


def _caption_rect(bottom: int, lines: int = 2) -> list[int]:
    h = int(CAP_SIZE * 1.3) * lines
    return [SAFE[0], bottom - h, SAFE[2] - SAFE[0], h]


def plan(words: list[dict], start: float, end: float, brief: dict, flags, src_w: int, src_h: int,
         insert_exists=lambda p: False) -> dict:
    """Everything the renderer and qc need for one cut: treatment, layout, headline, caption events, rects, notes."""
    win = [w for w in words if start <= w["start"] < end]
    window_text = " ".join(_t(w) for w in win)
    ch = choose(brief, flags, window_text, src_w, src_h)
    treatment, notes = ch["treatment"], []
    effective = treatment
    if treatment == "reaction" and not ch["facecam"]:
        effective = "blur"
        notes.append("Reaction layout needs a facecam rectangle (brief 'Facecam: x,y,w,h' or candidate facecam: hint); "
                     "none given, so this clip uses blur-fill. Check the game and the face are both readable.")
    lay = layout_for(treatment, "reaction" if effective == "reaction" else treatment if effective != "blur" else "conversation")
    kind = "reaction" if treatment == "reaction" else treatment
    h = headline(win, ch["speaker"], kind)
    if not h["text"]:
        notes.append("No transcript words in this cut: no headline or captions were made.")
    if h["shortened"]:
        notes.append("Headline quote is shortened with an ellipsis: confirm the shortened line keeps the speaker's meaning.")
    if treatment != "reaction" and not ch["speaker"]:
        notes.append("No speaker name in the brief or candidate: headline is the quoted line alone.")
    lines, fs, fits = fit_text(h["text"]) if h["text"] else ([], 50, True)
    if not fits:
        notes.append("Headline too long for the bar even at the smallest size: shorten it.")
    rects = {}
    head_y = lay.get("headline_y") if treatment != "story" else None
    if h["text"] and head_y:
        bh = int(len(lines) * fs * 1.3) + 40
        rects["headline"] = [60, head_y, 960, bh]
    if h["text"] and treatment == "story":
        bh = int(len(lines) * fs * 1.3) + 40
        rects["premise"] = [60, lay["premise_y"], 960, bh]
    groups = caption_groups(win, start, end)
    events = caption_events(groups, start)
    rects["captions"] = _caption_rect(lay["caption_bottom"])
    if effective == "reaction":
        rects["game"], rects["face"] = lay["game"], lay["face"]
    for name in ("headline", "premise", "captions"):
        if name in rects and not inside_safe(rects[name]):
            notes.append(f"{name} leaves the platform safe area")
    ins = ch["insert"]
    if ins and not insert_exists(ins[0]):
        notes.append(f"Insert image not found: {ins[0]}")
        ins = None
    if ins:
        ins = (ins[0], max(ins[1] - start, 0.0), min(ins[2] - start, end - start))
    dec = ch["decisive"]
    dec_out = None
    if treatment == "reaction":
        if dec is not None and start <= dec <= end:
            dec_out = round(dec - start, 2)
        else:
            dec_out = round(max((groups[-1]["end"] - start) if groups else (end - start) * 0.8, 0.0), 2)
            notes.append("Decisive frame is a guess (last spoken word); add 'decisive:<source seconds>' to the candidate to pin it.")
    return {"treatment": treatment, "effective": effective, "source": ch["source"], "speaker": ch["speaker"],
            "facecam": ch["facecam"], "focus": ch["focus"], "headline": h["text"], "headline_lines": lines,
            "headline_size": fs, "quote": h["quote"], "layout": lay, "rects": rects, "events": events,
            "groups": len(groups), "decisive_t": dec_out, "insert": list(ins) if ins else None, "notes": notes}


# ---------------------------------------------------------------- ASS + ffmpeg graph

def _esc(s: str) -> str:
    return s.replace("{", "").replace("}", "").replace("\\", "")


def write_ass(pl: dict, duration: float, path) -> int:
    """Caption events (white, dark edge, accent on the spoken word) plus headline/premise text. Returns dialogue count."""
    lay, fs = pl["layout"], pl["headline_size"]
    cap_mv = H - lay["caption_bottom"]
    head = [
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
        "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding\n"
        f"Style: Chad,{CAP_FONT},{CAP_SIZE},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,1,2,70,70,{cap_mv},1\n"
        f"Style: Head,{CAP_FONT},{fs},&H00000000,&H00000000,&H00FFFFFF,&H00000000,-1,0,0,0,100,100,0,0,1,0,0,8,80,80,0,1\n"
        f"Style: Prem,{CAP_FONT},{fs},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,0,0,8,80,80,0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"]
    lines, n = [], 0
    if pl["headline_lines"]:
        r = pl["rects"].get("premise") or pl["rects"].get("headline")
        style = "Prem" if "premise" in pl["rects"] else "Head"
        txt = "\\N".join(_esc(x) for x in pl["headline_lines"])
        lines.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(duration)},{style},,0,0,{r[1] + 20},,{txt}")
    for e in pl["events"]:
        parts = [(f"{{\\c{ACCENT}}}{_esc(t.upper())}{{\\c&H00FFFFFF&}}" if i == e["word"] else _esc(t.upper()))
                 for i, t in enumerate(e["texts"])]
        lines.append(f"Dialogue: 0,{_ass_time(e['t0'])},{_ass_time(e['t1'])},Chad,,0,0,0,,{' '.join(parts)}")
        n += 1
    from pathlib import Path
    Path(path).write_text("".join(head) + "\n".join(lines) + "\n", encoding="utf-8")
    return n


def filter_graph(pl: dict, src_w: int, src_h: int, ass_name: str | None, has_insert: bool = False) -> str:
    """Video filter graph from input 0 (and input 1 = insert image when has_insert), ending in [v]."""
    blur = (f"[0:v]split[a][b];[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
            f"boxblur=6:2,scale={W}:{H}[bg];")
    r, eff = pl["rects"], pl["effective"]
    if eff == "reaction":
        fx, fy, fw, fh = pl["facecam"]
        gx, gy, gw, gh = pl["layout"]["game"]
        fcx, fcy, fcw, fch = pl["layout"]["face"]
        focus = pl["focus"] if pl["focus"] is not None else 0.5
        g = (f"[g]scale=-2:{gh},crop={gw}:{gh}:'(iw-{gw})*{focus}':0[game];"
             if src_w / src_h >= gw / gh else f"[g]scale={gw}:{gh}:force_original_aspect_ratio=increase,crop={gw}:{gh}[game];")
        base = (f"[0:v]split=3[a][g][f];[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
                f"boxblur=6:2,scale={W}:{H}[bg];" + g +
                f"[f]crop=iw*{fw}:ih*{fh}:iw*{fx}:ih*{fy},scale={fcw}:{fch}:force_original_aspect_ratio=increase,"
                f"crop={fcw}:{fch}[face];[bg][game]overlay={gx}:{gy}[t1];[t1][face]overlay={fcx}:{fcy}")
    elif pl["focus"] is not None and src_w > src_h:
        base = (f"[0:v]scale=-2:{H},crop={W}:{H}:'(iw-{W})*{pl['focus']}':0")
    else:
        base = (blur + f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
    graph = base
    if "headline" in r:
        x, y, w, h = r["headline"]
        graph += f",drawbox=x={x}:y={y}:w={w}:h={h}:color=white@1:t=fill"
    if "premise" in r:
        x, y, w, h = r["premise"]
        graph += f",drawbox=x={x}:y={y}:w={w}:h={h}:color=0x0c0c12@0.88:t=fill"
    if has_insert and pl["insert"]:
        _, a, b = pl["insert"]
        graph += (f"[bs];[1:v]scale=960:-2[ins];[bs][ins]overlay=60:170:enable='between(t,{a:.2f},{b:.2f})'")
    graph += ",fps=30,format=yuv420p"
    if ass_name:
        graph += f",ass={ass_name}"
    return graph
