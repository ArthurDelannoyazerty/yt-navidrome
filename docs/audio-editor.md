# Local audio editor

In **Catalogue > Audio editor**, search an existing available track, select it,
and drag the region you want to remove on the waveform. Use + / −, Fit, Zoom
selection and the scroll slider to inspect the cut. Start/end in seconds accept
millisecond precision. Click on the waveform to seek, or use the playhead
buttons. Play selection and Preview cut audition the original stream; Preview
cut is an approximate browser seek across the selection, not an encoded draft.
Remove selection asks for confirmation, then the serial worker publishes it.
The next waveform reflects the shortened recording. Undo last cut restores
the preceding encoded audio from its verified backup.

Only idle, verified mono/stereo Opus files in their permanent library slot
are eligible (0.1 seconds to two hours). A cut must leave at least 0.1 seconds.
No library-wide scan, source lookup, re-download or identity matching occurs.
The waveform is a compact min/max envelope at approximately 10 ms resolution,
coarser for long tracks; the actual edit uses millisecond/48 kHz sample
boundaries. On-demand previews are seekable Opus packet copies without artwork
or other tags. These temporary files never enter the Navidrome music folder.

## Audio and metadata integrity

An arbitrary middle cut needs one high-quality local Opus encode (96 kbps VBR
mono / 192 kbps VBR stereo). There is no automatic fade or crossfade; the
specified interval is removed. Repeated cuts are separate encodes; Undo
restores the prior encoded packets without another encode. Original artwork
and all descriptive comments (including MusicBrainz IDs and discovery/source
links) are copied exactly, not resized or downloaded. Ordinary LRC timestamps
inside the deleted interval are removed, subsequent timestamps shift earlier.
Plain lyrics are retained; unsupported synchronized lyrics and old chapter/cue
timing are omitted from the edited copy with a warning and retained in the
original backup. Duration tags, stale acoustic tags and old loudness are
invalidated. R128/true peak are measured with the existing policy before
publication. The automatic audio-analysis worker reanalyzes only the changed
track (using its packet-keyed cache if available). Other tracks and manual
artwork preferences are untouched.

The track ID, current asset ID, origin, permanent filename, recording and
release IDs, dates, source memberships and playlists remain unchanged.
Beets refreshes its existing item using a local-only read after the atomic
swap; the current asset hash, size and mtime and final receipt commit together.
Navidrome sees the changed duration and audio on its ordinary next scan;
the importer does not edit Navidrome's DB or trigger a global rescan.
Navidrome song/album ID continuity is covered by the real scanner regression.

## Recovery and undo

Every cut preserves the exact pre-edit Opus file in state under
audio-editor/backups/<library>/<track-id>/<operation>.opus, outside the
published library. A reviewed asset revision, before/after hashes, and a
durable staged publication journal prevent stale selection or double cuts
after restart. Until a published change's Beets/asset synchronization
finishes, the track stays reserved and the same job retries the commit.
Undo validates the current encoded packet hash and unchanged asset, restores
the previous packets, keeps current descriptive metadata and restores the
original supported timed lyrics/chapters. If timing was independently edited
after the cut, Undo refuses to overwrite it. Subsequent metadata-only changes
that keep the same asset do not prevent Undo. Explicit source/asset
replacement disables old undo history; old backups remain available for
manual recovery until the logical track is deleted. A track deletion or
exclusive source purge removes its editor backups and preview files. Preview
files are evicted lazily when stale or over the per-library cache budget.

No changes are applied to an existing library simply by deploying this tab.
