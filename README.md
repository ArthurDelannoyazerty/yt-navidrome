# Music Ingestor

Self-hosted, provider-aware music ingestion for a user-separated Navidrome library.
FastAPI, SQLite, beets 2.14.1, and isolated yt-dlp and spotDL runtimes are used throughout.
The administration interface must remain behind an authenticated reverse proxy.

## Listen before approving metadata

Every new audio download is published immediately at the **permanent path**
`<library>/<user>/audio/<track-id>.opus`, with **Waiting for approval**
as the provisional *album tag* and **Various Artists** as the album artist.
Source artist/title, discovery tags and measured loudness are retained. Navidrome
can play it and its exported playlists after the next scan, even while MusicBrainz
is offline. Approval updates tags **at that same path**, avoiding a second
Navidrome entry caused solely by a directory move.
Navidrome song IDs, metadata-derived PIDs, and album IDs are different things.
Ordinary approval and album assignment keep the song's library/path; intentionally
merging two local copies keeps the canonical copy and removes the duplicate.
See [Navidrome ID continuity and missing-file diagnosis](docs/navidrome-continuity.md)
for the verified scanner behavior, read-only UUID lookup, and before/after ID audit.
Public Spotify URLs are scanned without account setup; spotDL finds audio candidates
that enter the same download and approval pipeline.

New imports require metadata approval, including strong automatic matches. Use
**Approve**, **Review metadata**, or the original source tags. Approval replaces
the published audio *at its stable path*, keeps playlist paths unchanged, and
updates the file tags. The separate pristine staged download in importer state
stays unchanged for identification and approval revalidation. Existing approved
audio remains active during reprocessing. Existing legacy `Waiting for approval`
files require the offline, move-only **`tools/migrate_waiting_audio.py`**
migration; see [stable waiting-audio migration](docs/waiting-audio-migration.md).

On startup, candidates awaiting approval from older versions are queued for
publication without redownloading or replacing their choices. No live library
files are reclassified during the schema upgrade. Temporary publication and
playlist export can be retried after an interruption.

## Automatic audio analysis

Approved music is enriched automatically in the background, including the
existing library. **Catalogue → Audio analysis** shows progress, paginated
results and recoverable errors. No extra approval or manual feature editing is
required. The local CPU worker estimates BPM, musical key, style genres, mood,
energy, danceability and instrumental character. MusicBrainz recording/selected
album genres take precedence over local genre predictions.

Anime, video game and film soundtrack labels are added to the ordinary genre
tags when the approved metadata supports them. Unknown origin stays unclassified;
"orchestral" or a model's "cinematic" prediction does not prove a soundtrack's
origin. Personal stars are untouched and no embeddings are stored.

The isolated, pinned Essentia runtime is prepared in persistent state on
first analysis work, not bundled in the Docker image. Its five verified model
files (about 25 MB) also download once into persistent state. Inference uses
one CPU at lower priority and at most 180 seconds of each track. Audio never
leaves the server. Retagging and album changes reuse cached measurements; tag
publication keeps the existing path and encoded audio, with crash recovery.

See [automatic enrichment and deployment](docs/audio-analysis.md), the
[engine/model details](docs/audio-analysis-engine.md), and the optional
[Navidrome custom tag configuration](docs/audio-analysis-navidrome.toml).
The extra scores are always visible in the importer. Custom Navidrome fields
can support smart playlists, but do not automatically become new Feishin columns.

## Core model

The application separates four concepts:

- **logical music** — one confirmed MusicBrainz recording per user;
- **origins** — one or more provider URLs/IDs that can refer to that recording;
- **playlist memberships** — source-specific positions and exact addition timestamps;
- **assets** — the active local file and provenance/history for replacements.

The same YouTube video in several playlists for one user creates one origin, one
logical track, one download, and several memberships. Different users remain
fully separate. Once MusicBrainz identity is confirmed, a different provider
origin resolving to the same recording is attached to the existing logical track.

## Discovery and release dates

Music release dates come only from beets/MusicBrainz. Playlist names and discovery
timestamps never become album or release dates.

