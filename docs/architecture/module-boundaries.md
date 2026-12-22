# Module Boundaries

This document records the durable module boundaries after the structural
refactor pass that split oversized backend modules into stable package seams.

## Intent

- Keep thin compatibility surfaces at the top level where tests patch directly.
- Prefer adding new runtime logic under focused backend packages instead of
  re-bloating compatibility wrappers.

## Backend boundaries

The module lists below name each package's main owners; they are not
exhaustive. List a package directory before adding a module beside them.

### Keep thin at top level

- `mediaforce/advisor.py`
- `mediaforce/cli.py`
- `mediaforce/execution.py`
- `mediaforce/remote.py`
- `mediaforce/review.py`
- `mediaforce/state_cleanup.py`

These are the intentional top-level facades and entry surfaces that remain
after the package consolidation pass. Avoid growing them with new helper logic.

### `mediaforce/core/`

- `runtime_lock.py` owns the cross-process runtime lease and stable
  parent-directory guard for the server and bounded CLI work.
- `media_storage.py` shares file probes and file observations with facts
  readers. `tool_capabilities.py` owns cached FFmpeg capabilities.

- `config.py`
  - config loading, runtime settings, path resolution
- `db.py`
  - SQLite DB open helpers; the schema lives in `db_tables.py` and the Alembic
    migrations under `db_migration_scripts/`
- `models.py`
  - small shared dataclasses such as `ProbeSummary`
- `type_defs.py`
  - JSON-oriented type aliases
- `utils.py`
  - generic utility helpers such as timestamps and file fingerprints
- `evidence.py`
  - stable versioned evidence envelopes and source/policy/tool staleness checks
- `binaries.py`
  - ffmpeg/ffprobe binary discovery
- `process_control.py`
  - managed subprocess cancellation, absolute deadlines, containment status,
    and command helpers
- `_process_deadline.py`
  - private per-command supervisor that keeps ownership until every observed
    descendant exits
  - reads native exit evidence at each signal phase's deadline, including after
    a controller pause; an empty tree succeeds only with intact ownership and
    successful signaling, without extending the cleanup grace periods
  - Linux uses a scoped child subreaper plus pidfds; procfs disappearance is an
    exit race only when the pinned pidfd independently proves exit
  - macOS uses Darwin unique parent identities plus audit-token signaling; a
    uniquely live process that cannot provide a signal token remains live and
    makes cleanup unprovable rather than being classified as exited. Signal-token
    pinning tolerates bounded short-lived task-port churn before failing closed;
    each discovery or signaling pass shares one retry deadline across all
    observed identities so process fan-out cannot multiply the wait per PID
  - each supervisor receives the read side of a parent-liveness pipe whose write
    side exists only in the Mediaforce parent; parent exit therefore produces
    EOF even when the target forks or detaches, and a surviving supervisor must
    terminate and reap its entire observed tree before exiting
  - the target closes the liveness descriptor before `exec`, so target
    descendants cannot delay parent-death detection
  - if the supervisor or containment status is lost before a complete/expired
    proof, the parent immediately performs best-effort private-process-group
    cleanup, then discards the bare numeric process-group ID and permanently
    poisons the managed controller; reset and reuse fail closed, future calls
    cannot signal an unrelated group after PGID reuse, and cancellation,
    deadline, or command success cannot replace the primary
    containment-enforcement error
  - ordinary target-exit waits make one final liveness observation after their
    deadline, so a controller pause cannot turn an exited target into a cleanup
    failure or an unnecessary KILL escalation. A surviving target still fails
    after the existing bounded TERM/KILL phases
  - arbitrary supervisor `SIGKILL` remains a deliberate residual-risk boundary:
    a descendant that already created a new session can outlive the private
    process group because the supervisor's pidfds or Darwin identity tokens die
    with it. Without a kernel-owned job container established before launch,
    the parent cannot safely rediscover ownership after reparenting and PID
    reuse, so Mediaforce reports cleanup as unproven instead of claiming it
  - Darwin `EVFILT_PROC` fork notifications are aggregated, and the local SDK
    documents kernel child tracking (`NOTE_TRACK`) as unsupported since macOS
    10.5. Every fork event therefore triggers global identity reconciliation
    and permanently marks ownership unproven. Compatibility consequence: a
    managed command that forks cannot report successful completion on macOS;
    unproven cleanup remains the primary enforcement failure even when a
    deadline or cancellation also occurred
  - strict `run_command` behavior is unchanged: arbitrary Darwin forks still
    make successful containment unprovable
  - `run_trusted_local_orchestrator_command` is a separate, fail-closed API
    restricted to local `ab-av1` commands. On macOS it allows normal child forks
    only while every observed descendant remains in the supervisor's private
    session and process group. The supervisor enumerates that group directly,
    retains unique Darwin process identities, and immediately terminates the
    tracked tree if a descendant changes process group or session. Cancellation,
    absolute deadlines, parent-liveness cleanup, and unavailable-status poisoning
    use the same managed-process protocol as strict commands. This trusted path
    is an explicit orchestrator contract, not a sandbox for arbitrary programs
  - quality commands targeting the controller Mac, including explicit self-SSH
    hosts, execute locally. `ab-av1` uses trusted orchestrator containment while
    direct FFmpeg capability probes keep strict containment. This avoids macOS
    SSH login-session TCC denial for mounted media without weakening remote SSH
    routing for other hosts. Self-SSH quality scratch continues to use the user
    runtime temp area instead of mounted staging
  - containment fails closed before command success when required host
    primitives or descendant ownership proof are unavailable; it never falls
    back to same-user process scans or signals. Unavailable containment statuses
    carry bounded diagnostic reasons while retaining compatibility with legacy
    bare unavailable statuses, and cleanup failures preserve the first concrete
    signaling or identity-pin failure when one is available

