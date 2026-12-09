# Campaign Desk module contracts

Python 3.12 venv: `~/Documents/CHADCLIP/.venv/bin/python`. Put ffmpeg/ffprobe on PATH:
`export PATH="$HOME/Documents/CHADCLIP/data/chad-practice-tools:$PATH"`. Run tests from the repo root:
`python -m pytest -q tests/desk`. Tests use a throwaway data dir (tests/conftest.py); call `db.init()` first
(see tests/test_chad.py for the pattern). No paid APIs, no network in tests, no Claude API calls.
Read `hq/desk/store.py` (tables + helpers) and `hq/desk/brief.py` (brief shape) first. Do NOT edit store.py, brief.py,
db.py, api.py, or files owned by another module; if you need a schema change, say so in your final report.

Brief field access: `brief.value(b, "platforms")` etc. `store.revision(job_id)["brief"]` is the dict.
Job's current brief revision: `store.job(id)["rev"]`. Platforms are lowercase: tiktok, instagram, youtube.

## render.py  (Chad, editing)  + fixture.py
- `PLATFORMS`: dict platform -> {"w":1080,"h":1920,"max_s":..., "label": "TikTok"...}.
- `ensure_renders(job_id) -> list[int]`: for each candidate with status 'picked' (current rev) x each platform in the brief
  (fallback ["tiktok"]) insert a desk_renders row (INSERT OR IGNORE on the UNIQUE key), return ids. Mark rows with an older
  brief_rev as status 'stale' if the brief changed.
- `render_variant(render_id) -> dict`: idempotent and restart-safe. Reads candidate+asset+brief. Writes
  `store.desk_dir("renders", job_id)/<render_id>-<platform>.mp4.part` then `os.replace` to `.mp4`; sets path, sha256,
  render_seconds, status 'rendered'. If a finished file for identical inputs exists (inputs hash stored in a sidecar json),
  reuse it. A render left 'rendering' by a crash is re-run by the next call. Default 1080x1920 H.264 (yuv420p) + AAC 48k stereo,
  30 fps, +faststart. Reuse `hq.agents.chad.editor` caption writer ideas but keep captions inside the platform safe area
  (top 150px and bottom ~420px free of text), loudnorm speech leveling (I=-16 LUFS), keep subject in frame (blur-fill layout
  as in editor.render; crop layout optional). Captions come from the cached transcript words (moments.transcript_for(asset_id)
  returns {"segments":[], "words":[]} or None) with obvious name/spelling corrections from a `corrections` dict in the brief
  `creative` text when given. Never add music or artwork that is not an asset with rights 'cleared'. Output duration within
  brief duration min/max when known.
- `fixture.py`: `make_spoken_fixture(dir, seconds=75) -> dict {"path","words","transcript_text"}` builds an OWNED test source with
  real speech using macOS `say` (voice Samantha) + ffmpeg (a generated 1280x720 video with a moving test pattern), plus a
  `known_words` list so tests can verify captions; also `transcript.json` with the script's phrases and approximate timings
  measured by ffprobe on each `say` clip (concatenate several short `say` clips with silence between). Falls back to ffmpeg
  `flite`/sine if `say` is missing (mark has_speech False).

