# Mac app main window facts

`GET /api/app/summary` and the topics under `GET /api/app/facts/{topic}`
supply shared facts and stable codes. The app turns codes into words.
`GET /api/app/main-window` serves savings totals, history and backup totals to Space Saved.
Folder names (`show`, `season_folder`) are data, not wording.
The older endpoints the removed web pages read are still served; some are still used by the app, the CLI or the deploy.

The read is pure: database rows, the computers' cached check results, the
controller storage record and the saved sample state the library cards already
read from the local review cache. It reads no shared media storage, so it
still answers when that storage is gone, and it starts no work.

The window reads season counts, holds and decisions together. It leaves projected
savings and review badges to the detailed TV page. Season approval checks share
one classification of the TV seasons, including seasons with only AV1 files. The
engine builds the report once per changed input. The summary, Library and kinds
reuse that report.

If a refresh times out, the Mac app says Mediaforce is taking longer to answer
and keeps the last facts and their timestamp until a refresh succeeds.

## Sections

- `work`: `state` is `running`, `idle`, `paused` (the owner paused the queue)
  or `stopped`. `stop_reasons` say why work cannot start, even while paused:
  `storage_unavailable` (the same rule that admits encode work) and
  `no_computer_ready` (work is waiting and no computer can take it).
  `running_count` and `waiting_count` count encode jobs. `storage` lists each
  required mount with its recovery `status` and last `failure` code.
  `paused_check_seasons` names each season or title with files waiting in the
  active evidence batch while it is paused and not asked to cancel; failed and
  cancelled checks are never listed. It is separate from encode `state`,
  `paused_by_owner`, and `stop_reasons`.
  `seasons_needing_you` carries non-sample season decisions for the badge and
  notifications, using the TV season facts below; sample decisions remain under
  `samples.waiting_on_you` so they count once. `files_needing_you` names each
  waiting movie or Other file by its exact path. The window uses the same file
  progress and motion choices as the item page. The Mac reads each title or folder once
  and selects the waiting file's answers and counts it once in Needs you and the Dock badge.
  A shared wait for storage, the controller's schedule, or a library setting
  stays on the item page without adding a question for every affected file.
  A file with its own size blocker or unresolved hold still appears.
  A replacement already listed in `replacement_problems` keeps its own row.
  `titles_needing_you` adds Movies and Other decisions from the same catalog states
  those library pages use. A title with only extras or uncertain files opens the
  exact file the Director chooses. A motion hold asks only when a file can be
  compressed as it is. File and sample decisions already listed count once.
  TV samples Mediaforce will remake automatically appear as waiting for that remake.
  The native catalogs check proposed destination names against catalogued files.
  The item and publish preflight also check the destination on disk.
- `library`: per kind (`tv`, `movies`, `other`), counts of present files and
  `total_bytes`, plus `original_bytes`, the size still in original form.
- `space_saved`: bytes saved by replaced files, the replaced file and episode
  counts, and `season_count`, the number of finished seasons with at least one
  replaced file.
- `recently_finished_seasons`: finished seasons, newest first. A season is
  finished when every present file is replaced or kept original, including a
  season kept entirely original, which saved nothing; its `finished_at` is its
  last replacement or keep decision.
- `recently_finished`: the Library shelf combines finished TV seasons with
  individually replaced or kept movie and VR & 3D files, newest first.
  Selecting a file opens that exact file. Older Mac clients still read
  `recently_finished_seasons`. Keep that field while those clients are supported.
- `biggest_not_started`: ranks the ten largest TV shows and movies by the total
  size of their present files. Each title has a file Mediaforce can compress
  and no history of a full production encode. A queued job or an approved
  sample leaves the title on the list. VR & 3D and browse-only libraries
  stay off it. `waiting_sample_prefix` opens the
  sample that needs review.
