"""What an X post costs, a monthly spend ledger, and the cap that blocks publishing.

Pricing table (X API pay-per-usage, no subscription; credits bought up front). Source: https://docs.x.com/x-api/getting-started/pricing
(fetched 2026-12-09; the page itself says "Prices are subject to change. Current rates are always available in the Developer Console"):
  Post: Create                 $0.015 per request
  Post: Create (with URL)      $0.200 per request  (a $0.185 surcharge when the post text contains a URL)
  Content: Manage / Media Metadata  $0.005 per request
The page lists NO line for media upload. The upload price is therefore UNCONFIRMED here. The estimate assumes the
conservative $0.005 per upload request (INIT + each 4 MB APPEND + FINALIZE + STATUS polls) and two $0.005 post reads (author
lookup and verify). Check https://console.x.com and edit the constants if the console shows different figures.
Rates used for limits come from https://docs.x.com/x-api/fundamentals/rate-limits (see docs/x-api-notes.md).
"""

import os
import re

from .. import db
from .publishers.base import PreSendError

POST_USD = 0.015
POST_WITH_URL_USD = 0.200
UPLOAD_REQUEST_USD = 0.005        # ASSUMED, see module docstring
READ_USD = 0.005                  # ASSUMED post read price
CHUNK_BYTES = 4 * 1024 * 1024
STATUS_POLLS_ASSUMED = 6
READS_PER_PUBLISH = 2             # author lookup + verify
DEFAULT_VIDEO_BYTES = 60 * 1024 * 1024   # used when the file size is not known yet

_URL = re.compile(r"(?:https?://|www\.)\S+|\b[\w-]+\.(?:com|net|org|io|co|gg|tv|ly|me|app|dev)\b(?:/\S*)?", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS desk_x_usage (
    id INTEGER PRIMARY KEY,
    handle TEXT NOT NULL,
    pub_id INTEGER,
    kind TEXT NOT NULL,              -- post (reserved estimate), adjust
    usd REAL NOT NULL,
    note TEXT,
    at TEXT NOT NULL
);
"""
_ready = False


def init() -> None:
    """Create the ledger table once (lazy: called by every function that touches it)."""
    global _ready
    with db.connect() as c:
        c.executescript(SCHEMA)
    _ready = True


def contains_url(text: str) -> bool:
    return bool(_URL.search(text or ""))


def estimate_cost(caption: str, has_video: bool = True, has_url: bool | None = None, video_bytes: int | None = None) -> dict:
    """Estimated USD for one post: {usd, parts, warnings}. has_url None means detect it in the caption."""
    if has_url is None:
        has_url = contains_url(caption)
    parts = {"post": POST_WITH_URL_USD if has_url else POST_USD}
    warnings = []
    if has_url:
        warnings.append(f"The post text has a link: X charges ${POST_WITH_URL_USD:.3f} instead of ${POST_USD:.3f} "
                        f"(+${POST_WITH_URL_USD - POST_USD:.3f}). Remove the link to save that.")
    if has_video:
        n = -(-(video_bytes or DEFAULT_VIDEO_BYTES) // CHUNK_BYTES)
        parts["upload"] = round((n + 2 + STATUS_POLLS_ASSUMED) * UPLOAD_REQUEST_USD, 4)
    parts["reads"] = round(READS_PER_PUBLISH * READ_USD, 4)
    return {"usd": round(sum(parts.values()), 4), "parts": parts, "warnings": warnings}


def cap_usd() -> float | None:
    """Monthly cap from setting X_MONTHLY_CAP_USD; None when unset or not a positive number."""
    try:
        v = float(os.environ.get("X_MONTHLY_CAP_USD", "").strip().lstrip("$"))
    except ValueError:
        return None
    return v if v > 0 else None


def _month() -> str:
    return db.now()[:7]


def spent_this_month() -> float:
    init()
    r = db.rows("SELECT COALESCE(SUM(usd), 0) AS s FROM desk_x_usage WHERE at LIKE ?", _month() + "%")
    return round(float(r[0]["s"]), 4)


def check_cap(estimate_usd: float) -> None:
    """PreSendError when no cap is set or this post would push the month past it."""
    cap = cap_usd()
    if cap is None:
        raise PreSendError("No monthly X spending cap is set. Set X_MONTHLY_CAP_USD in Settings before publishing to X.")
    spent = spent_this_month()
    if spent + estimate_usd > cap + 1e-9:
        raise PreSendError(f"X monthly cap reached: ${spent:.2f} spent of ${cap:.2f}; this post is about ${estimate_usd:.2f}.")


def record(handle: str, usd: float, pub_id: int | None = None, kind: str = "post", note: str | None = None) -> int:
    init()
    return db.execute("INSERT INTO desk_x_usage (handle, pub_id, kind, usd, note, at) VALUES (?, ?, ?, ?, ?, ?)",
                      handle.lstrip("@").lower(), pub_id, kind, usd, note, db.now())


def usage_summary() -> dict:
    """{month, cap, spent, remaining, per_handle: {handle: {posts, usd}}}. Costs stay visible even with no cap."""
    init()
    cap, spent = cap_usd(), spent_this_month()
    per = {r["handle"]: {"posts": r["n"], "usd": round(r["u"], 4)} for r in db.rows(
        "SELECT handle, SUM(CASE WHEN kind = 'post' THEN 1 ELSE 0 END) AS n, SUM(usd) AS u FROM desk_x_usage "
        "WHERE at LIKE ? GROUP BY handle", _month() + "%")}
    return {"month": _month(), "cap": cap, "spent": spent, "remaining": None if cap is None else round(max(cap - spent, 0), 4),
            "per_handle": per}
