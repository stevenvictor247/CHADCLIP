"""The one contract every publisher follows. The executor (hq/desk/publishing.py) owns claiming, checkpoints, timeouts,
reconciliation and verification; an adapter only talks to its provider.

Rules for adapters
- Never create a second post: publish() is called once per (clip, account). reconcile() only LOOKS; it never posts.
- Call attempt.checkpoint(provider_job_id) as soon as the provider hands back any id, BEFORE waiting on processing.
- Raise PreSendError only when nothing could have reached the provider (missing credential, file unreadable, bad config).
  Any other exception after a request was sent is treated as "unknown": the destination is held until reconcile() answers.
- Secrets come from secret(name) (environment, filled from HQ's settings store). Never log or return a secret.
- All HTTP goes through self.http (a requests-like session) so tests can fake it. No network in tests.
"""

import os
import re
from dataclasses import dataclass, field
from typing import Callable


class PreSendError(Exception):
    """Nothing reached the provider. Safe to fix and try again."""


class ProviderUnknown(Exception):
    """A request may have reached the provider (timeout, dropped connection). Hold and reconcile; never retry blindly."""


def slug(handle: str) -> str:
    """Handle -> upper-case env-key fragment: '@gwill.cuts' -> 'GWILL_CUTS'."""
    return re.sub(r"[^A-Za-z0-9]+", "_", handle.strip().lstrip("@")).strip("_").upper()


def secret(name: str) -> str | None:
    v = os.environ.get(name, "").strip()
    return v or None


@dataclass
class Attempt:
    """Everything an adapter needs for one publish. `account` and `render` are desk table rows (dicts)."""
    pub_id: int
    render_path: str
    caption: str
    account: dict
    platform: str
    disclosure: dict = field(default_factory=dict)      # {"required": bool, "platform_label": str|None, "brief_wording": str|None}
    campaign: str | None = None
    media_url: Callable[[], str] | None = None          # returns a scoped, expiring public URL for the approved file (providers that fetch)
    checkpoint: Callable[[str], None] = lambda provider_job_id: None


@dataclass
class Result:
    """state: published | processing | unknown | failed | needs_steven.
    published/processing results carry what verification needs; the executor verifies before 'ready to submit'."""
    state: str
    provider_job_id: str | None = None
    platform_post_id: str | None = None
    permalink: str | None = None
    author_handle: str | None = None        # as reported by the provider, compared with the roster handle
    note: str | None = None
    absent: bool = False                    # reconcile only: the provider positively confirms nothing was created


class Publisher:
    name = "base"
    platforms: tuple[str, ...] = ()

    def __init__(self, http=None):
        self.http = http

    def capability(self, account: dict) -> dict:
        """No network. {"method": public_direct|inbox_draft|manual|disconnected, "ready": bool, "why": str|None}.
        Checks only that this handle has its own credential and channel configured."""
        raise NotImplementedError

    def publish(self, attempt: Attempt) -> Result:
        raise NotImplementedError

    def reconcile(self, provider_job_id: str | None, account: dict) -> Result:
        """Look up a previous attempt at the provider. Never creates anything."""
        raise NotImplementedError

    def verify(self, result: Result, account: dict) -> dict:
        """Open or query the post and confirm identity. {"ok": bool, "author": str|None, "permalink": str|None, "why": str|None}."""
        raise NotImplementedError


_REGISTRY: dict[str, type] = {}


def register(cls):
    _REGISTRY[cls.name] = cls
    return cls


def get(name: str, http=None) -> Publisher:
    if name not in _REGISTRY:
        raise PreSendError(f"unknown publisher {name!r}")
    return _REGISTRY[name](http=http)


def names() -> list[str]:
    return sorted(_REGISTRY)
