# Stream Budget and Feasibility Ledger

## Ownership

- `mediaforce/encoding/streams.py` owns the immutable production stream plan:
  selected audio, subtitles, and attachments plus copy, transcode, or drop
  decisions and output codec/bitrate details. A stereo downmix records
  `output_channels` on the audio stream (see `sound-choices.md`).
- `mediaforce/tuning/stream_budget.py` prices that plan against the canonical
  per-item size goal. It is the only authority for non-video overhead,
  remaining video bytes/bitrate, uncertainty, and arithmetic feasibility.
- `mediaforce/library/planner.py` persists the plan and ledger on manifest
  items. Queued sample and production jobs carry the same identity-bound
  payload rather than recomputing stream choices later.
- `mediaforce/encoding/quality_search.py` hands ledger-backed work to
  `mediaforce/tuning/target_size_search.py`, which samples CRF candidates
  against the remaining video budget without changing transforms, caps, stream
  choices, or quality floors.
- `mediaforce/encoding/commands.py` compiles the exact persisted stream plan
  into ffmpeg mappings and codec arguments.
- `mediaforce/encoding/manifest.py` verifies the actual final output against
  the resolved final-output band and records any bounded retry or needs-review
  outcome.

## Contract

The versioned ledger is bound to the source ID and fingerprint, resolved policy
hash, canonical size goal, output container, and production stream-plan ID. A
consumer must reject a ledger whose source, policy, target, container, or stream
plan no longer matches the current item.

Each audio, subtitle, attachment, and container entry records:

- selected source stream and production action
- output codec and bitrate when applicable
- estimated bytes plus lower and upper bounds
- provenance, confidence, and whether measurement is still required
- a plain-language rationale for exact values or fallbacks

User-facing MB remains decimal. Canonical arithmetic uses integer bytes.

## Feasibility

New ledgers distinguish three deterministic states:

- `feasible`: a positive video budget remains with sufficiently bounded
  non-video costs
- `arithmetically_infeasible`: even the minimum production stream plan leaves
  no positive video budget
- `requires_measurement`: an unknown stream cost or missing runtime prevents a
  trustworthy total

Historical ledgers may still contain `aggressive_but_measurable`. New ledgers
do not infer likely damage from source-size percentages or generic bitrate
thresholds: any known positive video budget is `feasible`, and the measured
quality search plus user review decides whether the requested tradeoff is
acceptable.

Arithmetic infeasibility is never delegated to an LLM. Quality risk remains a
separate measured outcome for target-size search and user review.

`stream_budget_projection_blocker()` exposes the same deterministic arithmetic
for planning surfaces. Movie candidate projection and CLI/web start actions use
that result before creating sample jobs, manifests, or encode jobs. Sample
confirmation checks the proposed policy, while production queueing checks the
accepted calibration policy through an in-memory override before persisting it.
A target whose lower sample-band bound is above the configured source-relative
cap is a hard workflow blocker; `requires_measurement` remains available for
measured review instead of being treated as impossible.

## Target-size search

For a runtime-based look, the reference size includes one stereo Opus track at
the configured rate. When the selected sound and subtitles need more than that
allowance, the extra bytes shift the file target and both size bands by the
same amount. The permitted variation in picture bytes and the automatic allowance
for a larger quality-safe picture stay the same. The original-size cap
still covers the whole file. An absolute per-file goal includes every track.

The first representative sample uses the file target less all selected streams
and the container allowance. The search records a typed trace containing:

- sampled clip bytes when the sample engine reports them
- predicted whole-episode video bytes
- predicted whole-episode total bytes after non-video ledger bytes are added
- the selected CRF, measured quality score, quality floor, sample target band,
  source cap, ledger identity, stream-plan identity, and transform-plan identity

`video.max_crf` defines the initial search range. Size-directed search may
expand beyond that inherited default in measured steps, but never beyond the
explicit `video.target_search_max_crf` ceiling. The trace records both bounds
and whether expansion was measured or selected. Legacy saved jobs without the
explicit ceiling retain their original `max_crf` as the hard replay bound.

The search does not relax max size caps, lower quality floors, pick cadence
transforms, change stream selection, or rewrite a user's size goal.
Monotonic curves select a
candidate inside the sample band when one exists. Arithmetic impossibility,
quality-floor conflict, and exhausted or noisy non-monotonic searches surface as
structured infeasibility, quality-conflict, or needs-review outcomes.
The main search measures at most six settings. When that budget ends with the
band between two adjacent measured settings that both meet the quality floor
and the source cap on a monotonic curve, it measures up to three more settings
strictly between them, halving the gap each time, and selects the first one
that lands in the band. A bracket that fails the quality floor, a
non-monotonic curve, or no bracket at all keeps the earlier outcome. When every
setting between the two was measured and none lands in the band, the search
reports `quality_safe_bracket_misses_target_band` with both sides' sizes, and
encode recovery asks the user the same one-file size question, proposing the
larger quality-safe size. Nothing is raised without that answer, because no
quality floor was broken.