Discovery uses these rules:

1. if any real playlist-add timestamp exists, the earliest one wins;
2. otherwise the earliest `first_seen` timestamp is used;
3. a later playlist timestamp can never replace an earlier playlist timestamp.

For example, direct observation in 2020 followed by playlist additions in 2019
and 2021 results in discovery `2019`, permanently.

The exact source-neutral value is written to both Opus tags:

```text
COMMENT=Discovery Date: 2019-04-17--21-36-42 UTC
DESCRIPTION=Discovery Date: 2019-04-17--21-36-42 UTC
```

Writing both keys keeps MediaFile/beets and common tag viewers compatible.

## Account selection and archived sources

On the first visit in a browser profile, choose a library in the modal account
chooser. The choice is stored only in that browser's `localStorage` under
`music-explicit-user-v1`; no password, cookie or server-side account login is
created. The old automatically populated `music-user` preference is not trusted.
Subsequent visits use the saved choice if the account still exists; otherwise
the chooser reappears. The selector in the top-right corner switches library at
any time and persists the explicit choice. Clearing site storage, incognito
sessions or switching devices causes the chooser to reappear. Periodic prompts
are not necessary; destructive operations require their own confirmations.

**Sources → Archive source** disables monitoring, removes the exported playlist
and current playlist memberships, but preserves the imported music and durable
origin attribution. It remains visible under **Archived sources**, where it can
be restored or purged. Restore schedules a new sync with monitoring off.

**Remove source and its music…** previews the exact user's exclusive and shared
tracks and requires two confirmations. The source purge is processed by the
single-worker queue, with a durable cleanup receipt so file and beets cleanup
can be retried. Tracks claimed by another source or independently added remain
available, even if another source was previously archived. Source-origin
attribution is retained across playlist resyncs, not only current memberships.

Source records already deleted by older versions cannot be reconstructed
reliably; these pre-upgrade sources cannot appear in Archived sources without
an explicit migration from trustworthy external evidence. Back up the SQLite
database before deploying the schema migration.

## Explicit workflow contracts (schema 10)

Source archive and purge now cancel exclusive queued and delayed work immediately.
Running downloads receive a durable cancellation request; an in-progress file
commit or committed cleanup drains safely before removal. Shared tracks, other
sources and other library users are not stopped by a source-scoped action.

Backend workflows have executable transition tables in `src/state_machines.py`.
SQLite guards protect persistent states even when updated by direct SQL; browser
async actors replace pending flags and fence stale completions. The contracts are
inspectable at `/api/state-machines` or with
`python tools/dump_state_machines.py`. See the complete [workflow audit](docs/state-machines.md)
for the inventory, cancellation boundaries, migrations and test requirements.

## Track actions

### Redownload

Downloads fresh audio from a selected downloadable origin. It must strongly match
the currently confirmed recording. The active file remains untouched until the
replacement is downloaded, identified, tagged, moved, committed to SQLite, and
all affected playlists are rewritten. If the source is gone or the identity does
not match, the previous file remains current and playable.

### Reprocess

Downloads from a selected origin and performs the complete pipeline again:
Chromaprint/AcoustID, MusicBrainz identification, approval when needed, release
metadata, artwork, embedded lyrics, ReplayGain, discovery tags, and beets file
organization. A changed identity always requires approval. When accepted, the
previous confirmed identity is kept in `identity_history`, linked to the origin.

### Remove music and ignore rules

Open **More → Remove…** to choose a removal scope. The dialog explains each
available choice and lists the affected URLs before the action is submitted:

- **Remove from this library** deletes the local track, audio and local playlist
  memberships. Monitored sources can import it again.
- **Remove and ignore this URL** also prevents that video from being reimported.
  Another upload of the same recording remains allowed. The plural URL choice is
  shown only where the existing operation can provide that exact scope.
- **Block this recording and its URLs** also blocks that MusicBrainz recording
  throughout the selected library user, including future uploads that match it.