- `samples.waiting_on_you` in the summary has page state `ready_to_compare` or
  `needs_help` for a sample. The Library topic supplies `approved_not_started`
  (`ready_to_make`). `state`,
  `action` and `failure` are the folder page's own codes, from
  `mediaforce/web/runtime/page_state.py`. Their
  waiting-list membership is selected from the season's canonical `needs_you`
  fact. Movie and VR & 3D files and folders with a recorded sample use the
  same page states. The read checks those scopes only while present files
  still have work left. Samples handled under a kind go to its group in Needs you.
- `computers`: each computer's `state`, from the same rows as the computers
  page: `ready`, `busy`, `finishing_file` (a running file without a close deadline
  or an explicit bypass), `schedule_disabled`, `outside_schedule` (with `schedule_opens_at`),
  `cooling_down` (with `cooldown_until`), `not_encoding`, `checking`,
  `storage_unreachable`, `not_ready`, or the kind of failed check
  (`password_needed`, `unreachable`, `remote_login_off`, `identity_changed`,
  `new_name`, `not_found`, `no_address`, `python_missing`,
  `unreadable_reply`, `check_failed`). Its `needs_you` fact is shared by the
  Library, Settings, notifications and badge. Automatic cooldown and retries
  do not require the Director.
- `events` and `last_change`: recent encode, check and replace events, newest
  first, using their event types as codes.
- `original_backups`: originals moved aside on replacement and not yet
  removed, by count and original size.
- `kept_original`: `kept` lists seasons with present files the owner kept
  original for their current source, by motion reason (`motion_mixed`, `motion_partly_interlaced`,
  `motion_unclear`). `held` lists seasons waiting for a reason that lifts on
  its own (`current_season`, `recent_acquisition`, and so on) or for a motion
  decision (`motion_pattern`).

## Show posters

Needs you gives each waiting row a show's poster, or a stack of three for a group of shows, from the same cached posters as Media.

`GET /api/app/posters/{show_prefix}`, for example `/api/app/posters/tv/Futurama`,
returns the show's poster image, or `404` with `{"poster": "none"}` when
Mediaforce has no poster for it. The app then shows the show's name instead.

Posters come from Mediaforce's own TMDB metadata. The metadata sync keeps each
series' TMDB poster path, using the series id and token it already uses for
status, and downloads the image once from TMDB's public image host, without
the token, into `state.poster_dir`
(`~/Library/Caches/mediaforce/posters` by default). The GET only reads that
cache. A failed download is retried on the next sync.

## One season's sample

Every sample button in the main window opens the season's sample page in the
app. `GET /api/app/samples/{prefix}` gives its facts, read from the same
payloads as the season web page: the page state codes, the playable
`moments` (each with the `original` and `sample` clip URL and size, only once
the clips play in a browser), `episode_bytes` (the sampled episode now),
`estimated_episode_bytes`, `season_bytes` and `season_episode_count` (what
compressing would take), `goal_bytes`, `size_status`, `draft_hash`, and the
`size_choices` keys with their per-episode `target_bytes`, and `balance_choices`
with each choice's key, label, detail and selected state. Balance controls apply
to making a sample and appear beside those actions. When a kind's first sample
waits on this season for a size choice, `action` is `choose_size`; when it waits
for a balance choice or could not start, `action` is `make_sample`.

`POST .../approve` with `confirm` (`high_impact`, `size_tradeoff`) and
`reviewed_draft_hash` approves the sample and starts compressing the season.
`approval_kind` in ready sample facts names a representative kind only when
the draft meets its scalable-size and measured-kind guards. The shared controls
name that kind before the click, with an explicit season-only alternative.
`approval_scope` takes that kind or `season` (also the default for older
callers). A kind request checks those guards and the representative again
before saving, then reuses the existing kind approval path. It answers `{"ok": true, "compressing": bool}`,
or `409` with `code` `confirm_high_impact` or `confirm_size_tradeoff` when the
approval check wants the Director to confirm again, `sample_changed` when the
sample is no longer the draft the Director watched (nothing is approved), or
`refused`.

