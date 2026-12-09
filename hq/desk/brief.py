"""Turn a pasted bounty (text) into an editing brief. Every rule keeps the sentence it came from; unknowns stay unknown.

brief = {"fields": {name: {"value": ..., "quote": str | None, "known": bool}}, "unknowns": [names]}

Extraction is plain rules, so it costs nothing and is repeatable. Hard calls go to Claude through the editorial packet
(moments.editorial_packet), not a paid API.
"""

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

FIELDS = (
    "campaign", "bounty", "sources", "time_ranges", "platforms", "accounts", "audience", "creative", "prohibited",
    "music_rights", "logo_rights", "disclosure", "deadline", "timezone", "submit_window_hours", "account_caps",
    "payout_basis", "required_tags", "ai_edit_restriction", "format", "duration",
)
# Fields a clip can't ship without knowing. Others are fine unknown.
CRITICAL = ("platforms", "sources", "disclosure", "deadline")

PLATFORM_WORDS = {"tiktok": "tiktok", "tik tok": "tiktok", "instagram": "instagram", "reels": "instagram",
                  "youtube": "youtube", "shorts": "youtube", "x.com": "x", "twitter": "x", "on x": "x"}
TZ_ABBR = {"UTC": "UTC", "GMT": "UTC", "EST": "America/New_York", "EDT": "America/New_York", "ET": "America/New_York",
           "CST": "America/Chicago", "CDT": "America/Chicago", "CT": "America/Chicago", "MST": "America/Denver",
           "MDT": "America/Denver", "MT": "America/Denver", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
           "PT": "America/Los_Angeles"}

_URL = re.compile(r"https?://[^\s<>\"')\]]+")
_SENT = re.compile(r"(?<=[.!?])\s+|\n+")


def sentences(text: str) -> list[str]:
    out = []
    for s in _SENT.split(text or ""):
        s = re.sub(r"^[\s\-*•\d.)]+", "", s).strip()
        if len(s) > 2:
            out.append(s)
    return out


def _pick(sents, pattern) -> list[str]:
    rx = re.compile(pattern, re.I)
    return [s for s in sents if rx.search(s)]


def _field(value, quotes) -> dict:
    known = value not in (None, "", [], {})
    return {"value": value if known else None, "quote": " ".join(quotes) if quotes and known else None, "known": known}


def _tz_of(text: str) -> str | None:
    m = re.search(r"\b(UTC|GMT|EST|EDT|CST|CDT|MST|MDT|PST|PDT|ET|CT|MT|PT)\b", text)
    if m:
        return TZ_ABBR[m.group(1)]
    m = re.search(r"\b([A-Z][a-z]+/[A-Z][A-Za-z_]+)\b", text)
    if m:
        try:
            ZoneInfo(m.group(1))
            return m.group(1)
        except Exception:
            return None
    return None


def parse_deadline(text: str, tz: str | None) -> str | None:
    """ISO UTC time from phrases like 'December 20, 2026 11:59 PM PST' or '2026-12-20 23:59'. None if not found."""
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{1,2}):(\d{2}))?", text)
    local = None
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh, mm = (int(m.group(4)), int(m.group(5))) if m.group(4) else (23, 59)
        local = (y, mo, d, hh, mm)
    else:
        m = re.search(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})"
                      r"(?:[^\d]{1,12}(\d{1,2})(?::(\d{2}))?\s*(AM|PM|am|pm)?)?", text)
        if m:
            mo = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"].index(m.group(1).lower()) + 1
            hh, mm = 23, 59
            if m.group(4):
                hh, mm = int(m.group(4)), int(m.group(5) or 0)
                if m.group(6):
                    if m.group(6).lower() == "pm" and hh < 12:
                        hh += 12
                    if m.group(6).lower() == "am" and hh == 12:
                        hh = 0
            local = (int(m.group(3)), mo, int(m.group(2)), hh, mm)
    if not local:
        return None
    zone = ZoneInfo(tz) if tz else timezone.utc
    try:
        dt = datetime(*local, tzinfo=zone)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_ranges(text: str) -> list[list[float]]:
    """Time ranges such as '12:30-14:05' or '1:02:03 to 1:04:00' (also 90s-120s) as seconds."""
    def secs(t):
        parts = [int(x) for x in t.split(":")]
        v = 0
        for p in parts:
            v = v * 60 + p
        return float(v)
    out = []
    for a, b in re.findall(r"(\d{1,2}(?::\d{2}){1,2})\s*(?:-|–|—|to)\s*(\d{1,2}(?::\d{2}){1,2})", text):
        s, e = secs(a), secs(b)
        if e > s:
            out.append([s, e])
    return out