When no measured setting passes the quality floor, the trace has no reachable
size. The file retries through its normal attempt limit. For a sample whose
size search fails with a quality-safe alternative, Mediaforce can render that
setting for comparison. The job still records a failed search and cannot
approve the alternative or queue production.

Target-size search never changes the goal itself. When a measured
quality-floor violation shows the goal is too small for one file, encode
recovery records an item-local size exception at the smallest quality-safe
size within the automatic allowance and queues only that file again; beyond
the allowance it asks the user about that one file
(`mediaforce/web/runtime/size_exception.py`).

Production encodes verify actual output bytes against the resolved final band
from the same size goal, currently ±5% by default. A final miss can retry only
once. The completed output calibrates the sample curve's video-byte projection;
an already measured candidate may be reused when that corrected projection is
inside the final band. Otherwise Mediaforce may first interpolate one integer
CRF inside an existing calibrated bracket. Without a bracket, it runs a bounded
directional seed using calibrated same-side evidence when available and the
conservative bitrate-halving prior otherwise. It may then place a second sample
with a content-derived log-space secant between the completed output anchor and
the first measured/calibrated point. Only when the first and second measured
probes straddle the final band may it place a third sample by strict log-space
interpolation between them; it never performs a third same-side extrapolation.
The retry planner allows at most three sample measurements and one replacement
full encode. The replacement
full encode starts only when a new sample supplies a real quality score that
meets the configured floor, remains under the source-relative cap, and its
calibrated total projection is inside the final band. If no bounded measured
retry is available, or if the retry budget is exhausted, the item enters a
needs-review failure state rather than falling back to quality-first encoding
or silently relaxing the approved constraint.
When retry planning declines, the target-size trace keeps the item fail-closed
and records a stable `final_retry_skipped_*` `selection_reason` plus a bounded
`final_retry_skip` detail block. The reason distinguishes invalid trace inputs,
unsafe calibration, missing directional candidates, source-cap rejection,
missing calibrated brackets, unavailable measurement, and interpolation
failure. This telemetry never authorizes another retry, changes the one-retry
budget, extrapolates outside measured candidates, or alters targets, CRF bounds,
sample cadence, source caps, or quality floors.

A terminal final-size miss also blocks every production queue entrypoint from
reusing the same reviewed contract for the items that missed. When the failure
analysis names those items, a requeue leaves out only them, keeps their
artifacts, and queues their siblings. A shard that missed as a whole covers
each of its files, and a miss that names no file covers every file of that run:
those files are left out with a plain reason that says Mediaforce cannot tell
which one missed, and files outside the run still queue. Only when a covered
file has no library item to name, or every queued file is covered, does the
whole requeue fail closed. Before a requeue clears the folder's ended runs,
each miss is also kept on its files as an item event with the approval it
missed under, so a later requeue, or a newer run that finished after it, cannot
let those files retry under the same approval. A run saved without its
approval keeps its miss under the approval current at that requeue, so it
still needs another sampled review. Queue admission records the
approved sample identity and a normalized user-intent contract covering size,
compression, quality, resolution, and retained streams. Recovery requires both a new
representative sample and a changed user-intent contract; a new approval
timestamp, unrelated policy edit, lifecycle override, schedule bypass, or raw
policy-hash change is not sufficient. Missing or malformed historical contract
evidence fails closed and requires another sampled review. For a legacy
single-item manifest written before approval contracts existed, Mediaforce may
recover after that review only when the recorded failed target, item duration,
and newly approved size goal prove that the size contract changed. Missing
duration or target evidence still fails closed.

## Fallbacks and migration

The container allowance grows with runtime above a small floor for the header. Unknown copied stream sizes use
explicit bounded fallbacks and keep `requires_measurement` visible.

Legacy manifests without a ledger remain runnable through the compatibility
stream selector. Newly planned or retried work receives a ledger and must use
its production stream plan consistently across sample search, API payloads,
queued jobs, command construction, and final validation.

The final validator must apply the same compression-intent contract as the
production encode. When an approved intent explicitly accepts an under-target
result, an otherwise healthy staged file below the lower size bound passes the
size-contract check; results above the upper bound remain blocked. Validation
must record that the under-target result was accepted so promotion evidence
does not contradict the encode decision.