Guidance:

- Keep generic cross-cutting helpers under `mediaforce/core/` instead of
  reintroducing standalone root modules.

### `mediaforce/web/`

- `app.py` starts the local HTTP server, wires the engine into requests and
  its startup and shutdown hooks, and serves review media.
- `routes/` defines the Mac app's facts, change stream, actions, posters and
  settings, alongside the local deployment and operator routes.
- `runtime/` assembles summary, library, work and computer facts, shapes the
  read-only deployment response, and serves player segments.

The Mac reads versioned facts and follows the change stream. The release
controller reads `/api/dashboard` for the pause state, running encode count,
sample drain estimates and scan status, and `/api/release/work` for independent
work and server identity. The development smoke check still reads the
dashboard and host status. The operator child-recovery preview and apply both
retain their controller checks.

### `mediaforce/ops/`

- `engine_actions.py` owns queue admission, background sample preparation,
  automatic publication and the recovery actions both workers and routes use.
- `engine_runtime.py` assembles the queue workers, host coordinators and
  scan services, including process registration, startup and shutdown.
- `settings_runtime.py` validates and persists the controller's settings.
- `release_work.py` reads independent release work evidence.
- `operator_work.py`, `worker_leadership.py` and `worker_supervision.py`
  run and supervise bounded workers.

- `job_runtime.py`
  - new scan sidecars persist an explicit `scan_id` identical to the
    `scan_runs` primary key; startup reconciliation resolves that exact ID
    before any fallback, while legacy sidecars without an ID may use
    scope/time only to inherit a conservative non-success result,
  - workers revalidate sidecar ownership under the process-wide state lock
    before startup and every terminal save, so an older worker cannot overwrite
    a newer scan's sidecar; dead database rows are committed terminal before
    sidecar repair, so they remain terminalized even when sidecar persistence
    fails or the sidecar belongs to another scan,
    restores a completed database result over a stale active sidecar, and lets
    a matching or later database failure override contradictory legacy
    sidecar state

- `login_item.py`
  - generated macOS `mediaforce-web` LaunchAgent plist
  - idempotent install, enable, disable, status, log, and uninstall operations
  - durable local service logs without media-mount ownership

### `mediaforce/hosts/`

- `host_runtime.py` and `host_status.py` coordinate readiness, lifecycle and
  the controller's host status cache.
- `host_recovery.py`, `controller_storage_recovery.py` and `recovery_alerts.py`
  reconcile host and storage failures and record their current reasons.