def extract(text: str, urls: list[str] | None = None) -> dict:
    text = text or ""
    sents = sentences(text)
    f = {}

    f["campaign"] = _field((re.search(r"(?im)^\s*(?:campaign|campaign name)\s*[:\-]\s*(.+)$", text) or [None, None])[1], [])
    f["bounty"] = _field((re.search(r"(?im)^\s*(?:bounty|bounty name|task)\s*[:\-]\s*(.+)$", text) or [None, None])[1], [])
    if f["campaign"]["value"]:
        f["campaign"]["quote"] = f"Campaign: {f['campaign']['value'].strip()}"
    if f["bounty"]["value"]:
        f["bounty"]["quote"] = f"Bounty: {f['bounty']['value'].strip()}"

    src_q = _pick(sents, r"\b(source|footage|asset|media kit|vod|stream|episode|podcast|drive\.google|dropbox|download)\b")
    srcs = [{"url": u.rstrip(".,;")} for u in _URL.findall(" ".join(src_q))]
    for u in urls or []:
        if not any(s.get("url") == u for s in srcs):
            srcs.append({"url": u})
    for fname in re.findall(r"(?<![\w/.-])([\w][\w\-. ]*?\.(?:mp4|mov|mkv|webm|m4v|mp3|wav|png|jpg|svg))\b", " ".join(src_q), re.I):
        fname = fname.strip().split(" ")[-1] if " " in fname.strip() else fname.strip()
        if not any(s.get("name") == fname or (s.get("url") or "").endswith("/" + fname) for s in srcs):
            srcs.append({"name": fname})
    f["sources"] = _field(srcs, src_q)

    rq = _pick(sents, r"\d{1,2}:\d{2}\s*(?:-|–|—|to)\s*\d{1,2}:\d{2}")
    f["time_ranges"] = _field(parse_ranges(" ".join(rq)), rq)

    pq = _pick(sents, r"\b(tiktok|tik tok|instagram|reels|youtube|shorts)\b")
    plats = []
    for s in pq:
        if re.search(r"\b(not|no|don't|do not|never|except|without)\b[^.]{0,40}\b(tiktok|instagram|reels|youtube|shorts)\b", s, re.I):
            continue
        for w, p in PLATFORM_WORDS.items():
            if w in s.lower() and p not in plats:
                plats.append(p)
    f["platforms"] = _field(plats, pq)

    aq = _pick(sents, r"\b(accounts?|handle|one account|up to \d+ accounts|per account|per creator|multiple accounts)\b")
    f["accounts"] = _field(" ".join(aq) if aq else None, aq)
    capq = _pick(sents, r"\b(max(?:imum)?|cap|limit|up to|no more than|at most)\b[^.]*\b(accounts?|posts?|clips?|submissions?|per day|per account|per creator)\b")
    caps = {}
    for s in capq:
        m = re.search(r"(\d+)\s*(?:accounts?)", s, re.I)
        if m:
            caps["accounts"] = int(m.group(1))
        m = re.search(r"(\d+)\s*(?:posts?|clips?|submissions?|videos?)\s*(?:per|a|each)\s*(day|account|week)", s, re.I)
        if m:
            caps["per_" + m.group(2).lower()] = int(m.group(1))
    f["account_caps"] = _field(caps or None, capq)

    audq = _pick(sents, r"\b(audience|followers?|country|countries|us[- ]based|18\+|eligib|located|region|minimum views|reach)\b")
    aud = {}
    for s in audq:
        m = re.search(r"(\d[\d,]*)\s*(?:\+\s*)?followers?", s, re.I)
        if m:
            aud["min_followers"] = int(m.group(1).replace(",", ""))
        m = re.search(r"\b(US|USA|United States|UK|Canada|Australia)\b[- ](?:based|audience|only|residents?)", s)
        if m:
            aud["country"] = m.group(1)
        if re.search(r"18\+|18 or older|adults", s, re.I):
            aud["min_age"] = 18
    f["audience"] = _field(aud or None, audq)

    cq = _pick(sents, r"\b(must|should|required?|include|hook|caption|vertical|9:16|length|seconds|watermark|credit|subtitle|style)\b")
    cq = [s for s in cq if s not in pq or re.search(r"\b(must|required)\b", s, re.I)]
    f["creative"] = _field(cq or None, cq)
    proq = _pick(sents, r"\b(do not|don't|never|prohibit|forbidden|not allowed|no (?:profanity|politics|nsfw|gambling|copyright|ai)|must not|avoid)\b")
    f["prohibited"] = _field(proq or None, proq)

    muq = _pick(sents, r"\b(music|song|audio|sound|track|copyright(?:ed)?)\b")
    f["music_rights"] = _field(" ".join(muq) if muq else None, muq)
    lq = _pick(sents, r"\b(logos?|brand marks?|artwork|watermarks?|branding|trademarks?)\b")
    f["logo_rights"] = _field(" ".join(lq) if lq else None, lq)

    dq = _pick(sents, r"\b(disclos|#ad\b|#sponsored|paid partnership|branded content|sponsored|advertis|#clipping|label)\b")
    f["disclosure"] = _field(" ".join(dq) if dq else None, dq)

    ddq = _pick(sents, r"\b(deadline|due|ends?|closes?|expires?|by)\b[^.]*\b(\d{4}-\d{2}-\d{2}|(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2})")
    tz = _tz_of(" ".join(ddq)) or _tz_of(text)
    dl = parse_deadline(" ".join(ddq), tz) if ddq else None
    f["deadline"] = _field(dl, ddq)
    f["timezone"] = _field(tz, [s for s in ddq if _tz_of(s)] if tz else [])

    wq = _pick(sents, r"\b(within|submit)\b[^.]*\b(\d+)\s*(hours?|hrs?|days?)\b")
    win = None
    for s in wq:
        m = re.search(r"(\d+)\s*(hours?|hrs?|days?)", s, re.I)
        if m:
            win = int(m.group(1)) * (24 if m.group(2).lower().startswith("day") else 1)
            break
    f["submit_window_hours"] = _field(win, wq)

    payq = _pick(sents, r"\$\s*\d|per\s+1,?000\s+views|per 1k|\bcpm\b|payout|\bpays?\b")
    f["payout_basis"] = _field(" ".join(payq) if payq else None, payq)
    rate = None
    for s in payq:
        m = re.search(r"\$\s*(\d+(?:\.\d+)?)\s*(?:per|/)\s*(?:1,?000|1k|k)\s*views?", s, re.I)
        if m:
            rate = float(m.group(1))
    if rate is not None:
        f["payout_basis"]["rate_per_1k"] = rate

    tagq = _pick(sents, r"#\w+|@\w+")
    tags = list(dict.fromkeys(re.findall(r"[#@]\w+", " ".join(tagq))))
    f["required_tags"] = _field(tags or None, tagq)

    aiq = _pick(sents, r"\b(ai[- ](?:generated|assisted|edited|edit|tools?)|artificial intelligence|automated edit|no ai|ai[- ]free|generative)\b")
    restricted = any(re.search(r"\b(no|not|don't|do not|prohibit|forbidden|never|without|banned|ai[- ]free)\b", s, re.I) for s in aiq)
    f["ai_edit_restriction"] = _field(True if restricted else None, aiq if restricted else [])

    fmq = _pick(sents, r"\b(9:16|vertical|1080|horizontal|square|aspect|resolution|mp4)\b")
    f["format"] = _field(" ".join(fmq) if fmq else None, fmq)
    durq = _pick(sents, r"\b(\d+)\s*(?:-|to|–)?\s*(\d+)?\s*(seconds|secs|s\b|minutes?)\b")
    dur = {}
    for s in durq:
        m = re.search(r"(\d+)\s*(?:-|to|–)\s*(\d+)\s*(?:seconds|secs|s)\b", s, re.I)
        if m:
            dur = {"min": int(m.group(1)), "max": int(m.group(2))}
            break
        m = re.search(r"(?:under|max(?:imum)?|up to|at most|no longer than|less than)\s*(\d+)\s*(?:seconds|secs|s)\b", s, re.I)
        if m:
            dur = {"max": int(m.group(1))}
            break
    f["duration"] = _field(dur or None, durq)

    for name in FIELDS:
        f.setdefault(name, _field(None, []))
    return {"fields": f, "unknowns": [n for n in FIELDS if not f[n]["known"]]}


def critical_unknowns(brief: dict) -> list[str]:
    return [n for n in CRITICAL if not brief["fields"][n]["known"]]


def diff(old: dict | None, new: dict) -> list[dict]:
    """Which fields changed between two briefs: [{field, old, new}]."""
    if not old:
        return []
    out = []
    for n in FIELDS:
        a, b = old["fields"].get(n, {}).get("value"), new["fields"][n]["value"]
        if a != b:
            out.append({"field": n, "old": a, "new": b})
    return out


def value(brief: dict, name: str):
    return brief["fields"][name]["value"]


def submission_deadline(posted_at_iso: str, brief: dict) -> str | None:
    """Submit-by time from the real post time: post + window, never later than the campaign deadline."""
    window = value(brief, "submit_window_hours")
    cands = []
    if window:
        cands.append(datetime.fromisoformat(posted_at_iso) + timedelta(hours=window))
    if value(brief, "deadline"):
        cands.append(datetime.fromisoformat(value(brief, "deadline")))
    return min(cands).astimezone(timezone.utc).isoformat(timespec="seconds") if cands else None