## qc.py  (independent reviewer)
- Must NOT import render.py. Uses its own ffprobe/ffmpeg calls.
- `check(render_id) -> dict` `{ "ok": bool, "defects": [{"t": float|None, "what": str, "severity": "fail"|"warn"}], "probe": {...}, "needs_human": [str]}`
  Checks against brief revision: video stream h264 1080x1920 yuv420p, audio aac, duration inside brief min/max, file sha256
  matches the row, loudness (ebur128 integrated between -23 and -12 LUFS) , no >1.5 s of digital silence mid-clip, no black
  frames >0.5 s (blackdetect), caption presence if the brief wants captions (compare with transcript word coverage; warn only),
  required tags/disclosure present in the posting copy if a copy file exists. Stores JSON in desk_renders.qc and sets status
  'rendered' (ok) or 'qc_failed'. 'needs_human' lists exactly what a person should look at (e.g. "Watch 0:12-0:15: caption
  overlaps lower third") when automated checks can't decide.
- `approve(render_id, sha256, reviewer) -> None`: raises ValueError unless qc ok, file's current sha == sha256, status rendered.
  Stores approved_sha, approved_rev (the render's brief_rev), approved_by, status 'approved'.
- `is_approved(render_id) -> bool`: True only if approved_sha == current file sha AND approved_rev == job's current rev. If the
  file changed or brief revision moved on, set status back to 'rendered'/'stale' and return False.

## moments.py  (story producer)
- `transcribe_asset(asset_id, transcriber=None) -> dict`: transcribe once per source sha256, cache at
  `store.desk_dir("transcripts")/<sha>.json`. `transcriber(path)` defaults to `hq.agents.chad.transcribe.transcribe`
  (faster-whisper); tests inject a fake. Cache hit never calls the transcriber. Returns {"segments","words","source":"cache"|"fresh"}.
- `transcript_for(asset_id) -> dict|None`: cached transcript only.
- `shortlist(job_id, count=5, transcriber=None) -> list[int]`: candidate ids. For each cleared source asset restricted to
  its brief `ranges` (whole file if none), build windows on sentence boundaries sized by brief duration (default 15-59 s),
  score with plain rules: hook in first 3 s (question/bold claim/number/imperative), enough context (a named speaker or subject
  in the window), payoff (ends on completed sentence, a conclusion/punchline marker), fit to brief (keyword overlap with
  campaign/creative text), speech density, penalise starting mid-sentence. Fill hook/context/payoff/fit text (fit = a one-line reason
  citing brief words). Check the 20 s before/after for misleading cuts (negation or hedge words like "not", "but", "unless", "I
  was joking", "just kidding" right after the cut end, or right before the start) and add flag `misleading_cut` with the reason.
  Flag `overlap:<other_job_id>` when the same asset+range already has a candidate in another job (cross-account/campaign).
  Rank, dedupe overlapping windows, prefer ONE strong cut when only one earns it (drop anything scoring < 55% of best).
  Insert desk_candidates (status 'shortlist'; best N become 'picked' unless flagged misleading_cut). Idempotent per (job, rev).
- `editorial_packet(job_id) -> str`: markdown with brief rules + timestamped excerpts (with 20 s of context each side) for
  Claude to judge hard calls; written to `store.desk_dir("packets")/job-<id>.md`.

## accounts.py, deliver.py, tracker.py  (account operator)
- accounts: `add(platform, handle, audience=None, followers=None, verified=False, linked_clipping=False) -> id`;
  `set_flag(account_id, **flags)`; `set_campaign_status(account_id, job_id, status)`;
  `match(job_id) -> {"eligible":[account dicts], "ineligible":[{"account":..., "reasons":[...]}], "gap": bool}` using brief
  platforms, audience (country, min_followers, min_age), account caps (count accounts already used on this job),
  verification, linking and campaign approval. Reasons are plain words. Never choose silently when two are eligible: sort
  by followers desc and return the first as `"best"`.
  `setup_kit(platform, audience="US", niche="clips", job_id=None) -> dict` AND writes
  `~/Desktop/CHADCLIP/Account Setup/<platform>-<slug>.md`-style kit under `store.desk_dir("setup-kits")` (the pipeline
  copies to Desktop): audience, 5 handle alternatives (check format rules of the platform, no trademarks of the campaign
  brand), bio, an original avatar PNG generated with ffmpeg (no logos, no faces) , official signup steps (plain list with
  the official URL), "link it on Clipping.net" instructions, and what Steven does himself (signup, recovery, 2FA,
  ownership verification). No secrets. Also returns status checklist keys: signup, verification, campaign_approval, payout_setup.
- deliver: `deliver(render_id, root=None) -> Path`. Refuses (ValueError with plain reason) unless `qc.is_approved(render_id)`
  and the job is not held. `root` default `~/Desktop/CHADCLIP/Ready to Post` (override env `CHADCLIP_READY_ROOT`; tests pass a
  tmp dir). Builds `<root>/<campaign>/<bounty>/<clip>/` in a sibling `.partial-<id>` dir, writes the MP4 (sha verified after copy),
  `posting-card.md` and `posting-card.json` (destination handle, copy-ready caption, tags, disclosure text + exact platform
  label for TikTok "Content disclosure setting / Branded content" or Instagram "Paid partnership label" or YouTube "paid
  promotion" per platform, required sound instructions (native in-app sound only when music is needed, never a downloaded
  track), exact bounty link, submission note, local-time + UTC deadline, brief revision, file sha256), then os.replace to the
  final dir. Retry after a crash is safe: if the final dir is complete (card json has same sha) return it; remove stale
  .partial dirs. Never writes drafts/fixtures here: refuse when the job's origin or any asset is marked fixture (job title
  startswith "[FIXTURE]" or env test flag) unless `allow_fixture=True` and then use `<root>/../Fixture Drafts`.
  Sets render status 'delivered', delivered_path.
- tracker: `record_post(render_id, url, posted_at=None) -> dict` stores event 'posted' with url, computes
  `submit_by` with `brief.submission_deadline(posted_at, brief)`, writes needs; `mark_submitted(job_id, render_id=None, evidence=None)`,
  `mark_accepted`, `record_earning(job_id, kind, amount, evidence)` with kind in ('earned_est','paid') ; paid and estimated are
  separate; evidence required for 'paid'. `submission_status(job_id) -> list[dict]` per post: url, posted_at, submit_by,
  hours_left, state (posted, submitted, accepted), est, paid. `handoff(job_id) -> str` the bounty handoff text for Steven to
  submit himself (never automate Clipping.net). Validate URL looks like a public tiktok/instagram/youtube post URL.