- `work_window.py`
  - controller-side heavy-work admission using the same schedule evaluator as
    encode computers, independently of remote computer availability
- `transport.py`
  - SSH command execution, SCP/rsync helpers, shell/path helpers
  - remote work that wakes a computer also keeps it awake while it runs: on a
    Mac, `caffeinate -i -w` watches the shell running the work and ends with
    it, however it ends; elsewhere nothing changes, and probes that do not wake
    a computer do not keep it awake. A Mac that answers from dark wake (display
    and most cooling off; it sleeps again under load) is first brought to full
    wake by declaring brief user activity, then its display is put straight
    back to sleep only when its input idle time proves nobody touched it
    during the request (`caffeinate -u` does not reset that idle time, proven
    on the M2 MBP). Input in the few milliseconds between the last idle
    reading and display sleep is not seen. No power setting is ever changed. The
    direct SSH encode commands in `encoding/runner.py`, the staged keeper and
    the long Homebrew setup scripts in `setup_runtime.py` use the same wrapper
  - a link that drops mid-work reads the Mac's power log; only a dark-wake
    sleep during that run retries without cooling the computer down, still
    within the attempt cap. Any uncertain end of a quality run (a dropped or
    killed connection, an unexplained exit 255, a Stop) is stopped through its
    scoped containment before its work folder is removed, or the folder is
    kept and the file held as unconfirmed with that folder saved as its scope.
    An owner's Stop stays a Stop and holds the file; any other interruption
    waits for the queue's recheck to prove the run ended before retrying.
    The Mac app's Stop on one running file
    (`POST /api/encode-queue/running/{job_id}/stop`, this Mac only) names the
    run it saw by its start time and, holding the database write lock, cancels
    that run's own process controller with `StartOverCancelledError`; nothing
    else stops and the pause state is untouched. A later run of the file is
    refused as `started_again`, and a file whose finished output is already
    saved as `finishing`. Saving the finished output checks for that Stop under
    the same lock before it commits, so a Stop either wins before the save or
    is refused after it. The worker takes the owner's
    Stop path, then gives the attempt back and puts the file in retry backoff,
    whose cleanup removes its unfinished file before it is queued again. When
    the run is not shown ended, the file is held like any owner's Stop and the
    same recheck sends it back to waiting once its computer shows the run
    ended. Sample runs are not covered: they are not shown as running files
  - staged scratch folders (`encoding/staged_host.py`) follow the same rule
    in all three cleanups: the controller, the keeper's exit and the sweep
    remove a folder only once that scoped stop proves its writer ended; an
    unproven scratch folder is saved as the hold's scope, and the same
    recheck releases the file once its computer shows the writer ended
- `status_helpers.py` and `status_runtime.py`
  - host probe scripts, capability checks, and status parsing
  - successful status probes remain distinct from full encode readiness, so a
    reachable host with recoverable storage is not reported as unreachable
  - a Mac's check reports dark wake; work readiness brings it to full wake
    before giving it work and waits when it cannot
- `wake_helpers.py` and `wake_runtime.py`
  - wake-on-LAN, MAC learning, and wake waits
- `mount_runtime.py`
  - controller SMB mount parsing and password-free learned mapping persistence
  - one Finder mount script shared by local and SSH transports
  - bounded transient LaunchAgent execution, cleanup, and locking
  - at most one Finder request per share, left running while Finder waits
  - failure messages grouped only by what the helper and Finder reported,
    without credential access
- `setup_runtime.py`
  - prepare/reset trust/bootstrap flows
- `types.py`
  - host datatypes and constants
- `config.py`
  - host settings normalization: media access, capabilities, priority
- `controller_mount.py`
  - controller-side SMB mount checks

`mediaforce.remote` remains the stable compatibility wrapper surface for direct
test patch targets.

### `mediaforce/encoding/`

- `encode_runtime.py`, `encode_scheduler.py` and `queue_actions.py`
  own queue transitions, dispatch, scheduling and stop requests.
- `folder_actions.py` prepares production runs and coordinates checks and
  publication. `automatic_publish.py` applies the same file safety checks to
  background publication.