For a track with several origins, **Sources & details → Origins → Remove & ignore
origin** can remove one eligible inactive origin while keeping the other origins
and audio. Use **Separate track** first when an incorrectly merged origin needs
its own review. The dialog never labels a recording-wide block as URL-only.

Ignored entries are in **Music → Ignored music**, with search and pagination.
**Allow recording (keep URLs ignored)** removes a recording-wide block without
restoring its URLs. **Restore just this URL** allows one video; **Restore all**
also allows every ignored URL, including an unwanted upload.

### Stop retrying or use another video

**Stop retrying this URL** disables the exact source used by the active download.
It cancels queued/deferred work and requests cancellation of a running download.
A publication transaction already in progress finishes safely. The track,
existing audio, source history and playlist memberships remain available.

Disabled URLs stay disabled across restarts and monitored-source sync.
**Enable URL** permits future downloads without starting one. **Use another URL…**
attaches one alternative YouTube video to the same track and checks its audio
before replacement. Existing audio stays playable during review. The replacement
cannot silently change a confirmed recording identity or merge another track.

Permanent access restrictions stop that URL automatically. Transient download
failures stop after `DOWNLOAD_MAX_ATTEMPTS` attempts (default `5`). Metadata
deferrals and time spent waiting for a shared cooldown do not use that budget.
See [Source controls and retry behavior](docs/source-controls.md).

## Language change review

**Catalogue → Language** scans the complete eligible approved library using
current file tags and cached MusicBrainz names; it does not stop at 5,000 tracks
or fetch online metadata during review. Results are saved and paginated. The
default **Waiting (to select)** filter shows names awaiting a decision; the other
filters are **Approved**, **Not approved**, **Processing**, and **Failed**.
Failed means an approved change could not be processed, and can be retried.

Approve or reject one name change at a time. An artist change applies to all
exact matches of that name in the selected user's library, including album-artist
and multivalue artist tags. An album change applies to all exact album-name matches;
a title change affects only its individual track. Each approval writes only the
selected name fields and their known canonical `ORIGINAL*` tags, preserving
unrelated metadata, recording IDs, and file paths. The current UI has no
three-track test, canary acknowledgement, or apply-all step.

The API uses short requests so a long scan does not hold a reverse-proxied
connection open:

- `POST /api/catalogue/language-changes/refresh` with `user_id` starts a read-only
  scan, or returns the active scan's state.
- `GET /api/catalogue/language-changes` accepts `user_id`, `status`, `page`,
  `page_size`, and `q`; it returns the saved page, counts, and scan progress.
  Status values are `waiting` (default), `approved`, `not_approved`, `processing`,
  and `failed`.
- `POST /api/catalogue/language-changes/{change_id}/decision` accepts `user_id`,
  the displayed `revision`, and an `action` of `approve`, `reject`, or `retry`.

Saved decisions and queued work survive importer restarts. A scan continues when
the browser closes; if the importer interrupts it, **Refresh** starts a new scan
without changing tags. Older `/api/catalogue/language-review*`,
`language-progress`, `language-apply*`, and `language-canary*` routes remain for
legacy clients with their existing behavior; the new UI does not use them.

## Asset provenance and health

Each current/replaced asset records:

- provider origin and source URL;
- download timestamp;
- downloader implementation/version;
- file size, mtime, and SHA-256;
- current/replaced state.

Track health (`AVAILABLE`, `MISSING`, `UNAVAILABLE`) is separate from the latest
operation state (`QUEUED`, `RUNNING`, `DEFERRED`, `NEEDS_APPROVAL`, `FAILED`, `STOPPED`, `IDLE`). A failed
redownload therefore reports an operation error without making an intact current
asset unavailable.

The daily/manual integrity check verifies current files, hashes changed files,
checks beets membership/path agreement, and reports untracked Opus files. It does
not silently delete or repair music.

## Interface and direct links

The browser interface has nine sections, ordered by workflow: **Music**,
**Approval**, **Album**, **Sources**, **Catalogue**, **Graph**,
**Activity**, **Maintenance**, and **Help**. It is a small, framework-free JavaScript application served by
FastAPI; all existing media queues, undo flows, provider imports and metadata
controls remain server-owned.

