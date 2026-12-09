"""Connect Instagram once; HQ turns a short-lived Meta token into a token that doesn't expire.

Steven pastes the token from Meta's Graph API Explorer (it only lasts about an hour). HQ swaps it for a 60-day
user token, then asks Meta for the Facebook Page's own token, which never expires. It also finds the Instagram
account linked to that Page, and saves both as IG_USER_ID_MAIN and IG_ACCESS_TOKEN_MAIN (the instagram_main account).
"""

import os

import requests

from . import settings
from .desk.publishers.base import slug

GRAPH = os.getenv("HQ_GRAPH_API", "https://graph.facebook.com/v25.0")
TIMEOUT = 30
USER_ID_KEY, TOKEN_KEY = "IG_USER_ID_MAIN", "IG_ACCESS_TOKEN_MAIN"


class InstagramError(Exception):
    pass


def _env(key: str) -> str:
    return os.getenv(key, "").strip()


def configured() -> bool:
    return bool(_env("IG_APP_ID") and _env("IG_APP_SECRET"))


def status() -> dict:
    return {"configured": configured(), "connected": bool(_env(USER_ID_KEY) and _env(TOKEN_KEY))}


def _get(path: str, base: str | None = None, **params) -> dict:
    try:
        data = requests.get(f"{base or GRAPH}/{path}", params=params, timeout=TIMEOUT).json()
    except (requests.RequestException, ValueError):
        raise InstagramError("Couldn't reach Meta. Check your internet and try again.")
    if "error" in data:
        raise InstagramError(f"Meta said: {data['error'].get('message') or data['error']}")
    return data


IG_LOGIN_GRAPH = os.getenv("HQ_IG_LOGIN_GRAPH_API", "https://graph.instagram.com/v25.0")


def handle_keys(handle: str) -> tuple[str, str]:
    s = slug(handle)
    if not s:
        raise InstagramError("Give the exact Instagram handle to connect.")
    return f"IG_USER_ID_{s}", f"IG_ACCESS_TOKEN_{s}"


def _norm(h: str) -> str:
    return (h or "").strip().lstrip("@").lower()


def _connect_instagram_login(token: str, handle: str, ig_user_id: str) -> dict:
    token, ig_user_id = (token or "").strip(), str(ig_user_id).strip()
    if len(token) < 20 or not ig_user_id:
        raise InstagramError("Give the Instagram token and the account's Instagram id.")
    me = _get("me", base=IG_LOGIN_GRAPH, fields="user_id,username", access_token=token)
    seen = me.get("username", "")
    if _norm(seen) != _norm(handle):
        raise InstagramError(f"That token belongs to @{seen or 'an unknown account'}, not @{_norm(handle)}.")
    if str(me.get("user_id") or me.get("id") or ig_user_id) != ig_user_id:
        raise InstagramError(f"That Instagram id does not belong to @{_norm(handle)}.")
    uk, tk = handle_keys(handle)
    settings.save({uk: ig_user_id, tk: token, f"IG_ROUTE_{slug(handle)}": "instagram_login"})
    return {"handle": _norm(handle), "ig_user_id": ig_user_id, "route": "instagram_login"}


def connect(short_token: str, handle: str | None = None, ig_user_id: str | None = None):
    """With `handle`: connect exactly that account (returns {handle, ig_user_id, route}, no secrets).
    Without: the old single-account behaviour (MAIN keys, returns a message)."""
    if handle and ig_user_id:
        return _connect_instagram_login(short_token, handle, ig_user_id)
    return _connect(short_token, handle)


def _connect(short_token: str, handle: str | None):
    """Swap the pasted token for a lasting one, find the Instagram account, and save both."""
    if not configured():
        raise InstagramError("Save IG_APP_ID and IG_APP_SECRET first (from your Meta app's Settings > Basic).")
    short_token = (short_token or "").strip()
    if len(short_token) < 20:
        raise InstagramError("Paste the long access token from Meta's Graph API Explorer.")
    long_lived = _get("oauth/access_token", grant_type="fb_exchange_token", client_id=_env("IG_APP_ID"),
                      client_secret=_env("IG_APP_SECRET"), fb_exchange_token=short_token).get("access_token")
    if not long_lived:
        raise InstagramError("Meta didn't give back a token. Make a fresh one in the Graph API Explorer.")
    pages = _get("me/accounts", fields="name,access_token,instagram_business_account{id,username}",
                 access_token=long_lived, limit=50).get("data") or []
    if not pages:
        raise InstagramError("That token can't see any Facebook Pages. In the Graph API Explorer, press Generate "
                             "Access Token again and tick your Page when Facebook asks which ones to allow.")
    linked = [p for p in pages if p.get("instagram_business_account")]
    if not linked:
        raise InstagramError("None of your Pages has an Instagram account linked. In Instagram: Settings > Account "
                             "type and tools > make sure it's Professional, then link it to your Facebook Page.")
    if handle:
        return _connect_handle(linked, handle)
    page = linked[0]
    ig_id = page["instagram_business_account"]["id"]
    name = _get(ig_id, fields="username", access_token=page["access_token"]).get("username", "")
    settings.save({USER_ID_KEY: ig_id, TOKEN_KEY: page["access_token"]})
    extra = f" (Page \"{page.get('name', '')}\" was used.)" if len(linked) > 1 else ""
    return f"Instagram connected{f' as @{name}' if name else ''}. This token doesn't expire.{extra}"


def _connect_handle(linked: list[dict], handle: str) -> dict:
    found = []
    for p in linked:
        acct = p["instagram_business_account"]
        uname = acct.get("username") or _get(acct["id"], fields="username", access_token=p["access_token"]).get("username", "")
        found.append((p, acct["id"], uname))
    hits = [f for f in found if _norm(f[2]) == _norm(handle)]
    if not hits:
        saw = "; ".join(f"Page \"{p.get('name', '')}\" -> @{u or '?'}" for p, _, u in found)
        raise InstagramError(f"None of your Pages has @{_norm(handle)} linked. Pages and Instagram accounts seen: {saw}.")
    if len(hits) > 1:
        raise InstagramError(f"More than one Page links @{_norm(handle)}; not choosing for you. Tick only the right Page "
                             "in Facebook's dialog and try again.")
    page, ig_id, uname = hits[0]
    uk, tk = handle_keys(handle)
    settings.save({uk: ig_id, tk: page["access_token"], f"IG_ROUTE_{slug(handle)}": "facebook"})
    return {"handle": _norm(uname), "ig_user_id": ig_id, "route": "facebook"}


def disconnect() -> None:
    settings.save({USER_ID_KEY: "", TOKEN_KEY: ""})
