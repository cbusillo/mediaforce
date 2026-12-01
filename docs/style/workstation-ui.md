# Workstation UI Guide

Use this guide when changing Mediaforce's primary user surfaces: the home
screen, folder workspace, queue views, review surfaces, and other screens where
the Director scans state and decides what to do.

This guide is the canonical contract for Mediaforce user surfaces. Active
plans may apply it to a specific workflow, but they do not override it with a
different visual or language model.

## Core stance

`DIRECTION.md` sets the goal: the app is something the Director enjoys using,
beautiful, obvious at a glance, and written in plain words. A term the Director
has to look up is a defect.

- Plain and calm comes first. Show what matters now, including every reason
  work is waiting, and put diagnostics and implementation detail one step away.
- Each screen answers two questions at a glance: what is happening, and what
  is the Director's to do.
- Mediaforce is not a landing page, analytics dashboard, or conversational
  assistant.
- Keep regions stable so things are where the Director saw them last time.
- Every count maps to reachable rows through visible browsing, pagination,
  filtering, or complete scrolling. Search may narrow a list, but it is never
  the only route to counted objects.

## First-view hierarchy

- The primary media, queue, list, comparison, or decision surface owns the
  first viewport.
- Do not put hero blocks, slogans, welcome copy, oversized context headings, or
  decorative summaries before the work.
- Show one authoritative current state and one primary action. Keep secondary
  actions visibly subordinate.
- Keep actions beside the object and evidence they affect.
- Move provenance, diagnostics, uncommon rules, and implementation detail into
  progressive disclosure rather than competing with the ordinary decision.

## Library modes

- TV shows, Movies, and VR & 3D are three modes of one Library workstation, not three
  independently composed landing pages.
- Keep the mode navigation, metric summary, current-work summary, notices,
  toolbar, register, and selected-detail expansion in the same order and at the
  same offsets across all three modes.
- The Mac sidebar's Library choice and the window title identify the active
  library. Library itself combines them. Do not repeat the library choice as
  a second filter in Media.
- Use one compact storage summary and one compact current-work summary. Do not
  duplicate active rows as a card gallery or repeat one recommended row as a
  hero block.
- Let metrics and current work sit calmly on the workstation canvas. The
  register is the primary material surface; do not draw the component tree as a
  stack of bordered boxes.
- Make values lead and labels recede. Use the shared spacing and type scales for
  metrics, toolbar, rows, and selected detail instead of introducing local pixel
  rhythms.
- Keep search and equivalent filters on stable wide-screen tracks across modes.
  Majority states should use quiet text-and-dot treatment; reserve tinted pills,
  fills, and strong color for selection, recommendation, risk, blockers, and
  exceptional readiness.
- Build mixed-library counts and descriptions from the same items the screen displays. Use each item’s library type for its label, and exercise the view with a TV season, a movie, and a VR or 3D title when applicable.
- Share the shell and state-summary implementation. Keep media-specific row
  cells, policy controls, file membership, and selected-detail content
  specialized.
- Use one document scrollbar. Do not give the register or selected detail a
  fixed height or independently scrolling box.
- Keep the desktop register's column header visible during document scrolling;
  narrow rows remain self-contained instead of introducing a sticky header.
- Open at most one selected-detail expansion directly beneath its row. Preserve
  the row's scroll anchor, provide an explicit Collapse control, and route deep
  evidence to Studio rather than growing a second page inside the register.
- At constrained widths, preserve the same toolbar and row idiom. Selecting a
  row keeps the register stable; an explicit Inspect control opens its inline
  detail, and Close returns to the row without a page jump.

## Layout rules

- Prefer a persistent system bar or status bar for global machine state,
  throughput, warnings, and environment context.
- Use table-first or list-first layouts for operational queues, job state, and
  sortable comparisons.
- Keep the primary workspace stable across refreshes and interactions so users
  can build spatial memory.
- Center wide workstation content on the shared shell track so global chrome,
  summaries, toolbars, registers, and selected detail keep one vertical frame.
- Put detail panels, previews, and secondary actions next to the active queue
  or selection instead of hiding them behind decorative containers.
- Favor visible filtering, sorting, and status controls over collapsed or
  inferred state.
- Show list range, total, page movement, and active filters whenever the data
  set is larger than the visible rows.

## Visual rules

- Avoid hero whitespace and oversized marketing spacing.
- Use sharper edges and restrained radius; do not round every surface.
- Use color for status, warning, selection, and machine meaning first, not
  brand emphasis.
- Avoid soft gradients, glow-heavy treatments, and decorative accent washes.
- Keep typography functional and calm; use monospace only for technical values,
  paths, counters, and machine-readable metadata.
- Prefer contrast and hierarchy that help scanning over softness that makes the
  product look friendly but vague.

## User language

- Use ordinary media nouns and exact action verbs: movie, episode, season,
  original, sample, compress, checked file, replace, waiting, running, and
  stopped.
- Do not expose implementation terms such as artifact, manifest, promotion,
  prefix, lane, calibration, worker lease, scheduler, CRF, VMAF, ledger,
  cadence, shard, quality memory, or internal job IDs as interface language.