`POST .../compress` starts compressing an approved season that is not
compressing (action `queue_encode`), the same way approval does, and answers
`{"ok": true, "compressing": bool}`. Approve and compress both add `reason`,
the queue's code when compressing did not start, such as
`confirm_compression_goal` or `confirm_legacy_size` (the app offers size choices
to make a fresh sample at that goal) or `free_space_reserve`.

`POST .../make` with `size` and `balance` (choice keys, or null) makes the sample again: it
retries the saved request when the sample failed for a reason a retry fixes,
remakes a reviewed sample at its measured goal, or asks for a new sample at
the chosen or recommended size. An explicit balance starts a fresh sample at
that size instead of replaying a saved request. Without an explicit balance,
the current choice or automatic balanced default remains in effect. Reviewed
samples retain their measured size follow-up when only the balance changes. A failed
sample displays its saved retry's confirmed balance, matching what an unchanged retry
will make. If the saved retry cannot run, a fresh request retains its reusable
saved intent. A legacy unconfirmed balance leaves the picker unselected so an explicit
choice starts a fresh sample. A saved size or resolution that cannot be reused asks for a fresh size
selection rather than silently replacing its goal. It answers
`409` with `choose_size` when a size must be chosen, `choose_balance` for an
unavailable balance choice, or `refused`.

## Sidebar and the library lists

The sidebar lists Needs you, Activity, Computers and Space saved, then Library
with TV shows, Movies and VR & 3D (once it holds something), then How it should
look with the looks: live action and cartoons across TV and movies. VR & 3D has no look while Mediaforce can't compress it. A look's
approved line offers Bring down to the library's tallest picture or Keep 4K.
Cartoons starts at 150 MB per 45 minutes. Its size picker saves the choice for
all cartoons. A matching, passing sample can set the look, with Futurama
preferred. A season or movie follows its shared look when its unapproved sample
finished before the look was approved or before the title was sorted into it.
A later sample keeps its own review.
A folder with its own approval keeps that decision. During compression,
Needs you lists file decisions that can be acted on.
Library itself opens the combined overview; its Browse all opens Media, every
library in one list.

TV shows, Movies and VR & 3D each open their list. Above it sit the library's
size, how much is still original, and Can save: the rows' estimates added up,
read "At least" while any row that can still be compressed has no estimate and
"About" once all do, as the Library's estimated total savings is. A file
waiting to be compressed is estimated at what it would be made at under the
approval covering it; a TV file no approval covers borrows the library's past
savings only while it can be compressed now, and otherwise has no estimate, so
the server sends 0 only where nothing is left to save. Each row's Can save
column says "About" its estimate, "Not known yet", or nothing where there is
nothing to estimate.

## TV shows