- `child_recovery.py`, `put_back_actions.py`, `redo_actions.py`,
  `size_exception.py`, `size_held.py` and `size_search_retry.py` own
  file-specific recovery actions.
- `archive_cleanup.py` and `completed_runtime.py` own rollback cleanup and
  durable completion facts.

- `file_encode_outcomes.py`
  - automatic admission and episode pages share each file's newest outcome,
    using saved item IDs with legacy path fallback and strict file selection
  - retained writer holds remain separate from current work, so an older
    attempt cannot hide a running file or its newer size question; every
    unresolved reason appears in the existing file waiting box
  - unknown held membership covers its whole saved scope on the page as well
    as in admission; progress is a display hint only for work with no hold
  - unknown completed membership cannot clear a question, and historical
    progress and computer data is decoded only after membership can match
  - a checked copy or settled keep choice supersedes its own run's ordinary
    explanation; independent writer custody remains an additional reason

- `encode_queue.py`
  - encode queue state, job persistence, and summaries
- `plain_failure.py`
  - one plain sentence for a stored error, waiting reason or failure kind,
    with the raw text kept for Details; screens use it instead of wording
    errors themselves
- `duration_estimate.py`
  - conservative host-specific search-plus-encode admission estimates from
    recent successful runs
- `ffmpeg.py`
  - ffmpeg capability and hwaccel helpers
- `quality.py`
  - quality-search and sample-encode helpers
- `quality_search.py`
  - quality-search orchestration and target-size sample search handoff
- `commands.py`
  - ffmpeg argument and preset construction
- `streams.py`
  - immutable production audio, subtitle, and attachment selection plan
  - copy/transcode/drop decisions consumed by command construction and budgeting
- `cadence.py`
  - measured cadence classification, evidence identity, transform gates, and
    the allow-listed cadence filter compiler
- `fingerprint.py`
  - bounded visual/audio complexity measurement, versioned media fingerprint
    evidence, advisory confidence gates, and safe source-scoped decisions
- `helpers.py`
  - mounted/stream source and staging resolution
- `progress.py`
  - ffmpeg progress parsing and callback shaping
- `runner.py`
  - local vs remote execution entry points
- `staging.py`
  - validation, promotion, staging cleanup helpers
- `source_publication.py`
  - durable version-specific publish moves, rollback reconciliation and archive-location history
- `manifest.py`
  - encode-one and encode-many orchestration
  - final output size verification and bounded measured retry logging for
    ledger-backed production encodes

Guidance:

- Production commands consume the stream plan embedded in the persisted stream
  budget ledger. Do not independently reselect streams or reconstruct codec and
  bitrate decisions in sample, queue, API, or production code.

`mediaforce.execution` remains the stable compatibility wrapper surface.

### `mediaforce/library/`

- `folder_cards.py`, `item_facts.py` and `media_identity.py` provide
  shared title, season and file facts.
- `decision_evidence.py`, `ambiguous_motion.py` and `replace_original.py`
  govern the actions for motion checks and damaged originals.

- `motion_keep.py`
  - the owner's `Keep original` choice for files held for their motion
    pattern and its undo, per file and bound to the source fingerprint;
    `library/motion_holds` reads it, so queueing, checks, the held-files
    sweep and the pages all treat a kept file as settled
  - the shared reads live in `library/motion_keep_state`, which the scanner,
    evidence queue, encode dispatch and publishing also use; keeping is
    refused while the file has encode work or an unpublished copy