Each page has its own library-scoped URL. Important items also have direct
addresses, including tracks, approval entries, MusicBrainz catalogue entities,
album release groups and exact editions, selected sources, graph nodes and help
topics. For example:

```text
/libraries/admin/music
/libraries/admin/music/<track-id>
/libraries/admin/approval/<track-id>
/libraries/admin/catalogue/recording/<recording-mbid>
/libraries/admin/albums/<release-group-id>/editions/<release-id>
/libraries/admin/sources/<source-id>
/libraries/admin/graph/recording/<recording-mbid>
```

Filters, search and pagination may appear as query parameters. Browser Back,
Forward, reload, link copying and opening entries in a separate tab are supported.
Album checkboxes and unsaved changes are **not** included in shareable URLs.
Direct links to a library do not bypass the authenticated reverse proxy or API
ownership checks. If the requested library is unavailable, choose a valid library
rather than silently opening a different user's entries.

**Recommended metadata sequence:** import audio through Sources, inspect it in
Music, **identify each recording in Approval**, then **select its release-group
edition in Album**. Approval may finish without an album assignment. Album can
explicitly remap an approved recording ID after review and confirmation; this
operation is reversible when the original file/tag backup is still valid. Use
**Catalogue → Language** afterward if display names need review. The Help tab documents
the full process, missing tracks, cache states, source cleanup and recovery.

**MusicBrainz English track titles:** Approval shows the native Recording title
plus a verified English alternative when available. Both Approval and Language
now resolve titles in the same order: English Recording alias, English track
title on an official release containing the *same Recording MBID*, then an
English pseudo-release, otherwise the canonical title. The English alternative
in Approval is **display-only**; Language requires approval of each title change
before changing its audio tags. It preserves the canonical name in `ORIGINALTITLE`
and keeps the selected Recording ID and `audio/<track-id>.opus` path fixed.
Album edition selection does **not** change `TITLE`. English official
tracklists are fetched sparingly in Approval (at most two editions per
recording) and reused from Catalogue; missing indexed tracklists are never
replaced by guessed translations.

The Music screen provides search, server-side pagination, status filters and an
Ignored music view. Approval keeps its one-recording-at-a-time full-width workflow.
Sources support one-off links and monitored playlists; Activity follows recent
events; Maintenance contains integrity and repair tools.

See [frontend navigation and route contracts](docs/frontend-routing.md) and
[interface decisions](docs/interface.md) for implementation boundaries.

## Start with Docker Compose

```sh
cp .env.template .env
# Set YT_API_KEY and review the schedule values.
docker compose up -d --build
```

Open `http://127.0.0.1:8008`. The default Compose binding is loopback-only.
The container runs as UID/GID 1000.

Persistent layout:

```text
/data/state/
  ingestor.sqlite
  backups/
  beets/<user>/library.db
  staging/
  runtimes/
/data/library/<user>/
  <artist>/<album>/...
  000000-playlists/*.m3u
```

The committed `uv.lock` is used by both CI and Docker with `uv sync --frozen`.

## Environment

