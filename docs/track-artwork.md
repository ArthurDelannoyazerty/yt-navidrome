# Per-track artwork

Artwork is independent of artist spelling, recording identity and album. Songs in
the same album may have different embedded pictures. No Bandcamp provider or new
artist-name management is introduced.

## Use

New approvals, including Original source, prefer verified release/existing artwork
and fall back to the best cached or available YouTube thumbnail across associated
videos. Original source clears stale identity-dependent pictures, but a manually
pinned image is an explicit user choice and is reapplied. A newly merged video
schedules one artwork reconsideration without downloading its audio again.

Open **More > Artwork...** to compare candidates. **Find covers** refreshes known
source-video thumbnails without removing a pin. Select an image and preview its
framing, then **Use this image**. Uploading an image creates a preview only.
**Auto-select** releases a manual override. Pins are per track, never per album.

Good square images are preferred within each source class; resolution and simple
sharpness evidence break ties. Small square images do not automatically outrank
large usable images. Ranking is a heuristic, not recognition of a semantically
correct cover. A uniform dark border revealing a large nearly square image may be
trimmed automatically. Landscape art otherwise retains its proportions. Fit on a
square pads without cropping; center cropping is an explicit previewed choice.
The uncropped, normalized image remains cached. Images are never stretched and
no shared cover.jpg is written into folders holding unrelated songs.

## Existing library

### Repair legacy shared covers

The permanent audio/<track-id>.opus layout is intentionally flat. Previous
versions of this adapter used Beets album.set_art(), whose default destination
was audio/cover.jpg. Multiple unrelated album rows could reference that same
file, causing both Navidrome folder-art overrides and incorrectly embedded
artwork. The adapter now fetches only exact MusicBrainz release artwork through
Cover Art Archive; it never consults Beets album.artpath, never writes an
album sidecar into the music directory, and detaches old Beets art references
without deleting their files. Verified artwork is stored in the content-addressed
state cache with an exact-release index under artwork/releases/; unavailable
releases have a 15-minute retry TTL, not a permanent negative cache. The
recording/release IDs, audio packets and permanent filenames are unchanged.

After upgrading, run **Maintenance > Repair shared covers** once for each
library if you have not already queued repairs. Existing queued jobs resume
with the faster path automatically. The action backs up conventional
audio/cover.{jpg,jpeg,png,webp} files, including detached/orphaned Beets paths,
under artwork/legacy-shared/<user>/. Only a managed flat audio folder
containing registered audio is eligible; unrelated filenames, directories and
symlinks are not touched. On startup, pending repair libraries also get this
cheap sidecar cleanup. The action queues idle tracks with legacy automatic
album art or unverified release artwork. Manually pinned covers and verified/source
covers are skipped. The repair never recaptures a potentially incorrect image
as new evidence. It prefers a verified exact-release cover. Where a legacy
image digest is shared by different release IDs, a linked source-video cover
can be used if the release has no art. A shared digest is only a suspicion:
if there is no independent replacement, the old bytes stay intact and Activity
reports a warning. Re-run the action for busy tracks or unresolved cases.
The old candidates remain available for explicit manual selection.

### Bulk performance and Navidrome

Repair jobs stay durable and lower priority than interactive operations.
Four bounded cache-only readers prepare a window of 16 jobs, interleaving
release groups. They use the exact-release front-1200 Cover Art Archive
endpoint, a per-release download lock, the shared provider clocks and
Retry-After handling. Release groups reuse cached image bytes/rendering;
temporary provider failures defer rather than masquerade as absent art.
The serial worker only claims prepared jobs, so network waits do not occupy
the file writer. Already-correct, pinned and unresolved covers skip staging,
full-file hashing (when the existing stat still matches), Beets and file
publication entirely. Actual changes use a verified staged copy and the
existing recovery journal, a lightweight local Beets refresh, and preserve
the completed audio-analysis revision when applicable. No extra inter-job
network sleep is needed for these local publications.

The actual front cover belongs in each Opus file's METADATA_BLOCK_PICTURE
comment. A single shared cover.jpg is inappropriate in this flat directory.
Navidrome normally prefers folder cover.*, folder.* and front.* for album
artwork; setting CoverArtPriority and DiscArtPriority to embedded avoids
that ambiguity. Per-track cover art reads embedded pictures when enabled.
See https://www.navidrome.org/docs/usage/artwork/. No Navidrome configuration
is modified by the importer; rescan/reprocess its artwork separately.



**Maintenance > Fill missing covers** queues idle playable tracks without an
embedded picture, retaining existing covers and manual choices. Busy/pending
tracks can be handled after their operation finishes. No audio is downloaded or
re-encoded. Navidrome needs to rescan changed files; a client's choice to display
album artwork instead of per-track artwork is outside this application's control.

An individual cover can be changed while metadata approval is pending: the
current playable file changes, but the pristine candidate, approval token and
choices remain intact. A pinned image is reused when metadata is later approved.
Failed cover jobs can be retried through the existing Retry control.

## Safety and limits

Candidates, source, dimensions and selections are user/track-scoped. Normalized
JPEG images are cached by content hash; a cached cover remains usable after the
video disappears. Disabled audio download URLs can still contribute public
thumbnails. An origin that was removed/ignored is not an automatic thumbnail
source, while a manually chosen cached image stays pinned.

Updates use a verified staged copy, atomic file replacement and a durable receipt.
External hash changes are refused. Crashes after replacement can finish syncing
without fetching or rendering the image again. Audio packets, descriptive tags,
source comments and pending metadata approvals are preserved. Missing/corrupt
pinned artwork causes an explicit error instead of silently losing the choice.

Gallery/image GETs read local data only. Remote image fetching is restricted to
fixed YouTube thumbnail hosts and validated video paths, with redirects disabled,
timeouts, byte limits and the existing shared provider limiter. Arbitrary remote
image URLs are not accepted. Uploads are limited to still JPEG/PNG/WebP, 8 MiB and
20 megapixels. SVG/animation is rejected. Discovery considers at most 50 videos,
two usable variants per video, and a maximum of 120 candidates per track.

Provider failures are warnings, not reasons to reject otherwise valid new audio.
If no usable image exists, a placeholder/current image remains and manual upload
is available. Schema v7 adds image tables after backing up older databases; schema
migration itself does not rewrite audio files.