- `page_state.py`
  - the one `page_state` a folder page and its library card lead with: a
    state key, tone, recovery kind, primary action, failure kind and the job
    or saved sample that decided it, in the native sample/item facts and
    each TV folder card
  - decided from database rows and saved samples, never from the hour-long
    sample notice: the workflow state's wider-run rules for encode work, the
    page's own newest sample job and saved sample (never an overlapping
    episode's or show's), and `production_approval` for whether an approval
    governs
  - under a current approval, a scope where neither queueing, an override of
    its lifecycle hold, nor a show's older-seasons action would take a file or
    start a motion-pattern check, and some file is held for its motion
    pattern, is `motion_held`, never `ready_to_make`: quiet when no one can
    change the outcome, attention with `decide_motion` when the show's
    encode-as-is decision could accept a held file
  - pages, library cards, episode lists, the movie and Other libraries and
    the lifecycle counts read the queue's motion-pattern split from
    `library/motion_holds.read_motion_holds`, the read-only form of the gate
    `cadence_queue_partition` applies when queueing; it covers every media
    domain and protected files too, since an override lifts a lifecycle hold
    but never the motion-pattern gate
  - a queue action that queues no file but starts motion-pattern checks
    succeeds (`motion_checks_started`): each checked file is held to join
    production once its check passes; files production refuses under the
    approval anyway (a missed final size, a nearer approval) get no check
    and no hold, and are listed with their own reasons
  - the read-only projection reads each item's whole stored evidence row,
    so a source or policy changed since measuring needs a check on the page
    exactly as it does in the synchronized queue

- `planner.py`
  - item recommendation and manifest-item shaping
- `probe.py`
  - inventory-only ffprobe inspection and audio, subtitle, attachment track summaries
  - explicitly invoked per-kind cadence and fingerprint analysis for the worker
- `scanner.py`
  - library inventory orchestration and catalog updates
  - all inventory rows preserve canonical evidence without launching deep analysis
  - managed web scans cooperatively honor cancellation across enumeration,
    database progress, and ffprobe; web shutdown waits only for a bounded grace
    period before forcing process exit while the runtime lease is still held,
    because Python cannot kill a thread blocked inside filesystem calls on an
    unavailable media mount
- `item_presence.py`
  - whether a catalog file is on disk (`missing_since`), kept apart from its
    workflow `status`; readers exclude missing files through it
- `evidence_state.py`
  - rebuildable per-item/per-kind projection of canonical cadence and
    fingerprint JSON
  - compact freshness reasons, source/analyzer/policy identities, retry timing,
    and media-free status/count queries
- `evidence_queue.py`
  - explicit scoped batch state, atomic single-concurrency claims, pause/cancel,
    lease recovery, retry readiness, and aggregate status
- `evidence_worker.py`
  - foreground bounded execution, heartbeat-managed subprocess cancellation,
    policy-only reclassification, retry backoff, and source-safe canonical commits
- `source_evidence.py` and `source_evidence_backfill.py`
  - independent source generations, output versions and immutable measurements
  - typed original-trait reads and advisory historical-plan recovery, separate from current-input evidence
- `content_kinds.py`
  - kinds of content: TV seasons and movie titles (feature files only) grouped as cartoon by genres, else live action
    once an original is measured, and the read-only report
- `media_scopes.py`
  - canonical user grouping for TV, movie, and generic media roots
  - exact-item versus descendant matching, SQL-safe boundaries, and API scope payloads
- `library_settings.py`
  - ordered typed-root schema, legacy inference, safe availability defaults,
    type-specific policies, and profile registries
- `other_profiles.py`
  - generic Other profile probe requirements, canonical scope boundaries, and
    bounded folder/catalog limits
- `other_library.py`
  - Other folder/file grouping, Library payloads, exact scope membership, and
    processing confirmation guards; action callers consume membership tokens
    rather than minting replacements
- `staged_integrity.py`
  - typed, bounded, read-only staged-output reconciliation for durable artifact
    rows and configured staging roots; owns integrity dispositions, compact
    summaries, bounded detail records, and safe next-action contracts
- `staged_validation.py`
  - recorded check outcomes shared by integrity, workflow summaries, Episodes,
    and file-size decisions without importing their orchestration layers
- `folder_profiles.py`
  - folder inspection and suggested override shaping
- `run_manifests.py`
  - candidate selection and run-manifest creation
- `representatives.py`
  - deterministic representative selection, measured content coverage,
    rationale, and safe public payload shaping

Guidance:

- Keep scan, probe, planning, and manifest orchestration logic under
  `mediaforce/library/` instead of spreading it back across the top-level
  package.
- Resolve user paths through `MediaScope` before selecting items, loading
  staged artifacts, or comparing queue jobs. File scopes match one exact
  `rel_path`; folder scopes match case-sensitive, `/`-bounded descendants.
- TV item grouping remains series/season oriented, while an explicitly
  requested nested TV path retains its own bounded folder scope instead of
  widening to the season.