| Variable | Default | Purpose |
| --- | --- | --- |
| `YT_API_KEY` | none | YouTube Data API v3; required |
| `SYNC_INTERVAL_HOURS` | `6` | monitored source sync; `0` disables |
| `YT_DAILY_BUDGET` | `9000` | local API budget guard |
| `PLAYLIST_ORDER` | `source` | `source` or `discovery` |
| `INTEGRITY_INTERVAL_HOURS` | `24` | automatic verification; `0` disables |
| `YT_PLAYER_CLIENTS` | empty | yt-dlp maintained defaults |
| `YT_DLP_COOKIES_FILE` | empty | optional in-container cookie path |
| `DOWNLOAD_SLEEP_MIN` | `2` | preserved downloader pacing |
| `DOWNLOAD_SLEEP_MAX` | `6` | preserved downloader pacing |
| `DOWNLOAD_MAX_ATTEMPTS` | `5` | failed download attempts before an automatic stop; excludes metadata/cooldown waits |
| `YT_CIRCUIT_FAILURES` | `3` | blocked YouTube downloads before the shared circuit opens |
| `YT_CIRCUIT_WINDOW_SECONDS` | `300` | rolling window for blocked-download detection |
| `YT_CIRCUIT_COOLDOWN_SECONDS` | `900` | initial YouTube circuit cooldown |
| `YT_CIRCUIT_MAX_COOLDOWN_SECONDS` | `3600` | maximum repeated circuit cooldown |
| `YTDLP_UPDATE_ENABLED` | `true` | isolated nightly downloader update |
| `YTDLP_UPDATE_TIME` | `04:00` | local scheduled time |
| `SPOTDL_UPDATE_ENABLED` | `true` | isolated stable spotDL update |
| `SPOTDL_UPDATE_TIME` | `04:30` | local scheduled time for spotDL |
| `TZ` | `Europe/Paris` | updater timezone |

The API resolver uses `playlistItems.snippet.publishedAt`, never video upload time,
for playlist addition history. Public Spotify tracks, albums and playlists import
by URL through spotDL, with automatic audio lookup and the usual approval workflow.
An optional per-library OAuth connection supports account browsing and eligible
private sources. See [Spotify setup and workflow](docs/spotify.md).

## SQLite schema versioning

The database uses `PRAGMA user_version`. Fresh installations create schema v10.
An unversioned database containing data is refused rather than silently changed.

Existing versioned installations upgrade in place, with a consistent SQLite
backup under `state/backups/` before each versioned migration:

- v1 → v2 adds deferred-job scheduling and repairs approval candidates incorrectly
  requeued by old monitored-source synchronization when staged audio still exists.
- v2 → v3 adds the temporary-candidate digest used to validate approval audio.
- v3 → v4 retains source channel names for conservative identification hints.
- v4 → v5 adds persistent source download permissions, failure budgets and durable
  cancellation/stage fields for jobs. Existing origins start enabled.
- v5 → v6 retains metadata-source and manual-edit provenance.
- v6 → v7 adds artwork choices and persistent pins.
- v7 → v8 distinguishes discovery origins from automatically selected audio
  origins and retains Spotify/audio associations through recording merges.

- v8 → v9 retains source-to-origin attribution across playlist resyncs, enabling safe source purges.
- v9 → v10 installs executable workflow constraints and transition diagnostics, with a versioned backup first.\n\nOrigin identity rejections, source snapshots, identification reports and explicit
artist aliases are retained in additive tables. Existing tracks, assets,
memberships and confirmed identities are preserved.

Future schema upgrades follow the same pattern: back up SQLite, apply an explicit
transactional migration, and increment `user_version` only after success.

## Provider deferral and YouTube circuit breaker

Transient metadata-provider failures (for example MusicBrainz 503/429 responses)
do not discard a downloaded candidate. The same durable job is marked
`DEFERRED` with exponential retry timing; when it becomes due, the staging receipt
is reused and the metadata stage resumes without another YouTube download.

YouTube playback blocks are handled separately. Several bot-verification,
HTTP 403/429, or equivalent playback failures inside the configured rolling
window open a shared circuit breaker. Pending YouTube jobs receive the same
cooldown and are skipped by the worker until it expires, while source sync,
maintenance, and other due jobs remain claimable. A successful YouTube download
resets the breaker only after the cooldown and rolling failure window have elapsed;
an unrelated success cannot erase recent blocks.

## Nightly yt-dlp updates

Updates install a new yt-dlp virtual environment under `/data/state/runtimes`,
validate imports and the actual wrapper, then atomically switch future downloads.
Running downloads keep their original runtime; FastAPI does not restart. Rollback
selects the previous runtime. Rebuild the container for application, Python, Deno,
ffmpeg, or operating-system updates.

## Development and checks

Requirements: Python 3.13, uv, Node.js, ffmpeg, and fpcalc.

