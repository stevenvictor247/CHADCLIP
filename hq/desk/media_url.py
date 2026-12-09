"""Scoped, expiring public links for an approved render, so a provider (Buffer) can fetch the exact file.

A token is HMAC-signed and bound to the file's path (relative to the desk renders dir) AND its SHA-256 at issue time, so a
tampered token, an expired token, or a file that changed after approval all resolve to None. Only files inside
<data>/desk/renders are ever issued; fixture or demo material never is. The coordinator serves `ROUTE_PREFIX + token + ".mp4"`
by calling resolve(token) and streaming the returned Path (404 on None).
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from ..config import DATA_DIR
from . import store
from .publishers.base import PreSendError

ROUTE_PREFIX = "/desk/media/"
_KEY_FILE = "media_signing.key"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _key() -> bytes:
    env = os.environ.get("HQ_MEDIA_SIGNING_KEY", "").strip()
    if env:
        return env.encode()
    p = DATA_DIR / "desk" / _KEY_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48))
    return p.read_text().strip().encode()


def _sign(payload: str) -> str:
    return _b64(hmac.new(_key(), payload.encode(), hashlib.sha256).digest())


def _renders_root() -> Path:
    return store.desk_dir("renders").resolve()


def _is_fixture_path(p: Path) -> bool:
    from .. import db
    if "fixture" in str(p).lower():
        return True
    row = store.one("SELECT job_id FROM desk_renders WHERE path = ?", str(p))
    if not row:
        return False
    j = store.job(row["job_id"]) or {}
    if (j.get("title") or "").startswith("[FIXTURE]"):
        return True
    return any((a["name"] or "").startswith("[FIXTURE]") or "/fixture" in (a["path"] or "").lower()
               for a in db.rows("SELECT * FROM desk_assets WHERE job_id = ?", row["job_id"]))


def issue(path, ttl_seconds: int = 3600) -> tuple[str, str]:
    """-> (token, url_path). Raises PreSendError if the file is not an approved-render location or is fixture material."""
    p = Path(path).resolve()
    root = _renders_root()
    if not p.is_file() or root not in p.parents:
        raise PreSendError("only a rendered clip inside the desk renders folder can be made fetchable")
    if _is_fixture_path(p):
        raise PreSendError("fixture or demo material is never made publicly fetchable")
    body = json.dumps({"p": str(p.relative_to(root)), "s": store.sha256_file(p), "e": int(time.time()) + int(ttl_seconds)},
                      separators=(",", ":"))
    payload = _b64(body.encode())
    token = f"{payload}.{_sign(payload)}"
    return token, f"{ROUTE_PREFIX}{token}.mp4"


def resolve(token: str) -> Path | None:
    """The file for a valid token, else None (malformed, tampered, expired, moved, or its bytes changed)."""
    try:
        token = (token or "").removesuffix(".mp4")
        payload, sig = token.split(".")
        if not hmac.compare_digest(sig, _sign(payload)):
            return None
        d = json.loads(_unb64(payload))
        if int(d["e"]) < time.time():
            return None
        root = _renders_root()
        p = (root / d["p"]).resolve()
        if root not in p.parents or not p.is_file():
            return None
        if store.sha256_file(p) != d["s"]:
            return None
        return p
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError, OSError):
        return None


def public_url(token: str) -> str:
    base = os.environ.get("HQ_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base.startswith("https://"):
        raise PreSendError("No public https address is set for CHADCLIP, so Buffer cannot fetch the clip. "
                           "Start a tunnel to this app and set HQ_PUBLIC_BASE_URL to its https address "
                           "(for example https://your-tunnel.example.com), then try again.")
    return f"{base}{ROUTE_PREFIX}{token}.mp4"
