"""Desk: the campaign coordinator. Moves each campaign job forward and never touches Clipping.net."""

import json

from ... import db
from ...desk import needs, pipeline
from ..base import Agent


class Desk(Agent):
    def __init__(self):
        super().__init__(
            name="Desk",
            role="Campaign coordinator. Turns a pasted bounty into an editing brief, checks rights, has Chad edit, the "
                 "reviewer check, and puts approved clips with a posting card in Ready to Post. Nothing posts or submits itself.",
            params_help='{"job": 3} moves one campaign job forward. No params = check every open job.',
            schedule=[(0.25, "Check campaign jobs and the drop folders.", {})],
            free=True,
        )

    def nothing_to_do(self, instructions: str, params: dict) -> bool | None:
        if params:
            return None
        return not db.rows("SELECT 1 FROM desk_jobs WHERE stage NOT IN ('done') LIMIT 1")

    def run(self, task: dict) -> str:
        p = json.loads(task.get("params") or "{}")
        if p.get("job"):
            r = pipeline.advance(int(p["job"]))
            return f"Job #{r['job_id']}: " + ("busy elsewhere" if r.get("busy") else f"{r['stage']}"
                                               + (f", {len(r['needs'])} thing(s) need you" if r["needs"] else ""))
        from ...desk import executor
        settled = executor.recover()
        moved = 0
        for j in db.rows("SELECT id FROM desk_jobs WHERE stage NOT IN ('done', 'held')"):
            if pipeline.queue(j["id"]):
                moved += 1
        return f"Queued {moved} campaign job(s); settled {len(settled)} unfinished post(s)."