```sh
uv sync --frozen --extra test
uv run python -m compileall -q src tools tests
uv run pytest
node --check src/static/app.js
node --check src/static/ui-state.js
node --check src/static/spotify-ui.js
node --check src/static/metadata-ui.js
node --check src/static/help-ui.js
node --test tests/frontend_runtime.test.cjs tests/spotify_frontend.test.cjs tests/metadata_frontend.test.cjs tests/catalogue_frontend.test.cjs tests/album_frontend.test.cjs tests/help_frontend.test.cjs
# Requires Chrome/Chromium; set CHROME_PATH if it is not found automatically.
REQUIRE_BROWSER=1 node --test tests/browser_ui.test.cjs
```

CI runs these checks and builds the Docker image for every pull request. Browser
checks exercise desktop and narrow-screen interactions and retain screenshots in
the validation artifact. The container intentionally uses one
Uvicorn worker because the durable SQLite job worker is single-instance.

## Correct an accidentally merged YouTube origin

A confirmed recording can have several YouTube origins, but a full-album upload
might have been incorrectly approved as the same song. In **Music → More →
Sources & details → Origins**, choose the *specific incorrect URL*:

- **Separate track** creates a separate logical track without copying the existing
  recording's audio or MusicBrainz identity. Its playlist memberships follow the
  new row, and its own audio is queued for download into **Waiting for approval**.
  The rejected identity is excluded from subsequent automatic suggestions, so a
  sync or reprocess cannot silently undo the separation. An explicit MusicBrainz
  search can still select that identity if the separation was a mistake.
- **Remove & ignore origin** removes only that URL from locally generated
  playlists, retains the good track/audio/remaining origins, and records an
  origin-only ignore rule so monitored sync does not re-add it. It is reversible
  in **Music → Ignored music → Restore**.

Both operations require at least two origins, an idle track, and selecting an
origin that **does not supply the currently active audio**. If the wrong video is
the active audio source, first **Reprocess** using the correct video's URL and
approve it, then detach/ignore the wrong one. Existing audio is never blindly
assigned to another URL. If discovery dates change, a normal durable comment
job updates the existing file and fingerprint. Local playlist exports refresh.
**These actions never edit your YouTube playlist online**; remove the video on
YouTube separately if you also want the remote playlist cleaned.

## Managing a large library

Use the **Approval** tab to review one track at a time. It defaults to Waiting
for approval and has its own copy of Music's filter menu and search. Music
information stays on the left; Beets matches, the original-source choice and
automatic MusicBrainz search stay on the right. Click **Use** to queue a match
and advance. **Previous**, **Next** and the collapsed **Choose music** list
navigate without applying anything. The chooser searches titles/channels and
renders at most 30 entries at once. No custom keyboard shortcuts are required.

Each displayed choice is bound to its current revision/approval token. A changed
candidate is rejected rather than silently substituted. The last track is
remembered per library/filter/search. Library-wide approval remains under
**Advanced library actions** with its scope explained.

Counters describe the **whole selected library user**. Search and status filters
affect the table. Health and operation states overlap: playable audio can coexist
with a failed or stopped download. **Attention** includes missing audio and failed
or stopped operations.

**Retry all failed** queues FAILED tracks for the selected user across all pages
and searches. Stopped/disabled sources need an explicit source decision; they are
not silently restarted by that bulk action. Original recovery receipts and
provider pacing still apply.

Maintenance includes failed-operation export and paginated/filterable audit
results. Repair works only on eligible, audited idle files and never approves
identities or downloads audio. Hash mismatches, unreadable files and paths outside
the library are excluded. Individual repair remains in the track's More menu.

See [Approval page](docs/continuous-review.md) and
[Metadata matching evidence and artist aliases](docs/metadata-review.md).

## Playback loudness and discovery tags

See [Playback and maintenance](docs/playback-maintenance.md) for rollout and
client configuration. Opus audio is not re-encoded by tag repair. The pipeline
measures fresh loudness and true peak using beets' ffmpeg backend and writes
standard -23 LUFS R128 gain plus a peak-only compatibility tag for Navidrome.
`auto: false` avoids duplicate beets import hooks: the bridge invokes processing
explicitly. Do not enable extra plugins merely to get these steps to run.

