"""Campaign Desk: turns a pasted clipping bounty into reviewed, ready-to-post videos and a submission handoff.

Modules (owner in brackets):
  store      shared tables and helpers                          [coordinator]
  brief      text -> editing brief with the original wording    [Scout]
  intake     links/text/files -> job, dedupe, revisions         [Scout]
  rights     membership, asset and account checks, holds        [Scout]
  moments    transcription cache, shortlist, ranking            [Story producer]
  render     platform variants with ffmpeg, resumable           [Chad]
  qc         independent final-export checks                    [Reviewer]
  accounts   handle matching and setup kits                     [Account operator]
  deliver    Ready to Post package and posting card             [Account operator]
  tracker    post URL, deadlines, submission, earnings          [Account operator]
  pipeline   state machine that moves a job forward             [Coordinator]
  needs      Needs Me list, priority and per-campaign stats     [Coordinator]
"""
