"""Story producer: transcribe once per source, shortlist clip windows by plain rules, and write a packet for hard calls.

No paid APIs. The transcriber is injectable; the default is faster-whisper via hq.agents.chad.transcribe.
"""

import json
import os
import re

from .. import db
from . import brief as briefmod
from . import store

CONTEXT_S = 20.0
DEFAULT_MIN, DEFAULT_MAX = 15.0, 59.0     # shortlist search range; useful first cut is ~15-30 s (see tighten_window)
PRE_ROLL, POST_ROLL = 0.15, 0.40            # breath kept before the first word / after the last word
STOP = set("this that with from have will your about they them what when were been into more than just like also "
           "make made must should include video clip clips short shorts post posts account accounts campaign".split())
HEDGE_AFTER = re.compile(r"\b(just kidding|kidding|joking|not true|isn't true|is not true|that's not|that is not|not really|"
                         r"unless|but|however|except|not)\b", re.I)
HEDGE_BEFORE = re.compile(r"\b(just kidding|kidding|joking|not true|unless|hypothetically|imagine)\b", re.I)
BOLD = re.compile(r"\b(never|always|nobody|everyone|biggest|best|worst|secret|truth|crazy|insane|wrong|mistake|"
                  r"only|million|billion|number one|shocking)\b", re.I)
IMPERATIVE = re.compile(r"^(listen|look|stop|watch|wait|imagine|remember|don't|do not|let me|here's|here is|"
                        r"think about|never|forget)\b", re.I)
PAYOFF = re.compile(r"\b(that's why|that is why|the point is|bottom line|turns out|in the end|the lesson|"
                    r"so the answer|and that's|the result|that's how|which means|so remember)\b", re.I)
NAMED = re.compile(r"(?:\b(?:i'm|i am|my name is|this is|meet)\s+([A-Z][a-z]+)|(?<![.!?]\s)(?<!^)\b([A-Z][a-z]{2,})\b)")


def _cache_path(sha: str):
    return store.desk_dir("transcripts") / f"{sha}.json"


def _asset(asset_id: int) -> dict:
    a = store.one("SELECT * FROM desk_assets WHERE id = ?", asset_id)
    if not a:
        raise ValueError(f"asset {asset_id} not found")
    return a


def transcript_for(asset_id: int) -> dict | None:
    """Cached transcript only (never transcribes)."""
    a = store.one("SELECT sha256 FROM desk_assets WHERE id = ?", asset_id)
    p = _cache_path(a["sha256"]) if a else None
    if p and p.exists():
        return json.loads(p.read_text())
    return None


def transcribe_asset(asset_id: int, transcriber=None) -> dict:
    """Transcribe once per source sha256; cache hit never calls the transcriber (even for a renamed copy)."""
    a = _asset(asset_id)
    p = _cache_path(a["sha256"])
    if p.exists():
        return {**json.loads(p.read_text()), "source": "cache"}
    if transcriber is None:
        from ..agents.chad.transcribe import transcribe as transcriber
    out = transcriber(a["path"])
    if not out or not out.get("segments"):   # nothing to cache: try again next time
        return {"segments": [], "words": [], "source": "fresh"}
    data = {"segments": out["segments"], "words": out.get("words", [])}
    tmp = p.with_suffix(".json.part")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, p)
    return {**data, "source": "fresh"}


def _keywords(b: dict) -> list[str]:
    parts = []
    for n in ("campaign", "bounty", "creative"):
        v = briefmod.value(b, n)
        parts.append(" ".join(v) if isinstance(v, list) else str(v or ""))
    words = re.findall(r"[a-z][a-z']{3,}", " ".join(parts).lower())
    return [w for w in dict.fromkeys(words) if w not in STOP]