Track details reads COMMENT, DESCRIPTION and loudness fields from the **actual
current file**, alongside the expected discovery value. Navidrome and Feishin
column support is client/version dependent; the ingestor does not change their UI.

## Reliability boundaries

Approval is bound to the staged candidate hash. Missing or changed candidates,
including legacy approvals without a hash, require another review. Deduplication
only discards a new candidate when the canonical asset exists and its hash agrees.
Successful discovery-tag updates refresh the asset fingerprint.

Deletion commits logical removal, optional ignore rules and a cleanup receipt in
one transaction before changing files. A cleanup failure is deferred and resumes
after restart even when the track row is already gone. Source resync can recreate
a normally deleted track; Delete and ignore prevents that. Migrations acquire the
instance lock first, back up SQLite, and apply v1 changes and version atomically.

CI retains the exact source snapshot, Python JUnit results and browser-state test
output as validation artifacts. The Python integration suite exercises real pinned
beets and ffmpeg offline; it does not prove live external providers are available.

## Spotify sources

Paste a public Spotify track/playlist/album URL in **Sources**. No Spotify account
or client ID is required. spotDL reads a complete metadata snapshot and finds
YouTube audio candidates, then the existing yt-dlp/beets pipeline handles downloads,
temporary publication and metadata approval. Playlist monitoring, duplicate reuse,
source history and local playlist exports work with the same logical tracks.

**Imported from Spotify** and **Imported from YouTube** filters in Music and
Approval retain discovery provenance independently of the audio provider. A track
discovered through both appears in both filters; no extra badge is added to rows.
**Maintenance** includes independent spotDL update/rollback controls. Account
browsing/private-source access and manual **Link audio** recovery remain optional.
See [Spotify setup and workflow](docs/spotify.md) for dates, limits and recovery.

## Correcting misidentified music

Open **Approval**, or use **Review metadata** on a music row. Beets matches and
MusicBrainz search are visible together beside the current music. The separate
**Use original source metadata** button applies retained source tags.
**More → Edit metadata** opens the same page with its manual editor expanded.

Search starts from conservative source hints. Native Japanese names remain intact;
query normalization removes video decorations without discarding version clues.
An explicitly confirmed artist alias is remembered for the selected library and
uses the MusicBrainz artist ID in later searches. **Wrong recording** remembers a
rejection for that source, with a way to allow the suggestion again.

Automatic match scores, search relevance, duration differences and fingerprint
evidence are shown as separate signals. They are not calibrated probabilities,
and the automatic matching thresholds have not been lowered.

**Original source** clears an incorrect MusicBrainz identity and restores only
retained source values. It remains distinct from keeping current applied tags.
Older imports without archived original tags explicitly fall back to retained
provider metadata. Available audio can be corrected or used to refresh suggestions
without downloading it again; pending replacement audio must finish its own review.

MusicBrainz search waits 500 ms after typing and shares the server's 1.1-second
provider limiter. The existing audio stays active until a successful replacement.

See [Metadata correction and recognition diagnostics](docs/metadata-corrections.md)
for provenance, identity changes, API limits and why a recording on MusicBrainz
may not appear as an automatic fingerprint candidate.



## Portable source links and individual track covers

COMMENT and DESCRIPTION retain the discovery date and list the associated
canonical YouTube video and Spotify track URLs. **Maintenance > Update file source
links** backfills idle playable files without downloading or re-encoding audio.
**Source metadata applied** is a monitoring-database filter, not a new Navidrome tag.
Older imports without reliable provenance remain explicitly unknown.

**More > Artwork...** provides automatic YouTube fallback, cached alternatives,
framing previews, uploaded covers, and persistent manual pins. Each song can have
its own image, including songs in the same album. **Maintenance > Fill missing
covers** queues eligible files with no embedded picture and keeps existing images.
No Bandcamp metadata provider or new artist naming system is introduced.