### `mediaforce/tuning/`

- `calibration_runtime.py` runs calibration, including pending-review
  reconciliation. `folder_state.py` owns saved sample, review and proposal
  state. `folder_tuning_helpers.py` and `folder_tuning_advice.py` supply the
  deterministic decisions that use it.

- `kind_approvals.py`
  - one approval per kind of content (live action or cartoons), copied from a
    current folder approval with a size per 45 minutes, its 4K choice (`POST /api/app/kinds/{kind}/picture`), and the
    calibration loader that lets the approval resolver find it; a darker or
    bright live action approval saved before #1385 is carried over to live
    action once at startup, darker first
  - the background choice of the next waiting season or movie title a
    current folder, show, or kind approval covers, from libraries set to
    compress, largest first. An empty queue can start a run. While files are
    in progress, the planner adds work for computers with open slots after
    accounting for queued files from libraries they can compress. It rechecks
    capacity, pause, update holds and overlapping runs in the queueing transaction. Each
    file follows its newest runnable-job outcome across scopes, using saved
    manifest IDs and indexes, with paths for legacy manifests. A question or
    Stop holds that file while its siblings continue. A newer completion
    settles only that file's older question; retained writer custody still
    waits for its own bound reconciliation. Cleanup keeps the saved file
    membership while a referenced job remains unfinished. Unknown membership holds
    the overlapping scope. Only eligible IDs join a new run, leaving prior
    question and custody records intact; admission rechecks those IDs inside
    its transaction. Finished staged files follow their existing workflow
    lane instead of being remade. Selection does not repeat a season already
    tried under the same approval with the same waiting files; attempts are
    kept beside the kind approvals, and a refused season is retried after
    six hours
  - the Mac app's kind facts (`GET /api/app/facts/kinds`): what each kind covers,
    by show with the show's biggest season where its sample would be made,
    its approval, the shows already approved on a season of the kind with
    an episode to compare, the season whose sample is being made or waits
    to be watched or needs making again, and the seasons no kind covers;
    the look pages check for one verified measured original per season, while
    the diagnostic report counts every measured original. The Mac shows the
    selected look while its titles are loading.
    Approving extends a folder's own current
    approval (`POST /api/app/kinds/{kind}/approve`), and stopping removes it

- `samples.py`
  - the Mac app's sample facts (`/api/app/facts/sample/...`) and actions
    (`/api/app/samples/...`): a
    sample is made at the season's chosen size, else its first offered
    size, with its chosen balance of size and detail, else the balanced one;
    every size keeps the season's picture height, a season whose sample
    episode is taller than the library's tallest picture offers keeping 4K
    or bringing it down, and a saved request that can no longer run is
    asked for anew
  - the background choice of samples that need making again: a sample
    whose comparison clips are gone or that failed is made again by itself
    at the season's size goal, until three samples in a row have failed,
    each season read again just before its sample is made; a
    sample the owner stopped, or whose size goal can't be reached, waits on
    the owner
  - settings that hold no size offer sizes around the per-episode size the
    owner asked for (`tuning/size_goals.py`), so a sample is never left
    without one