- Button text names the actual effect and scope. A queued action says it queues;
  an immediate action says it starts now; replacement says which file changes.
- Approval records the user's judgment about the sample. `DIRECTION.md`
  governs automatic admission under saved approvals. Compression, checking,
  and replacement remain distinct phases on screen; each finished production
  file is checked and published automatically under its current approval.
  Manual checking and publishing are explicit overrides. Deleting rollback
  copies always needs user approval.
- Put scope, consequence, and recovery or backup expectation beside each
  consequential action once. Do not repeat the same safety sentence throughout
  the screen.

## Copy budget

- Every visible sentence must communicate state, consequence, risk, blocker,
  recovery, or a genuinely non-obvious interaction.
- Remove text that restates a heading, label, button, or visible relationship.
- Prefer compact labels and values over explanatory paragraphs.
- Keep empty states compact and operational rather than turning them into
  onboarding essays.

## Interaction rules

- Keep important state visible and explicit: filters, active folder, queue
  scope, warnings, and pending work should be obvious without extra clicks.
- Distinguish hover, focus, selection, and disabled states clearly.
- Do not rely on subtle chroma changes alone for important state transitions.
- Keep actions close to the data they affect.
- Preserve user intent during hydration and migration work; the first explicit
  user action must win over delayed storage or background state replay.
- Keep familiar controls discoverable: fullscreen, playback, comparison layout,
  filtering, sorting, pagination, stop, retry, check, and replace.
- Fullscreen review is for viewing only. It may contain playback, moments,
  sound source, picture arrangement, scale, and exit controls, but not approval,
  queue, stop, retry, checking, replacement, or details actions.
- Keep every non-queueable plan directly above its request composer. It states
  `Nothing was queued.` and offers one recovery action: retry the exact saved
  request for assistant failure, edit an unclear request, or change a blocked
  request. Never show a start action for these states.

## Review decisions

- Let the original and sample evidence dominate the review viewport.
- In the sample player, show the compressed bytes for the selected clip. Mark the original
  size as approximate because it uses the original file’s average bitrate over the same seconds.
  Older clips without a recorded measurement show just the picture names.
- Place compact facts and the current decision after the evidence rather than
  before it.
- Keep ordinary review outcomes explicit: `Keep this version`, `Use less
  space`, and `Improve picture or sound`.
- Show `Allow a larger file` only inside the improve-quality path when the
  user intentionally changes that constraint.
- On narrow screens, keep both pictures reachable, preserve the One/Both
  control, and provide a non-mutating jump to the review decision.
- After a successful replacement, collapse the comparison into known completed
  facts: current file size, actual space saved, original-backup state, and the
  next safe destination.

Use the same plain name in every list, poster, card and file label. Show and announce the title once per item, with the season and episode, cut, extra or copy detail needed to tell it apart. Leave VR format tags out of the name. Offer the exact original filename on request.

## Design evidence

- Major user-surface changes begin with a short brief and a
  browser-viewable proposal.
- Proposals use real copy and include default, long-list, loading, error,
  blocked, running, completed, and narrow states rather than only a polished
  happy path.
- Evaluate proposals for workflow clarity, visual quality, plain language,
  state coverage, accessibility, implementation feasibility, and whether the
  Director would enjoy using them.
- Begin implementation only after the Director accepts a browser-viewable
  direction.

## Anti-slop rules

- No hero-first dashboard compositions for the main user surface.
- No card carousels or gallery-style presentations for operational queues.
- No decorative gradients or glow treatments on primary workflow surfaces.
- No single-accent neutral SaaS palette where most meaning depends on one brand
  color.
- No oversized empty states when useful state, counts, or recent activity can
  be shown instead.
- No hiding critical operational metadata that supports triage.
- No hidden row caps.
- No inspector state that points at an object the user cannot reach from the
  visible list mechanics.

## Review checklist

- Is this screen plain, calm, and obvious at a glance, rather than a startup
  dashboard or a crowded console?
- Can the Director say what this screen means and what is theirs to do,
  without looking up a term?
- Can a user scan the current state in a few seconds?
- Are the highest-value comparisons shown in tables or lists when that is the
  natural form of the data?
- Is color carrying operational meaning rather than decoration?
- Is the active workspace persistent and obvious?
- Do all displayed counts map to reachable rows?
- Can the user move through all counted media without using search?
- Does the next action explain why it is safe, blocked, or waiting?
- Does every visible sentence earn its place under the copy budget?
- Does fullscreen contain viewing controls only?
- Are approval, compression, checking, and replacement visibly distinct phases,
  with automatic per-file checking and replacement and manual actions shown as
  overrides?

## Process expectations

- For major UI resets, write or update a short design brief before coding.
- Validate in the running app and critique the rendered result against this
  guide, not just against the code.
- Reach the surface through ordinary navigation, and test functional behavior
  separately from visual quality.
- Test keyboard focus, long lists, blockers, failure
  recovery, important transitions, and destructive-action safety.
- Reject implementations that are technically correct but still ugly,
  exhausting, narratively verbose, or dependent on developer knowledge.
- If a proposal mostly changes vibes rather than making the screen clearer,
  calmer, or easier to trust, stop and rethink the model.
