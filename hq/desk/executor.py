"""The publishing executor: the only code that sends an approved clip to a provider.

One path for every platform and publisher:
  precheck -> claim (unique per clip+account) -> checkpoint provider id -> publish -> poll -> verify identity -> published
Any doubt after a request left the machine becomes 'unknown': that destination is held, nothing is retried, no other account
or provider is used, until reconcile() reads the provider and settles it. Only the process holding the leader lock publishes,
so a restart or a second instance can never send the same job twice.
"""

import os
import time
from pathlib import Path

from .. import db
from ..config import DATA_DIR
from . import accounts, publishing, store
from . import publishers as pubs
from .publishers.base import Attempt, PreSendError, Result

PROCESS_SECONDS = 300          # how long to keep checking a post that is still processing
STALE_SECONDS = 180            # a 'publishing' job with no update for this long belongs to a dead process
_lock_file = None


def leader() -> bool:
    """True if this process holds the single publishing lock. The OS releases it if the process dies."""
    global _lock_file
    if _lock_file is not None:
        return True
    f = open(Path(DATA_DIR) / "publishing.lock", "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _lock_file = f
    return True


def _log(job_id, pub_id, note):
    store.event(job_id, "publish_attempt", evidence=f"pub#{pub_id}: {note}"[:300])


def _adapter(account: dict, http=None):
    name = account.get("publisher")
    if not name or name not in pubs.names():
        raise PreSendError(f"@{account['handle']} has no publisher assigned (assigned: {name or 'none'})")
    return pubs.get(name, http=http)


def assign_publisher(account_id: int, publisher: str) -> None:
    """One explicit publisher per handle. Changing it is refused while any attempt for the handle is unsettled."""
    a = accounts.get(account_id)
    if a.get("publisher") and a["publisher"] != publisher:
        open_jobs = db.rows("SELECT 1 FROM desk_publish_jobs WHERE account_id = ? AND status IN ('publishing', 'processing', 'unknown')", account_id)
        if open_jobs:
            raise ValueError(f"@{a['handle']} has an unsettled post on {a['publisher']}. Reconcile it before switching publishers.")
    publishing.set_route(account_id, publisher=publisher)


def precheck(render_id: int, account_id: int, http=None) -> list[str]:
    why = publishing.precheck(render_id, account_id)
    a = accounts.get(account_id)
    r = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    if not a or not r:
        return why
    if a.get("permission") == "paused":
        why.append(f"@{a['handle']} is paused")
    try:
        cap = _adapter(a, http).capability(a)
        if not cap.get("ready"):
            why.append(cap.get("why") or f"@{a['handle']} is not connected on {a.get('publisher')}")
    except PreSendError as e:
        why.append(str(e))
    if a["platform"] == "x":   # X's automation rules: never several near-identical posts from several accounts
        other = db.rows("SELECT p.account_id FROM desk_publish_jobs p JOIN desk_renders r ON r.id = p.render_id "
                        "WHERE r.candidate_id = ? AND p.account_id != ? AND p.status != 'failed' AND p.account_id IN "
                        "(SELECT id FROM desk_accounts WHERE platform = 'x')", r["candidate_id"], account_id)
        if other:
            why.append("this clip already goes to another X account; X forbids near-identical posts across accounts")
    if not leader():
        why.append("another CHADCLIP instance holds the publishing lock")
    return list(dict.fromkeys(why))


def publish_render(render_id: int, account_id: int, http=None, media_url=None, sleep=time.sleep) -> dict:
    """Publish one approved render to one account. Returns {state, pub_id, url, note}. Safe to call twice."""
    why = precheck(render_id, account_id, http)
    if why:
        return {"state": "blocked", "pub_id": None, "url": None, "note": "; ".join(why)}
    a = accounts.get(account_id)
    r = store.one("SELECT * FROM desk_renders WHERE id = ?", render_id)
    adapter = _adapter(a, http)
    pub_id = publishing.claim(render_id, account_id)
    if pub_id is None:
        return {"state": "duplicate", "pub_id": None, "url": None, "note": "already claimed or finished: not publishing again"}
    publishing.update(pub_id, publisher=a["publisher"])
    j = store.job(r["job_id"])
    card = _card(r, j, a)
    _log(j["id"], pub_id, f"claimed for {a['platform']} @{a['handle']} via {a['publisher']}")
    attempt = Attempt(pub_id=pub_id, render_path=r["path"], caption=card["caption"], account=a, platform=a["platform"],
                      disclosure=card["disclosure"], campaign=j["campaign"], media_url=media_url,
                      checkpoint=lambda pid: publishing.submitted_to_publisher(pub_id, a["publisher"], pid))
    try:
        res = adapter.publish(attempt)
    except PreSendError as e:
        publishing.fail(pub_id, str(e))
        _log(j["id"], pub_id, f"not sent: {e}")
        return {"state": "failed", "pub_id": pub_id, "url": None, "note": str(e)}
    except Exception as e:   # includes ProviderUnknown: a request may have reached the provider
        note = f"unknown after send ({type(e).__name__}); reconcile before any retry"
        publishing.update(pub_id, status="unknown", note=note)
        _log(j["id"], pub_id, note)
        return {"state": "unknown", "pub_id": pub_id, "url": None, "note": note}
    return _settle(pub_id, adapter, a, res, sleep)


def _card(r: dict, j: dict, a: dict) -> dict:
    from . import deliver
    b = store.revision(j["id"], r["brief_rev"])["brief"]
    c = deliver.build_card(r, j, b, a["handle"])
    return {"caption": c["caption"], "disclosure": c["disclosure"]}


def _settle(pub_id: int, adapter, a: dict, res: Result, sleep) -> dict:
    """Turn a provider result into a job state. Never reports 'published' without a verified identity."""
    pj = store.one("SELECT * FROM desk_publish_jobs WHERE id = ?", pub_id)
    if res.provider_job_id:
        publishing.submitted_to_publisher(pub_id, a["publisher"], res.provider_job_id)
    waited = 0
    while res.state == "processing" and waited < PROCESS_SECONDS:
        sleep(10)
        waited += 10
        publishing.update(pub_id, status="publishing")   # heartbeat
        res = adapter.reconcile(res.provider_job_id or pj["publisher_job_id"], a)
    if res.state == "needs_steven":
        publishing.needs_steven(pub_id, res.note or "needs your action")
        return {"state": "needs_steven", "pub_id": pub_id, "url": None, "note": res.note}
    if res.state == "failed":
        publishing.fail(pub_id, res.note or "provider reported failure")
        return {"state": "failed", "pub_id": pub_id, "url": None, "note": res.note}
    if res.state != "published":
        note = res.note or ("still processing after the time limit; will keep checking" if res.state == "processing" else "outcome not known")
        publishing.update(pub_id, status="unknown", note=note)
        return {"state": "unknown", "pub_id": pub_id, "url": None, "note": note}
    # published at the provider: prove identity before it counts
    v = adapter.verify(res, a)
    author = (v.get("author") or res.author_handle or "").lstrip("@").lower()
    if not v.get("ok") or not (v.get("permalink") or res.permalink):
        publishing.update(pub_id, status="needs_steven", public_url=res.permalink, note=f"published but not verified: {v.get('why') or 'link did not check out'}")
        return {"state": "needs_steven", "pub_id": pub_id, "url": res.permalink, "note": v.get("why")}
    if author and author != a["handle"].lower():
        publishing.update(pub_id, status="needs_steven", public_url=res.permalink,
                          note=f"HANDLE MISMATCH: posted under @{author}, expected @{a['handle']}. Check the connection.")
        return {"state": "needs_steven", "pub_id": pub_id, "url": res.permalink, "note": "handle mismatch"}
    url = v.get("permalink") or res.permalink
    publishing.update(pub_id, status="published", public_url=url, verified_at=db.now(), error=None, note=None,
                      publisher_job_id=res.platform_post_id or res.provider_job_id)
    db.execute("UPDATE desk_accounts SET verified = 1 WHERE id = ?", a["id"])    # provider confirmed the identity
    store.event(pj["job_id"], "posted", url=url, render_id=pj["render_id"], evidence=f"verified via {a['publisher']}")
    return {"state": "published", "pub_id": pub_id, "url": url, "note": None}


def reconcile(pub_id: int, http=None, sleep=time.sleep) -> dict:
    """Settle an 'unknown' or 'processing' job by asking the provider. Never creates a post."""
    pj = store.one("SELECT * FROM desk_publish_jobs WHERE id = ?", pub_id)
    a = accounts.get(pj["account_id"])
    adapter = _adapter(a, http)
    if not pj["publisher_job_id"]:
        # no provider id was ever recorded: the provider may still have the post, and we cannot look it up. Hold.
        publishing.update(pub_id, status="unknown", note="no provider id recorded; check the account's recent posts by hand")
        return {"state": "unknown", "pub_id": pub_id, "note": "no provider id recorded"}
    try:
        res = adapter.reconcile(pj["publisher_job_id"], a)
    except Exception as e:
        return {"state": "unknown", "pub_id": pub_id, "note": f"provider not reachable ({type(e).__name__})"}
    if res.absent:
        publishing.fail(pub_id, "provider confirms nothing was created; safe to retry")
        _log(pj["job_id"], pub_id, "reconciled: absent at provider, marked failed (retryable)")
        return {"state": "failed", "pub_id": pub_id, "note": "absent at provider"}
    return _settle(pub_id, adapter, a, res, sleep)


def recover(http=None, startup: bool = False) -> list[dict]:
    """Jobs a dead process left 'publishing' become 'unknown' (all of them at startup, stale ones otherwise), then every
    unknown or processing job is reconciled. Only the lock holder recovers, so two instances never race."""
    if not leader():
        return []
    out = []
    for p in db.rows("SELECT * FROM desk_publish_jobs WHERE status = 'publishing'"):
        if startup or time.time() - _epoch(p["updated_at"]) > STALE_SECONDS:
            publishing.update(p["id"], status="unknown", note="process stopped mid-publish; reconciling")
    for p in db.rows("SELECT id FROM desk_publish_jobs WHERE status IN ('unknown', 'processing')"):
        out.append(reconcile(p["id"], http))
    return out


def _epoch(iso: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


def settle_operator(pub_id: int, state: str, permalink: str | None = None, author_handle: str | None = None, note: str | None = None) -> dict:
    """The operator (a Claude session using the Metricool tools) reports what it did for a Metricool hand-off. The result is
    then settled through the normal reconcile path, so identity is verified exactly as for any other publisher."""
    from .publishers import metricool
    metricool.record_outcome(pub_id, state, permalink=permalink, author_handle=author_handle, note=note)
    pj = store.one("SELECT * FROM desk_publish_jobs WHERE id = ?", pub_id)
    if not pj["publisher_job_id"]:
        publishing.submitted_to_publisher(pub_id, "metricool", f"operator:{pub_id}")
    return reconcile(pub_id)