- `production_approval.py`
  - resolves folder approvals and [replacement files](../development/developer-guide.md#looks-and-samples) for every production caller. A
    current look covers an unapproved season or movie sample that finished
    before approval or before the title was sorted into the look. A newer
    sample and a saved sample at another scope keep their review.
    Under a kind's approval, 4K comes down to the library's tallest picture
    unless the Director chose to keep it, which changes the approval's
    contract
  - a production action runs under the nearest saved sample at or above its
    scope, approved or not, as the folder page shows it: a season following
    its show queues under the show's approval, and a sample still awaiting
    review keeps blocking; a run records that approval's contract and the
    folder it was saved at; queueing leaves out each file a nearer approval
    with a different contract governs, and refuses an approval too old to
    record a contract
  - automatic publishing, manual publishing and the folder page accept a file
    only while its governing approval is current and has the contract its
    run recorded
  - the owner's sound choice and planning (series lifecycle) stay outside
    what a sample approves: approving and queueing apply the owner's
    current ones over the sample's snapshot and keep the folder's planning

- `calibration_jobs.py`
  - calibration job persistence and queue helpers
- `size_goals.py`
  - canonical decimal-byte target intent and per-item runtime resolution
- `compression_intent.py`
  - versioned compression strategy identity, typed evidence references,
    deterministic size-change authorization, and acceptable-candidate ordering
- `stream_budget.py`
  - versioned deterministic whole-item budget and feasibility ledger
  - non-video estimates, provenance, uncertainty, source-relative video caps,
    and the remaining video bytes/bitrate for the persisted production plan
- `target_size_search.py`
  - deterministic target-size candidate search, typed search traces, final
    output verification, and bounded retry candidate selection
- `tuning_memory.py`
  - learned-memory session recording and artifact promotion helpers
- `quality_risk.py`
  - versioned quality-risk `facts`/`gates`/`interpretation`/`operator_decision`
    contract
  - allow-listed transform compilation checks, typed risk shaping, and
    evidence-bound review-record precedence
- `content_intent_observations.py`
  - append-only approved/rejected content-by-intent size boundaries,
    correction-safe persistence, compatibility identities, and deterministic
    local item/folder/content-class/`operator` replay
- `content_intent_backfill.py`
  - rebuilds dropped approval boundaries from saved approval files through the
    live builder, with counted skip reasons and no invented measurements
- `av1_cold_start.py`
  - request/runtime compatibility, compatible local content-intent replay,
    bounded passive CRF prediction, narrow-to-broad scope eligibility,
    confidence, provenance, and no-recommendation behavior
- `target_defaults.py`
  - read-only total-byte target proposals from current visual boundaries,
    normalized duration, independent-source thresholds, conflict/dispersion
    gates, and user-visible evidence and fallback reporting
  - no CRF posterior input, settings writes, or production target authority
- `target_default_context.py`
  - fail-closed current source, calibration, intent, policy and stream-ledger
    binding for exact-item production lineage
- `production_lineage.py`
  - exact-item approved-boundary capsules, actual source/toolchain capture,
    and post-repair validation identity for advisory production evidence
- `production_outcomes.py`
  - transaction-owned append-only promotion receipts and read-only eligibility
    rechecks, without target adoption or historical promotion backfill
- `quality_memory.py`
  - validated historical encode outcomes and command-derived search signatures
- `quality_observations.py`
  - append-only structured search observations, bounded candidate traces,
    native-versus-backfill authority, corrections, and historical backfill
- `quality_shadow.py`
  - passive first-CRF recommendations, historical trace rejection, measured
    shadow comparisons, derived reporting-only analysis families, and
    deduplicated aggregate readiness metrics
- `quality_warm_start.py`
  - passive cohort qualification, exact-policy evidence gating, configured-bound
    CRF normalization, stable future-arm assignment, and passive benchmarks

Guidance:

- Keep calibration queue state, canonical size contracts, deterministic budget
  arithmetic, target-size candidate search, and learned-memory helpers under
  `mediaforce/tuning/`.
- Keep compression direction and contrary-movement authorization under
  `mediaforce/tuning/compression_intent.py`; routes, recovery, prompts, and the
  Mac app consume its typed snapshots and decisions rather than deriving
  authority independently.
- Keep quality-risk facts, deterministic gates, typed risk normalization, and
  current review authority under `mediaforce/tuning/quality_risk.py` instead of
  re-deriving them independently in routes, prompts, or the Mac app.
- Keep content-by-intent boundary identity, eligibility, append-only correction,
  and replay under `mediaforce/tuning/content_intent_observations.py`. Runtime
  review actions may emit explicit events, but they must not independently
  infer compatibility, relabel history, or mutate derived personalization.
- Keep AV1 first-probe request validation, compatible local content-intent
  replay, prediction, and fallback behavior under
  `mediaforce/tuning/av1_cold_start.py`. The module has no shipped prior bundle
  or public evidence state machine; local replay remains read-only and ordinary
  calibration records its recommendation without injecting it into search.
- Keep install-safe package defaults under `mediaforce/package_defaults/`.
  User config, folder overrides, and machine-local paths remain under root
  `config/` and never become package data.
- Keep quality-memory retrieval read-only and under
  `mediaforce/tuning/quality_memory.py`; keep passive persistence under
  `mediaforce/tuning/quality_observations.py`; keep passive recommendation and
  evaluation and derived reporting identity under `mediaforce/tuning/quality_shadow.py`;
  keep passive qualification and future-study assignment under
  `mediaforce/tuning/quality_warm_start.py`; keep read-only
  acceptance aggregation under `mediaforce/tuning/quality_acceptance.py`.
  Persisted observations, shadow inference, active qualification, acceptance
  reporting, and search execution remain separate explicit phases.
- The stream budget ledger is the only non-video arithmetic authority. Search,
  manifests, queued jobs, production, and API payloads may project compatibility
  fields from it, but must not add audio, subtitle, attachment, or container
  overhead independently.
- Target-size search consumes an already validated stream budget ledger and
  already resolved transform plan. It may choose only CRF candidates inside the
  approved policy range; cadence, cleanup, stream selection, quality floors, and
  size caps remain upstream user or ledger decisions.

### `mediaforce/reviewing/`

- `clips.py`
  - encoded preview, source review, compare orchestration, and remote artifact copies
- `renderers.py`
  - local and remote ffmpeg commands for browser-ready review media
- `assets.py`
  - contact sheets, timeline strips, spectrograms, and audio-review outputs
- `helpers.py`
  - review timestamp and measured review-moment recommendation
- `artifact_identity.py`
  - exact SHA-256 identity for the source and encoded clips bound to an
    user review decision

`mediaforce.review` remains the stable compatibility wrapper surface.

### `mediaforce/advising/`

- `folder_ai_tuning.py` runs the folder advisor against its saved evidence
  and constraints. `folder_tuning_runtime.py` constructs its review pack
  and tool inputs.

- `policy.py`
  - structured schemas, policy normalization, and deterministic budget checks
- `prompts.py`
  - sanitized seed, tune, artifact-critique, and note-parse prompt assembly
- `privacy.py`
  - prompt minimization, path/PII redaction, and safe evidence references
- `routing.py`
  - typed task routes, defaults, config resolution, and optional model pricing
- `runtime.py`
  - isolated Codex execution, JSONL validation, and bounded fallback
- `telemetry.py`
  - bounded privacy-safe attempt telemetry and optional cost calculation
- `evals.py`
  - media-safe synthetic evaluation corpus, scorer, and CLI

`mediaforce.advisor` remains the stable compatibility wrapper surface.

Guidance:

- Keep model identifiers and fallback order in routing configuration, not in
  prompts or web handlers.
- Keep deterministic measurements, constraints, quality-risk gates, and current
  user authority outside the model boundary.
- Do not retain prompts, model output, user-note text, review media, or
  machine-local paths in advisor telemetry.

### `mediaforce/cli.py`

`mediaforce/cli.py` is still a single file. Split it into a package only if it
keeps growing materially.

## Extraction heuristics

Consider extracting a file when any of these is true:

- it is over roughly 800 lines and still growing
- it mixes transport, policy, and presentation concerns
- it owns multiple caches, executors, globals, and public handlers together
- it cannot be typed or tested locally without importing half the app
- unrelated features frequently touch the same file

## Validation gates for future structural changes

- `uv run --with pytest pytest tests/test_encode_queue_recovery.py \
tests/test_tuning_runtime.py tests/test_scanner_runtime.py`
- `uv run --with ruff ruff check <touched files>`
- `bash scripts/build-mac-app.sh test` when route payloads the Mac app reads change

### Development server launcher

`mediaforce/ops/dev_processes.py` owns dev-server startup, control sockets,
component locks and private process-group completion. `scripts/mediaforce-dev.sh`
loads `.env` and calls it with the checkout's prepared interpreter. A watchdog
retains the server leader until its group is empty and watches the launcher
connection for EOF. On Linux it adopts orphaned descendants as a child subreaper;
on macOS launchd reaps them. Development lifecycle behavior and the migration
from older foreground/login-item launches are documented in README's Local server
development section. Production workers continue through `process_control.py`
and `_process_deadline.py`; they do not use the development launcher.
