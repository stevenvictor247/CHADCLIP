# Campaign Desk

Paste a bounty link or the company's instructions into the CHADCLIP tile (HQ City), the Clips tab (Agent HQ) or chat.
All three call one service (`hq/desk/intake.submit`) and return the same job ID and status. The Scout inbox
(`POST /api/scout/inbox`) creates the same job, then Scout rates the campaign.

## Rules the desk enforces
- Clipping.net links are saved as bookmarks and never fetched. The job asks once for that bounty's Brief, Assets and
  Overview/announcements. Replaying identical input reopens the job; changed instructions at the same link make a dated
  revision, void old approvals and mark those edits stale.
- Membership, each asset's permission, and account eligibility are separate checks. Joining a campaign does not clear its
  source URLs (`campaigns.as_creators` only offers sources with recorded permission).
- Holds (AI-edit restriction, school mentions, restricted topics, rights conflicts) stop only that job. Release needs a note.
- Approval is tied to the exact file SHA-256 and brief revision. A changed file or revision goes back to review.
- Ready to Post (`~/Desktop/CHADCLIP/Ready to Post/<campaign>/<bounty>/<clip>/`) gets only approved, non-fixture clips. Fixtures go
  to `Fixture Drafts`. Footage drops into `~/Desktop/CHADCLIP/Drop Here/<job>/` and the job resumes.
- Nothing posts or submits itself. You publish, paste the public post URL; the deadline is computed from the real post time.

## Run
`python -m hq serve` (Mac: `~/Documents/CHADCLIP`, `.venv/bin/python`, ffmpeg on PATH). HQ City reaches it at
`CHADCLIP_URL` (default `http://127.0.0.1:8000`) through a narrow bridge in `~/Documents/HQ-City-Preview/server.py`.
Demo: `HQ_DATA_DIR=<scratch> HQ_WHISPER_MODEL=<model dir> python -m hq.desk.demo`. Tests: `python -m pytest tests/desk`.
Module contracts: `docs/desk-contracts.md`.