The TV shows page lists every show in the library. `GET /api/app/facts/library-tv`
gives its facts to Library, show detail and Space Saved when they need them: `shows`, biggest first, each with
`show_prefix`, `show`, `season_count`, `episode_count`, `bytes`,
`estimated_saved_bytes` (the seasons' projected savings, or null while any
season's details are still loading or any season has a file with no estimate) and `seasons` in season order. Each season
has its `prefix`, `season` number (null for a folder without one), the page
state codes `state`, `action`, `failure` and `tone`, its `episode_count`
and `bytes`, `needs_you` (a sample judgment or file problem needs the Director,
including while other files compress) and `checks_only` (approved, but starting
it only runs motion-pattern checks first). The app's Needs you filter and waiting
marks use `needs_you`; the other groups describe progress and readiness. It opens the sample
page for a season whose sample waits on the Director, and opens the season's
item page for anything else.

## Movies

The Movies page lists every movie title in the library. `GET /api/app/facts/library-movies`
gives its facts to Library and Space Saved when they need them: `items`, biggest first, each with
`prefix`, `title`, `library` (the movie library's name), `file_count`,
`bytes`, `estimated_saved_bytes` (the title's projected savings, or null while
its details load or no approval or sample covers it) and one `state` code. `state` is
the web movie library's state group, checked in its order: `view_only`,
`finished`, `cannot_start`, `needs_file_choice`, `motion_held`,
`needs_attention`, `compressing`, `ready` or `no_work`. The app groups those
codes the same way as TV shows (needs you, in progress, ready for you, no
active work) and opens a movie's item page for anything it does.

## VR & 3D

The VR & 3D page lists the Other library's folders and single files, the
same work units as the web Other library. `GET /api/app/facts/library-other` gives its facts
to Library and Space Saved when they need them: `items`, biggest first, each with `prefix`, `title`, `library`,
`file_count`, `bytes`, `estimated_saved_bytes` (null while details load or
nothing measured it) and one `state` code, plus `truncated`, true when the web
library's listing cap hid part of the library. `state` is the web Other
library's state group, checked in its order: `cannot_start`, `view_only`,
`needs_attention`, `compressing`, `ready` or `no_work`. The library holds VR
and 3D video, which Mediaforce can't compress yet (cbusillo/mediaforce#188), so
the app shows a `view_only` item as "Can't compress yet": not waiting work, with
no Can save estimate and no Can save total, and it says so once above the list.
The app starts nothing for these files; the server keeps them view only through
the library's `availability` setting.

## One show season, movie or folder

Every list row, the sample page and a finished season's notification open the
item page; the app never opens a browser. `GET /api/app/items/{prefix}`
gives its facts, or `404` when the prefix names no present file: `prefix`,
`domain`, `kind` and `title` (the media scope's), for a TV season `show`,
`show_prefix` and `season`, and `files` in episode order. Each file has its
`library_item_id`, `rel_path`, `name`, `episode` number (null outside
`SxxEyy` names), `stage` (the episode list's stage codes), `validation`
(`failed` or `size_held` when its copy waits on the Director), `kept_reason`
(the keep decision's reason, such as `mixed` or `put_back`), `held_reason`
(`motion_pattern`), `percent_complete`, `size_question`, `bytes` (the file in
the library now), `original_bytes` (its size before replacement, or null) and
`original_backup` (whether its backup is still there to compare), and
`held_copy`: for a file whose unpublished copy waits on the Director because it
came out far smaller than expected, `bytes` (that copy's size) and `present`
(whether it is still there to watch), otherwise null. A TV item
also has `sound` (`show_prefix`, `current`, `options`) and `still_airing`
(`series_prefix`, `mode` `auto`, `on` or `off`, and `airing`, TMDB's answer or
null). The page saves those through the folder routes `audio-preset` and
`series-lifecycle`, and acts on a file through `size-held-decision` (keep this
copy, or make it again) and `put-original-back`. A Needs you question about a
file held for its size, or a size question, offers Watch it first, which opens
this page with that file in the player and its answers beside it. Once the size answer
is saved, its question leaves Needs you. Keeping the original finishes that file,
and allowing a larger file puts it back in the queue. Other files keep their own questions.
For an original
eligible for replacement, `picture_check` reports the background packet check. A damaged
file opens on Replace, with the measured stopping point and expected length when known.
The replacement action checks the original again before removal.

`GET /api/app/player/{library_item_id}/{side}/index.m3u8` streams one file to
the page's player as HLS, `side` `compressed` or `original` (the backup of a
replaced file, or the file itself when it was never replaced), or `404` when
that side is gone. For a file with a held copy, `compressed` is that copy, read
only from inside a configured staging root, and `original` is the library
file. The Mac player cannot open MKV, and reading a whole file off
the library takes too long, so the playlist comes from the file's keyframe
index and each segment of about six seconds is made when the player asks for
it (`mediaforce/web/runtime/player_stream.py`). Each segment holds both picture
and sound in one playlist, because the Mac refuses an HDR picture offered as a
variant on a screen without HDR. The picture is copied packet by packet from
one keyframe to the next. The sound is copied when the Mac plays it (AAC with a
standard speaker layout, AC-3, E-AC-3, Opus) and otherwise becomes stereo PCM,
decoding only a DTS track's core; it is read from twelve seconds before each
cut, since an encode can store sound ahead of its picture. Each player buffers about twenty seconds ahead.

An episode opens straight onto its opening moment: the player reads the
episode's length from the playlist and asks both sides for that moment before
either loads, so neither fetches or shows the start first. Every move to a new
moment (opening, a jump, a frame step, play, each step of a drag) holds the
pictures until both sides are on the same frame: each keeps the frame it showed,
or stays blank while an episode opens, so the two are never seen on different
moments. Only the newest move shows them again. Dragging the scrubber moves the
compressed side to the nearest frame it can show quickly and the original to
that same frame, one seek at a time and always toward where the scrubber is
now; letting go lands both on the exact frame.

Scrolling over either comparison picture scrolls the page, or pans both pictures
at actual size; it never scrubs a video. Seeking and frame stepping use the
shared controls and move both pictures together.

## Computers

The Computers page lists each computer with its state from the main window's
`computers` facts, and opens a computer's own page. That page shows the
state, what needs the Director, and the fixes `/api/hosts?compact=1` offers
(check again, start, set up with the account password, trust again), read again
every 30 seconds while it is open. Both pages link to Settings › Computers for
setup. A notification, the menu bar and Needs you open these pages, not
Settings. When a remote computer’s tool update check fails, both pages say
whether it can keep working and that Mediaforce will try again. Open
**Tool update details** on the computer’s page to see which tools it couldn’t check.

Each running file on the Activity page and on a computer's row has a Stop. It
asks first only when the file is at least half done, then reads "Stopping"
until Activity no longer shows the file running; the file then waits in the
line-up and starts over later. A refusal is shown as a notice that says why:
the file isn't running anymore, already started again, or is already
finishing.

## Space saved

Space saved shows the library as one storage bar, the one Delete Original
Backups… for the whole Cleanup folder, and an episode playing beside its
original backup. `GET /api/archive-cleanup` gives the Cleanup folder's count
and size, and `deletion`: what the latest deletion since the server started is
doing, or null when there has been none. It has `state` (`running`,
`finished` or `failed`), `total_count` and `total_bytes` (null until the
folder has been read), `deleted_count`, `freed_bytes`, `kept_count` (originals
kept because unpublished files still need them), and `skipped_files`. Each
skipped entry gives the file relative to the Cleanup folder and the reason
it could not be deleted. Cleanup continues with the other confirmed files.
If the operation itself stops, `failed_file` and `failure_reason` describe
the failure.

Delete asks first, then `POST /api/archive-cleanup/clear` runs the deletion
off the server's request loop and answers when it ends. Meanwhile the page
reads `/api/archive-cleanup` every second, says "Deleting 34 original
backups… 12 of 34, 51 GB back so far" with a progress bar, and keeps Delete
unpressable; another window or a restarted app sees the same running state.
When it ends, the page shows how many backups were deleted, the space freed
and each skipped file with its reason. Delete is available again if backups
remain. The bar, the shows to compare and the main window's facts refresh.
A refusal because files are being published is a notice that nothing was deleted.

## Settings

Mediaforce > Settings… (⌘,) opens the Settings window, one tab per section of
the web settings page. The Libraries tab is the web page's library and working
space: each library's name, folder and kind, the working folder, and how often
Mediaforce looks for new files.

`GET /api/app/settings/library` gives `libraries` (each `key`, `name`,
`folder`, `type`), `working_folder`, `catalog_refresh_hours`, the `types`
a library can be and `revision`, a hash of the stored `media` section.
The fields and the revision come from one stored state: the read reloads the
settings and retries while the file changes underneath it, answering `409`
`settings_changed` if it keeps changing.
`POST /api/app/settings/library` takes the same fields, including that
`revision`, and is refused with `settings_changed`, writing nothing, when the
stored section no longer matches it under the runtime settings lock; the app
then says so and reloads. It
saves only the runtime settings `media` keys, with the same validation, type
change binding, rescan and reload as the web save; computers, schedules, size
defaults and metadata stay as saved. A library with an empty `key` is new and
gets one from its name that no saved library has and that the stored
settings do not still mention (Plex paths, folder overrides, computers), so it
never inherits a removed library's retained settings. Settings the tab does not show carry over from the
saved library; a confirmed kind change starts from the new kind's defaults,
as on the web. A saved library changes kind only with the
`type_change_confirmation` from `POST /api/settings/library-type-preview`,
and removing a library asks first. A refusal answers `400` with
`{"ok": false, "code": ...}` and writes nothing.

The Computers tab is setup only, with each computer's state and fixes on its
page in the main window: each
computer's name, address, what it can do, its work window, which libraries it
works on, how many files at once, its priority and wake address, with the
technical fields under Connection details; and the custom work windows' days,
all-day days and hours. `GET /api/app/settings/computers` gives `computers`
(each with an `id`, its place in the stored list), `schedules`, the
`built_in_schedules`, `abilities`, `media_access_options`, `days`, the
`libraries` a computer can work on, and `revision`, a hash of the stored
`remote_hosts`, `encode_queue.scheduler`, `encode_queue.schedule_profiles` and
legacy `heavy_queue`; each tab's revision covers only its own keys, so saving
one tab never makes the other stale. The read and the save work as the
Libraries tab's do, and `POST /api/app/settings/computers` saves only the
runtime settings `remote_hosts` and `encode_queue` keys, through the same
validation as the web save; the overall work schedule, which no tab edits, is
written back normalized as the web save does. A computer is known by its
address, as everywhere in Mediaforce; its `id` only carries over stored fields
no form shows, so removing or reordering computers never moves them to
another computer, and a computer added without an `id` carries none. A work
window whose key is not saved is new: it gets a key from its name that no
saved work window has and no stored computer names, and computers that chose
it by its placeholder key follow. Hours must be whole hours from 0 to 23.

A work window is open on its `days` from `start_hour` to `end_hour` (overnight
when the end is earlier), and all day on its `all_day_days`. An optional
`second_hours`, `[start, end]`, adds a second block on the same days, such as
8 PM to 6 AM and 9 AM to 5 PM. Optional `seasons` replace those days and hours
on some dates every year: each season has a `name`, `from` and `to` as month
and day (`"05-01"`, both included, wrapping the year's end when `to` is
earlier), and its own `days`, `all_day_days`, `start_hour`, `end_hour` and
`second_hours`. Dates no season covers use the window's own fields, so a
window without seasons or `second_hours` behaves as it always has. Each hour
follows the rules of its own date: a summer night that runs past midnight into
October 1 closes at that day's winter hours. Seasons may not share a date. The
runtime settings store the same shape with `label`, `days_of_week` and
`all_day_days_of_week`; one evaluator in `encode_scheduler` reads it for
opening and closing, the Computers page's week, and whether a file fits before
closing. When a queued file is too long for the computers that can take it now,
its wait names one of those computers and gives its estimate. It also names
busy computers whose open windows have enough time. The next claim
checks each computer again. `finish_current_file` belongs to the window, not to a season.

Connected services configures Plex and TMDB metadata and Sonarr and Radarr replacements.
`GET /api/app/settings/metadata` gives `plex` (`enabled`, `address`,
`key_set`), `tmdb` (`enabled`, `key_set`), `sonarr` and `radarr` (`address`, `key_set`), and `revision`, a hash of the stored
`metadata` section. A key is entered once: `POST
/api/app/settings/metadata/key` takes `service` (`plex`, `tmdb`, `sonarr` or `radarr`) and `key`
and keeps the key in the login Keychain through Apple's `security`
tool (on standard input, never its command line) and answers with the facts.
The server reads a key from the Keychain first, then from the environment or
`.env` an earlier install used. No key is ever in an answer, the runtime
settings, the database or a log. `GET /api/app/settings/metadata/connections`
says for Plex and TMDB `missing`, `not_checked` (turned off, or Plex has no
address), `connected`, `rejected` (the service refused the key) or
`unreachable`. The key save, the connection check and the metadata save answer `403`
`not_this_mac` unless the request names this server by its loopback address
and port and carries no Origin, or this server's own loopback origin, so no
web page, even one behind a rebound DNS name, can set a key, change where it
is sent or make the server send it. Only a server whose database lives in the
installed app's own folder uses the plain `Mediaforce` Keychain entries; a
development, test or proof server uses entries named after its own database
folder. `POST /api/app/settings/metadata` takes `plex`
(`enabled`, `address`), `tmdb` (`enabled`) and `revision`, works as the other
tabs do, and saves only the runtime settings `metadata` key, normalized as the
web save does. Key variable names, refresh intervals and the TMDB address carry
over, and every stored Plex path carries over unchanged, including one kept for
a removed library; each library's Plex path is a library setting, edited with
the library on the web.

The Compression tab is the web page's default episode size: what Mediaforce
aims for, the size goal for an episode of a given length, the largest allowed
size as a share of the original, the
tallest picture and film grain, with how picture quality is measured (the
picture appearance and picture detail scores) and how samples are made under
Advanced. `GET /api/app/settings/compression` gives `aim`, `size_goal_mb`,
`size_goal_minutes`, `largest_percent`,
`tallest_picture`, `grain`, `measurement`, `appearance_target`,
`appearance_minimum`, `detail_target`, `detail_minimum`, `sample_method`, the
read-only `size_goal_mode`, the choices `aims`, `measurements` and
`sample_methods`, and `revision`, a hash of the stored `video` section.
`POST /api/app/settings/compression` takes every one of those editable fields
and `revision`, works as the other tabs do, and saves only the runtime
settings `video` key through the web save's validation; a choice the web does
not offer is refused rather than replaced. Video defaults the tab does not
show carry over, including how far over the size goal a sample or finished
file may be: that allowance is built in and not a setting, so an install keeps
whatever it already saved.

## Notifications and the Dock badge

The app reads these facts every 30 seconds while it runs, even with its window
closed, and asks the Director only by Mac notification and Dock badge:

- a season finishing after the newest finish the app has already seen, so a
  season that leaves the library and comes back stays quiet; more than three
  at once arrive as one notification with the count;
- something waiting on the Director: a sample ready to watch or needing to be
  made again, a sample that needs a size decision, or a computer that needs its
  password, Remote Login, or a trust check;
- original backups becoming ready to delete (when their number rises).

Clicking a notification opens the page it is about: a finished season's item
page, a sample's sample page, a computer the Computers page, and original
backups Space saved.

The Dock badge counts what waits on the Director: samples waiting, computers
that need the Director, and one for original backups ready to delete. It clears
as each item clears. Problems the Director cannot act on, such as shared
storage being gone or a computer being off schedule, never notify. The first
check after the app starts with no memory only records what it sees, so a new
install does not announce the whole library. Opened from /Applications, the
app registers itself to open at login.

Older controllers omit the attention facts. The app still loads them and keeps
sample notifications working, but season marks and non-sample notices return
when the current controller is restored. A running show summary records all
child job IDs for waiting reasons, beyond the short file preview, so a season
only inherits reasons for its own files. Older summaries gain those IDs on the
next progress refresh. Until then their existing unscoped warning remains.

Kind facts retain the approved sample's season and `sample_moments` from the
saved kind approval even after the season is resampled or leaves the waiting
list. The kind page plays those saved clips directly, without opening the
season's current draft. A replacement draft is not the approved kind's
representative. Post-save extension also checks the reviewed draft against the
approval being copied. If it refuses after the season was saved, the successful
season result includes `kind_code`; the app says the season was approved but
the kind was not, with the refusal reason.

Review cleanup retains the clips referenced by saved kind approvals and skips only
review-clip cleanup if their records cannot be read. Stopping a kind releases those clips
to the normal age-based cleanup. Missing legacy clips remain unavailable rather
than being replaced by a different sample; a show can still be selected for a
published-episode comparison. A changed approval scope is reported separately
from a changed draft, and partial-approval notices include any queue hold.