def _duration(b: dict) -> tuple[float, float]:
    d = briefmod.value(b, "duration") or {}
    mx = float(d.get("max") or DEFAULT_MAX)
    mn = float(d.get("min") or min(DEFAULT_MIN, mx))
    return mn, mx


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z][a-z']+", text.lower())


def _first_words(text: str, n: int) -> str:
    return " ".join(text.split()[:n])


def _score(segs, i, j, kws):
    """Plain-rule score (0-100ish) and the hook/context/payoff/fit texts for segs[i..j]."""
    win = segs[i:j + 1]
    text = " ".join(s["text"] for s in win)
    first = win[0]["text"]
    early = " ".join(s["text"] for s in win if s["start"] < win[0]["start"] + 3) or first
    hook_pts = 0
    if "?" in early:
        hook_pts += 12
    if re.search(r"\d", early):
        hook_pts += 6
    if BOLD.search(early):
        hook_pts += 10
    if IMPERATIVE.search(early.strip()):
        hook_pts += 8
    hook_pts = min(hook_pts, 25)
    m = NAMED.search(text)
    name = (m.group(1) or m.group(2)) if m else None
    ctx_pts = 15 if name else 0
    last = win[-1]["text"].strip()
    payoff_pts = (5 if last[-1:] in ".!?" else 0) + (15 if PAYOFF.search(last) else 0)
    tw = set(_words(text))
    hits = [k for k in kws if k in tw]
    fit_pts = min(len(hits) * 8, 25)
    dur = max(win[-1]["end"] - win[0]["start"], 1.0)
    dens_pts = min(len(_words(text)) / dur / 3.0, 1.0) * 10
    pen = 0
    if first[:1].islower():
        pen += 20
    if i > 0 and segs[i - 1]["text"].strip()[-1:] not in ".!?":
        pen += 15
    score = hook_pts + ctx_pts + payoff_pts + fit_pts + dens_pts - pen
    fit = ("Matches brief words: " + ", ".join(hits[:5])) if hits else "No brief keywords matched"
    return score, {"hook": first, "context": name and f"Named subject: {name}" or "No named speaker or subject",
                   "payoff": last, "fit": fit}


def _misleading(segs, i, j) -> str | None:
    start, end = segs[i]["start"], segs[j]["end"]
    after = [s for s in segs[j + 1:] if end <= s["start"] <= end + CONTEXT_S][:2]
    for s in after:
        m = HEDGE_AFTER.search(_first_words(s["text"], 8))
        if m:
            return f"right after the cut: \"{s['text']}\" ({m.group(1)})"
    before = [s for s in segs[:i] if start - CONTEXT_S <= s["end"] <= start][-2:]
    for s in before:
        m = HEDGE_BEFORE.search(s["text"])
        if m:
            return f"right before the cut: \"{s['text']}\" ({m.group(1)})"
    return None


def _ranges(asset: dict, b: dict) -> list[list[float]]:
    return store.jl(asset["ranges"], []) or briefmod.value(b, "time_ranges") or []


def _windows(segs, lo, hi, mn, mx, kws):
    """Best window per start segment inside [lo, hi]."""
    segs = [s for s in segs if s["start"] >= lo and s["end"] <= hi]
    out = []
    for i in range(len(segs)):
        best = None
        for j in range(i, len(segs)):
            d = segs[j]["end"] - segs[i]["start"]
            if d > mx:
                break
            if d >= mn:
                sc, txt = _score(segs, i, j, kws)
                if best is None or sc > best[0]:
                    best = (sc, j, txt)
        if best:
            sc, j, txt = best
            out.append({"score": sc, "start": segs[i]["start"], "end": segs[j]["end"], "texts": txt,
                        "mislead": _misleading(segs, i, j)})
    return out


def shortlist(job_id: int, count: int = 5, transcriber=None) -> list[int]:
    j = store.job(job_id)
    rev = j["rev"]
    cur = db.rows("SELECT id FROM desk_candidates WHERE job_id = ? AND rev = ? AND status != 'dropped' ORDER BY score DESC, id",
                  job_id, rev)
    if cur:   # idempotent per (job, rev)
        return [r["id"] for r in cur]
    b = store.revision(job_id, rev)["brief"]
    mn, mx = _duration(b)
    kws = _keywords(b)
    now = db.now()
    db.execute("UPDATE desk_candidates SET status = 'dropped' WHERE job_id = ? AND rev != ? AND status != 'dropped'", job_id, rev)
    found = []
    for a in db.rows("SELECT * FROM desk_assets WHERE job_id = ? AND kind = 'source' AND rights = 'cleared' ORDER BY id", job_id):
        t = transcribe_asset(a["id"], transcriber)
        segs = t["segments"]
        if not segs:
            continue
        for lo, hi in (_ranges(a, b) or [[0, float("inf")]]):
            for w in _windows(segs, lo, hi, mn, mx, kws):
                found.append({**w, "asset": a})
    found.sort(key=lambda w: -w["score"])
    kept = []
    for w in found:
        if not any(w["asset"]["id"] == k["asset"]["id"] and w["start"] < k["end"] and w["end"] > k["start"] for k in kept):
            kept.append(w)
    if kept:
        top = kept[0]["score"]
        kept = [w for w in kept if w["score"] >= 0.55 * top and w["score"] > 0][:count * 2]
    ids, picked = [], 0
    for w in kept:
        flags = []
        if w["mislead"]:
            flags.append(f"misleading_cut: {w['mislead']}")
        for o in db.rows(
                "SELECT DISTINCT c.job_id FROM desk_candidates c JOIN desk_assets oa ON oa.id = c.asset_id "
                "WHERE oa.sha256 = ? AND c.job_id != ? AND c.status != 'dropped' AND c.start_s < ? AND c.end_s > ?",
                w["asset"]["sha256"], job_id, w["end"], w["start"]):
            flags.append(f"overlap:{o['job_id']}")
        status = "shortlist"
        if picked < count and not w["mislead"]:
            status, picked = "picked", picked + 1
        t = w["texts"]
        ids.append(db.execute(
            "INSERT INTO desk_candidates (job_id, rev, asset_id, start_s, end_s, hook, context, payoff, fit, score, flags, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            job_id, rev, w["asset"]["id"], w["start"], w["end"], t["hook"], t["context"], t["payoff"], t["fit"],
            round(w["score"], 2), json.dumps(flags), status, now))
    return ids


def _ts(s: float) -> str:
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def editorial_packet(job_id: int) -> str:
    j = store.job(job_id)
    b = store.revision(job_id, j["rev"])["brief"]
    lines = [f"# Editorial packet: {j.get('title') or job_id} (job {job_id}, brief rev {j['rev']})", "", "## Brief rules"]
    for n in briefmod.FIELDS:
        f = b["fields"][n]
        if f["known"]:
            lines.append(f"- **{n}**: {f['quote'] or f['value']}")
    if b.get("unknowns"):
        lines.append(f"- Unknown: {', '.join(b['unknowns'])}")
    lines += ["", "## Candidates (judge the hard calls: misleading cuts, overlaps, fit)"]
    cands = db.rows("SELECT * FROM desk_candidates WHERE job_id = ? AND rev = ? AND status != 'dropped' ORDER BY score DESC, id",
                    job_id, j["rev"])
    for c in cands:
        flags = store.jl(c["flags"], [])
        lines += ["", f"### Candidate {c['id']}: {_ts(c['start_s'])}-{_ts(c['end_s'])} (score {c['score']}, {c['status']})",
                  f"Flags: {', '.join(flags) or 'none'}", f"Hook: {c['hook']}", f"Context: {c['context']}",
                  f"Payoff: {c['payoff']}", f"Fit: {c['fit']}", "", f"Transcript with {int(CONTEXT_S)} s of context each side "
                  "(`>` marks inside the cut):"]
        t = transcript_for(c["asset_id"]) or {"segments": []}
        for s in t["segments"]:
            if c["start_s"] - CONTEXT_S <= s["end"] and s["start"] <= c["end_s"] + CONTEXT_S:
                inside = s["start"] >= c["start_s"] and s["end"] <= c["end_s"]
                lines.append(f"{'>' if inside else ' '} [{_ts(s['start'])}] {s['text']}")
    text = "\n".join(lines) + "\n"
    p = store.desk_dir("packets") / f"job-{job_id}.md"
    tmp = p.with_suffix(".md.part")
    tmp.write_text(text)
    os.replace(tmp, p)
    return text


# ---------------------------------------------------------------- cut rules

GREETING = re.compile(r"^(hey|hi|hello|yo|welcome|what's up|whats up|good morning|good evening|good afternoon|"
                      r"thanks for|thank you for)\b", re.I)
FILLER = {"um", "uh", "so", "okay", "ok", "alright", "well", "like", "yeah", "right"}


def useful_start(words: list[dict], start: float, end: float) -> float:
    """Start time of the first useful word: skips a greeting clause and leading fillers (never more than 6 s in)."""
    ws = [w for w in words if start <= w["start"] < end and w.get("text")]
    i = 0
    if ws and GREETING.match(" ".join(w["text"] for w in ws[:4]).strip()):
        while i < len(ws) - 1 and i < 8:         # through the end of the greeting clause
            i += 1
            if ws[i - 1]["text"].rstrip()[-1:] in ".,!?":
                break
    while i < len(ws) - 1 and ws[i]["text"].strip(".,!?").lower() in FILLER:
        i += 1
    if not ws or ws[i]["start"] - start > 6.0 + (ws[0]["start"] - start):
        return ws[0]["start"] if ws else start
    return ws[i]["start"]


def tighten_window(words: list[dict], start: float, end: float, src_duration: float | None = None) -> tuple[float, float, list[str]]:
    """Cut rules: open at the first useful word (greeting/filler/dead air removed), hold for the last word and a short
    reaction beat, then stop. Only moves an edge when it gains something (> 0.3 s at the start, > 0.5 s at the end)."""
    notes = []
    ws = [w for w in words if start <= w["start"] < end + 0.6 and w.get("text")]
    if not ws:
        return start, end, notes
    first = useful_start(words, start, end)
    ns = max(first - PRE_ROLL, 0.0)
    if ns > start + 0.3:
        notes.append(f"start moved {ns - start:.1f}s later to the first useful word")
        start = ns
    last_end = max(w["end"] for w in ws if w["start"] < end)
    cap = src_duration if src_duration else float("inf")
    ne = min(last_end + POST_ROLL, cap)
    if end - ne > 0.5:
        notes.append(f"end moved {end - ne:.1f}s earlier (dead air after the last word)")
        end = ne
    elif end < last_end:
        end = min(last_end + 0.25, cap)
        notes.append("end extended to finish the last word")
    return start, end, notes
