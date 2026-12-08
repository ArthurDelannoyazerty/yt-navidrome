# Navidrome song IDs and missing-file diagnosis

## What stays stable

This analysis targets upstream **Navidrome 0.65.0**, the latest published release
checked on 2026-12-08. Its normal scanner saves an existing media file by the
combination **library ID + path**, then reuses that row's `id`. The same song can
receive different title/artist tags, a MusicBrainz recording ID, or a new album
assignment without becoming a new Navidrome song.

There are four separate identifiers:

| Identifier | Meaning | Expected behavior when approving tags or selecting an album |
| --- | --- | --- |
| Importer UUID in `audio/<uuid>.opus` | Logical local track and permanent filename | Retained for an ordinary edit |
| Navidrome `media_file.id` | Song ID used by Navidrome clients and personal state | Retained at the same path in the same library |
| Navidrome `media_file.pid` | Metadata-derived identity used to recognize moves | Can change with the tags; this alone is not lost song identity |
| MusicBrainz recording/release IDs and Navidrome album ID | Recording identity, exact edition, and album grouping | May change according to the approved action |

`Bridge.finalize()` publishes to the same `audio/<track-id>.opus` slot using an
atomic replacement, without Beets' numbered-path fallback. Album assignment
updates that path and refreshes the existing Beets item without moving it.
Undo restores byte-identical backed-up tags with a fresh publication modification
time, so Navidrome's quick scanner notices the restored album without a full scan.
The earlier Navidrome 0.64.0 migration re-encoded internal IDs once; that is
separate from ordinary metadata edits on 0.65.0.

**Intentional deduplication is an exception.** When a newly approved recording
already has a canonical local copy, `commit_existing_identity()` transfers its
origins and importer playlist memberships to that copy. Cleanup removes the
redundant published file. Its previously scanned Navidrome row can then appear
in Missing Files; the canonical copy keeps its existing song ID. The importer
does not automatically merge Navidrome-only favorites, ratings, play counts or
manually created playlist references from the redundant row. Explicit deletion,
source purge, identity splits, library moves and migration are also different
operations from ordinary retagging.

Upstream implementation references:

- [Save by library and path; mark missing](https://github.com/navidrome/navidrome/blob/v0.65.0/persistence/mediafile_repository.go)
- [Reuse the matching row ID](https://github.com/navidrome/navidrome/blob/v0.65.0/persistence/sql_base_repository.go)
- [Persistent ID configuration and move/retag behavior](https://www.navidrome.org/docs/usage/configuration/persistent-ids/)
- [Navidrome 0.64.0 ID-format migration](https://github.com/navidrome/navidrome/releases/tag/v0.64.0)

## Why all missing files get a new disappearance time

In Navidrome 0.65.0, `MarkMissing()` writes `updated_at = time.Now()` for every
supplied missing row, including rows already marked missing. The scanner can
encounter those same absent files again whenever it reprocesses their folder.
The Missing Files screen displays `updatedAt` as the disappearance time.

For this importer's flat `audio/` folder, approving a present song changes a file
in the same directory and can cause the same old missing rows to be encountered
again. Their displayed times advance together even when their IDs, paths and
count stay identical. That timestamp is therefore **not a reliable first-seen
time for the loss**. It does not by itself show that the just-approved song was
lost, or establish which operation originally removed the file.

Purging missing entries removes those rows from Navidrome. It does not prevent
later duplicate consolidation/deletion from producing other missing rows. The
same filenames genuinely returning after a successful purge would need scan
logs, database history or evidence that the files were registered again; the
timestamp behavior alone does not establish that they are the same purged rows.

References:

- [Folder scan and repeated missing detection](https://github.com/navidrome/navidrome/blob/v0.65.0/scanner/phase_1_folders.go)
- [Missing Files uses updatedAt](https://github.com/navidrome/navidrome/blob/v0.65.0/ui/src/missing/MissingFilesList.jsx)

## Identify the music behind UUID filenames

Navidrome already retains song titles and artists for missing rows. Run its
read-only listing command with the same configuration/data directory as your
server (or inside its container):

```sh
navidrome missing list --format json
```

The output includes the actual Navidrome song ID, library ID, title, album,
artist and path. See the [official missing-file CLI documentation](https://www.navidrome.org/docs/usage/admin/cli/missing/).

The importer also includes a standard-library-only read-only tool. It can look
up a UUID or path in the importer database, even after a merge/deletion, when
the corresponding receipts/history are still retained:

```sh
python /app/tools/navidrome_audit.py lookup \
  --importer-db /data/state/ingestor.sqlite \
  --user YOUR_IMPORTER_USER \
  audio/11111111-1111-4111-8111-111111111111.opus
```

Supply several paths on the same command to diagnose the whole list. This tool
does not download anything, purge rows, repair files, initialize databases, or
change either application's schema. SQLite opens with `mode=ro` and
`query_only=ON`; committed WAL changes are included. A separate report JSON is
written only if you request `--output`; existing files are never overwritten.

The report distinguishes `CURRENT_TRACK`, `MERGED_INTO_TRACK`,
`MERGED_INTO_DELETED_TRACK`, `DELETED_BY_IMPORTER`, `HISTORICAL_ASSET`, `HISTORY_ONLY`, and
`NO_RETAINED_HISTORY`. It labels whether a title came from the original record,
deletion receipt, identity history, or canonical merge target. A canonical
target's title is evidence about the surviving track, not an invented title for
the old source. Chained merges are followed within the selected user only.
The latest whole-track receipt distinguishes a deletion from a merge; a partial
origin transfer does not imply that the entire source track was merged. If the
canonical target was subsequently deleted, or only a reassigned historical
asset remains, its retained title has a separate provenance label.
`CURRENT_TRACK` reports stored importer state; it does not prove that the file
exists at the Navidrome container's mount path.

If both databases are readable from the same host, combine the missing list
with importer history. Paths below are placeholders for your real mounts; do not
copy just an active SQLite main file while omitting its WAL:

```sh
python /app/tools/navidrome_audit.py missing \
  --navidrome-db /path/to/navidrome.db \
  --library-id 1 \
  --importer-db /data/state/ingestor.sqlite \
  --user YOUR_IMPORTER_USER
```

Use the correct numeric Navidrome library ID and the corresponding importer
user. These are separate namespaces; the tool requires both explicitly when
correlating records. Without `--importer-db`/`--user`, `missing` just lists
Navidrome's retained metadata and can cover all libraries.

## Verify every currently available song on your server

Source inspection and synthetic integration tests establish expected behavior;
they do not read your production database. To check the actual library, capture
a baseline after a completed scan, perform the approval/album pass, let the
next scan finish, then compare:

```sh
python /app/tools/navidrome_audit.py snapshot \
  --navidrome-db /path/to/navidrome.db --library-id 1 --output before.json

# Approve tags or change albums, then wait for Navidrome's scan to complete.

python /app/tools/navidrome_audit.py snapshot \
  --navidrome-db /path/to/navidrome.db --library-id 1 --output after.json

python /app/tools/navidrome_audit.py compare before.json after.json
```

Omit `--library-id` from both snapshots to check all libraries. The comparison
rejects mismatched scopes and empty baselines. It checks every previously
available song, reports changed IDs, newly missing songs and removed rows,
and returns exit code **1** for any of those continuity failures (**0** for a
successful check, **2** for invalid input). Retained IDs at moved paths are
listed separately. Metadata PID changes with the same song ID are counted as
retained; old missing entries whose timestamps merely changed are not new
losses. Intentional merges/deletions are still reported, so the operator can
verify their receipts rather than silently excluding them.

Snapshots are ordinary JSON and contain names, paths and IDs, not audio. Keep
the before/after reports if you want to compare later runs. Use a new output
filename for each capture.

## Repeatable verification

`tests/test_navidrome_audit.py` covers read-only connections, live WAL visibility,
user boundaries, retained deletion/merge history, duplicate detection and ID
comparison. `tests/test_navidrome_integration.py` is an optional integration
test against a supplied real Navidrome executable, using only generated audio,
fixture MusicBrainz data and isolated temporary databases. It never uses the
production library or downloads an executable itself.

```sh
NAVIDROME_BINARY=/path/to/navidrome \
  uv run pytest -q tests/test_navidrome_integration.py
```

The local suite skips this optional test when no binary is supplied. CI installs
the checksum-pinned 0.65.0 binary and runs the integration as a required part of
the Python suite. The fixture verifies two independently imported songs through
queued publication/approval, reapproval, two album assignments and byte-exact
undo; quick scans preserve both song IDs and produce no missing rows. Remote
metadata is fixture data, while the pipeline, Beets, files and scanner are real.

Run the integration against the Navidrome version being deployed as well as
running the normal pinned Beets and frontend suites. It uses isolated default
PID settings; production snapshots verify your actual server configuration.
