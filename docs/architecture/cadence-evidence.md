# Cadence Evidence and Safe Transforms

## Ownership

- `mediaforce/encoding/cadence.py` owns bounded cadence analysis, idet parsing,
  deterministic classification, evidence shaping, and the symbolic transform
  allow-list.
- `mediaforce/library/probe.py` records ffprobe stream metadata and runs bounded
  idet ranges only when frame order is not already known to be progressive.
- `mediaforce/library/scanner.py` preserves cadence summaries while reconciling
  unchanged catalog rows. Missing, malformed, old, or retryable cadence
  remains non-current evidence and does not make routine inventory refresh
  decode the source again.
- `mediaforce/library/evidence_state.py` projects canonical cadence JSON into
  independently queryable current, analysis-required, or
  classification-required state without changing the payload.
- `mediaforce/library/planner.py` binds persisted cadence facts to the source
  fingerprint, cadence transform policy, and versioned evidence envelope
  carried by each manifest item.
- `mediaforce/encoding/video_filters.py` is the only place that compiles a
  resolved cadence transform into an ffmpeg filter graph.

## Evidence contract

Cadence evidence version 1 persists:

- ffprobe field order, average and nominal frame rate, and time base
- bounded idet ranges, frame limits, measured frame counts, and tool identity
- progressive, TFF, BFF, repeated-field, and undetermined counts
- classification, confidence, coverage, rationale, and transform identity

The manifest evidence ID includes the source fingerprint, cadence transform
policy, measurement ranges, tool version, and derived decision. A source,
transform-policy, or tool change therefore produces a different identity
rather than silently reusing stale cadence facts.

## Classification and gates

The deterministic classifier emits `progressive`, `tff`, `bff`, `telecine`,
`mixed`, or `unknown`. High-confidence progressive, interlaced, and telecined
results compile to one of four symbolic plans:

- `none`
- `bwdif_tff`
- `bwdif_bff`
- `fieldmatch_decimate`

Progressive is judged against determined frames: at least 95% of the frames
idet could classify must be progressive, and at least 80% of the sample must be
determined. idet reports a frame as undetermined when it lacks field detail,
which includes the first frames of each sampled range while its multi-frame
state warms up, so undetermined frames are not evidence of interlacing.
Confidence still counts every sampled frame. Interlaced, telecine and mixed
rules are unchanged.

Only those IDs can become filter graphs. Raw policy or model-generated filter
strings are never accepted.

Mixed, unknown, low-coverage, and low-confidence results block sample search
and production before ffmpeg starts. The LLM cannot choose a cadence
transform.

The evidence state separates two kinds of `unknown`. When some sampled range
could not be measured, or too few frames were read, the file still needs
analysis. When every sampled range was measured and the result is still
ambiguous, measuring again gives the same answer, so the file is current evidence
with a blocked decision: a judgment for the user, not more analysis.

The user answers that judgment per file: `Compress it as it is` in the Mac app
accepts the named files whose measured frames are at most 2%
interlaced-looking. The acceptance is written into the file's stored cadence
summary as `owner_acceptance`, bound to the source fingerprint and a hash of the
measurement. The one classifier path then resolves the file to `transform: none`
with `owner_accepted_as_is`, so the queue gates, the manifest, and the filter
compiler agree. A new measurement or a different source drops the acceptance.
Files above 2% stay blocked and are listed on their page.

No transform handles a mixed or partly interlaced file, so there is no
"encode anyway" for them. The owner can instead choose `Keep original` for any
file held for its motion pattern, including one `Compress it as it is` could accept. The
choice is stored per file in `motion_keep_decisions`, bound to the source
fingerprint the evidence uses, and audited in `item_events`. While the source is
unchanged, the queue's motion-pattern gate puts the file in its own kept group:
no queue, check, or held-files sweep takes it, `Compress it as it is` for a group
of files leaves it out, and pages count it as settled rather than as work, with
its reason still listed. A season whose remaining files are all published or
kept original is finished. A kept file that `Compress it as it is` could accept
offers it on its own row; choosing it there clears the keep, audited in
`item_events`, and accepts the file as-is. A kept file it could not accept, such
as a partly interlaced one, is refused.

Keeping is refused, naming the files, while any of them has encode work queued,
running or retrying, or a copy not yet published; the owner lets that work
finish or stops it first. As a backstop, dispatch stops a queued job that would
make a kept file (`terminal_reason: kept_original`) and publishing refuses a
kept file even when forced. Evidence work never selects a kept file for a
motion-pattern check, and a worker claiming the batch releases a check queued
before the file was kept.

A changed source lapses the choice: the scanner removes it in the same
transaction that records the new source, so the old source coming back cannot
revive it, and every reader treats a different fingerprint as lapsed.
`library/motion_keep_state` holds those reads for every caller.

A stored decision is also compared with what the current classifier makes of the
stored measurements. When they differ, because the classifier changed after the
file was measured, the file needs only reclassification. The evidence worker
re-derives the decision from the stored counts without running ffmpeg again.
Sampling, preview clips, and production all call the same filter
compiler, so the reviewed transform cannot drift before the final encode.

Folder, season, older-season, and recovery actions partition their candidate
set before writing a run manifest or requeueing failed children. Only items with
current, resolved cadence evidence enter production; measured blockers and items
that still need cadence evidence remain original, get their analysis queued, and
are named one by one in the action's `left_out` list with a plain reason. The
action is refused only when no selected item is cleared, so one file's cadence
problem never holds its siblings. Each held item also gets a row in
`production_holds` naming the scope, the queue mode (folder, season override,
or older seasons) and the approval it was held under. The web app's
`held-files-worker` queues held items whose evidence has since cleared as a
separate run under that same approval, without waiting for the scope's current
run and without clearing or retrying the scope's earlier jobs. A held item that
an active encode is already making keeps waiting until that encode lets it go. If the approval changed,
or the queue refuses the files outright, nothing is queued and the hold keeps
that status so the files stay listed. Sample actions keep their hard blocker because
they select exactly one item.

New manifests built from catalog rows without cadence evidence remain blocked
until cadence analysis is refreshed. Already-written legacy manifests that
predate the cadence contract remain runnable; rebuilding them opts them into the
evidence gate instead of silently treating unknown material as progressive.