To replace tier playlists A/B with All, monitor All in the same library and wait
for a successful complete sync first. The same video IDs are reused; only new
videos need ingestion. Then pause A/B monitoring to keep historical local playlist
exports, or remove those sources to remove the exports while retaining the music,
origins and discovery history. Online playlists are never edited. Rescan Navidrome
after file-tag or artwork changes. See [Source links and playlists](docs/source-links-and-playlists.md)
and [Track artwork](docs/track-artwork.md).

## Persistent MusicBrainz catalogue and album organization

The **Catalogue** tab searches and refreshes an incrementally cached, public
MusicBrainz discography (including recordings you do not own). The **Graph** tab
explores the same typed artist, work, recording, release and release-group
relationships with independent node-type filters and a downloaded-only view.
Its locally bundled Canvas graph supports draggable spring physics, soft
connectivity-based layers, mouse-wheel zoom, node lookup, and bounded views up
to the available neighborhood count (with a 10,000-node safety ceiling). The last
view and Obsidian-style force settings persist locally per browser and user.

Catalogue has four URL-addressable sections: **Library / cache search**,
**Cache status**, **Language**, and **Audio analysis**. Old Language bookmarks
continue to work. Only the visible section loads/polls its workspace.

The **Album** tab starts with families containing at least three open tracks.
Use **Small albums** for pairs and **Singles** to review isolated recordings
once each. Preview and confirm assignments before the worker retags music
at its existing stable path. The Album tab and family rows show live progress.
Finished songs leave open views automatically. Choosing a different recording
ID explicitly changes that ID. Album changes have individual undo snapshots.

Artwork defaults to the selected edition’s cover. Choose **Fill missing covers
only** or **Keep existing artwork** below Validate Album to change that policy.
Manual pins survive all three policies. In **All families including assigned**,
reapply one edition or review artwork for all assigned albums. Artwork-only
changes have no separate undo and can invalidate older undo snapshots.
Automatic album preferences require an explicit per-source opt-in.

**One-time migration required before bulk album corrections to legacy files.**
See [Catalogue, Graph, albums, and NixOS path migration](docs/catalogue-graph-albums.md).
Back up importer state, actual music, and Navidrome's own database, then run the
move-only migration with the importer and Navidrome stopped. Verify that the
Navidrome scan preserves song IDs and playlist/rating history before acknowledging
and enabling album corrections. Do not attempt the migration with the old image.

### Clear album assignments for one library

Use an image that includes this tool. Stop the importer and run the tool with
the app's state and library mounts. Replace `admin` with the importer user.
Both modes require exclusive access to `instance.lock` and refuse an
unfinished stable-path migration.

```sh
docker compose stop ingestor
docker compose run --rm --no-deps ingestor python /app/tools/clear_albums.py --user admin --dry-run
```

Check `to_clear`, the locked, busy and unsafe skip counts, and `backup_bytes`.
The default is a dry run. Only use `--apply` to clear **all eligible assignments
for this user**. The tool checks the files again on each run.

```sh
docker compose run --rm --no-deps ingestor python /app/tools/clear_albums.py --user admin --apply
docker compose start ingestor
```

For a local installation, run `python tools/clear_albums.py --user admin --dry-run`
in the project environment with `INGESTOR_STATE_DIR` and `NAVIDROME_LIB_DIR`
set to the app's paths. Replace `--dry-run` with `--apply` after reviewing the counts.

Each change keeps the same UUID path and encoded audio, removes release tags,
and updates Beets. Run a Navidrome quick scan afterwards. Cleared recordings
return to unassigned Album review. Any matching **No Album Found** decision
still applies.

Keep the printed change IDs. The tool saves each original file at
`<state>/album-undo/<user>/<change_id>/previous.opus`. Use **Undo** in Album
history while the track is unchanged. For older entries, submit the user and
change ID to `POST /api/catalogue/album-undo` as
`{"user_id":"admin","change_id":"<change_id>"}`. Changes commit one at a time.
After an interruption, restart the importer to recover the in-flight job.
Completed changes remain in place. Stop the importer again and repeat the dry
run to review the remaining assignments.
