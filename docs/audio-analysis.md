# Automatic audio enrichment

The importer automatically analyzes approved, available music in its permanent
UUID-based Opus slot. This includes the existing backlog, new MusicBrainz
approvals, and tracks approved with their original source metadata. Temporary
"Waiting for approval" downloads are excluded. No second review, field editor,
album-pass workflow, or personal rating generator is introduced.

## What is filled

| Field | Source | File tag |
| --- | --- | --- |
| BPM | Local Essentia rhythm analysis | `BPM` |
| Musical key | Local Essentia major/minor key analysis | `INITIALKEY`, e.g. `Cm` |
| Genre | MusicBrainz recording, selected non-compilation release/group, local classifier, then cautious single-artist fallback | Multivalue `GENRE` |
| Soundtrack origin | Explicit supported MusicBrainz tags/types, scoped relationships and specific approved title markers | Context labels in `GENRE`, plus `SOUNDTRACK_CONTEXT` |
| Energy | Local model's estimated energetic character, 0–1 | `ENERGY` |
| Danceability | Local danceable-class score, 0–1 | `DANCEABILITY` |
| Mood | Up to three supported local mood labels | Multivalue `MOOD` |
| Instrumental character | Local instrumental-class score, 0–1 | `INSTRUMENTALNESS` |

These are estimates with provenance, not guarantees. A track with weak beat
evidence, a changing key, too little audio, or an uncertain genre can have empty
fields. Silence does not become zero-valued music features. Energy is explicitly
not Spotify's proprietary energy score or a loudness measurement.

The model's temporary internal features are discarded; no embeddings are saved
in the files, SQLite, HTTP responses or sidecar files. Named genre/mood classifier
scores, model versions and analysis windows are retained as ordinary results for
inspection and later data work. The user's stars remain in Navidrome; neither
that database nor any file rating tag is modified.

### Anime, games, films and ordinary music

Supported labels are **Anime**, **Video Game Soundtrack**, **Film Soundtrack**,
and the less specific **Soundtrack**. They accompany style genres such as rock,
electronic or orchestral, so existing genre filters can find both style and origin.
Only the approved recording and its explicitly assigned release/group contribute
context. Unselected compilations, a composer's other soundtrack credits, source
playlist names, and an audio model's `film`/`game` themes are not evidence of origin.

MusicBrainz may lack origin evidence. Such music remains **Origin unclassified**;
it is not falsely labelled "normal" or "not a soundtrack". A generic OST title
does not identify whether the work is a game, anime or film. The engine cannot
reliably discover a franchise from its sound alone.

## Automatic processing and recovery

An independent worker discovers eligible tracks on startup, after normal jobs
complete, and periodically. It copies one file to a private working directory
and verifies the snapshot against the current asset digest. Only that snapshot
is analyzed. There is one analysis process, using a lower CPU priority and one
available CPU. See [engine details](audio-analysis-engine.md) for the 180-second
sampling budget and the exact fixed models.

Acoustic results use an encoded-audio packet SHA-256 plus the engine version.
Changing comments, artwork, title or album does not change those packets.
Consequently, a later retag, album reassignment or undo reuses the expensive local
measurements, refreshes the selected metadata context, and reapplies the managed
tags. Replacing the actual audio or upgrading the analysis policy triggers new
inference. Schema upgrades preserve existing audio and create the new queue/cache.

MusicBrainz requests use the same shared **background** priority and provider
cooldowns as catalogue work; live searches retain priority. Public genre/context
metadata has its own persistent cache. Its failures do not discard local audio
measurements. Partial metadata is retried automatically, and successful results
are checked again after 90 days or a metadata-policy upgrade. A shared recording
or release lookup can be reused by other tracks/libraries without sharing their
private track list or user decisions.

Small tag publications run through the existing serial file worker, after due
user work. They only reserve a track when the normal queue is available. The
publisher verifies the current identity and asset before replacing the file,
keeps its existing UUID path, uses a fresh modification time, updates the integrity
fingerprint and refreshes Beets' derived metadata. The encoded Opus audio is not
re-encoded. A durable before/after journal resumes interrupted publication.
Shutdown waits for active file writers before releasing the process lock.

External file changes are not overwritten. Read/inference failures retry with
bounded backoff and appear on the Analysis page; they do not mark the music itself
as failed or unavailable. Model setup failures pause analysis and retry without
blocking approval. Retry actions are scoped to the selected library. Source
cancellation/deletion keeps its normal semantics, and analysis never resurrects
an ignored track.

## Interface and API

Catalogue contains **Library / cache search**, **Cache status**, **Language**,
and **Audio analysis**. They have direct URLs, preserve Back/Forward navigation,
and only poll when visible. Existing `/libraries/<user>/language` bookmarks
canonicalize to `/libraries/<user>/catalogue/language`.

Analysis shows counts, runtime/model readiness, track names, feature values,
pending MusicBrainz enrichment and errors. Results are paginated on the server;
filters apply before pagination. No whole-library audio data or model computation
is loaded by opening the page.

`GET /api/audio-analysis?user_id=admin&page=1&page_size=50&status=all&q=`
returns bounded results (maximum 200 per page), global counts for that user and
the engine state. `POST /api/audio-analysis/retry` accepts `user_id` and optional
`track_id`; it never rerates or edits a field manually. The administration API
continues to require the project's authenticated reverse proxy.

## Deployment and Navidrome

Rebuild or update the importer image normally. The standard image targets
Linux x86-64. The worker installs the pinned isolated Essentia runtime in
persistent state when analysis first needs it. No API keys or activation button
are needed. First use requires internet access and room for the runtime as well
as about **25 MB** of hash-verified model weights in
`<state>/audio-analysis/models`. Keep the existing persistent state volume. Analysis of a large backlog takes background
CPU time; the UI reports progress without promising an unmeasured duration.

`AUDIO_ANALYSIS_ENABLED=true` is the default. Operators can disable the worker
with `false`; already written tags stay in the files. For non-container installs,
point `AUDIO_ANALYSIS_PYTHON` at the pinned separate environment described in the
engine documentation. An incompatible/missing runtime is reported explicitly.

Navidrome's standard mappings recognize BPM, genre, mood and initial key. Its
normal next scan sees the tag changes. To use the extra numeric scores and origin
as custom Navidrome fields, merge the entries in
[`audio-analysis-navidrome.toml`](audio-analysis-navidrome.toml) into the
**Navidrome** configuration and run one full scan after that configuration change.
Do not replace an existing configuration wholesale. The importer does not have
access to, or change, the Navidrome server configuration itself.

Feishin can only display/filter fields its version supports. Custom Navidrome
tags make smart-playlist rules possible; they do not create arbitrary standard
Feishin columns. All requested values remain available on the importer's own
Analysis page and in the Opus tags/API.

## Verification

Tests cover backlog discovery, user separation, pagination/filtering, queue
priority, stale results, audio-cache reuse, metadata failure/retraction, file-tag
preservation, external edits, cancellation and before/after-rename recovery.
Real model inference verifies a generated 120 BPM C-major fixture without
changing its bytes. Real Navidrome 0.65.0 scans verify the same song ID and no
missing file after publication, and confirm standard/custom feature imports.
Beets refresh in that integration test uses the real local metadata library.

References: [MusicBrainz API](https://musicbrainz.org/doc/MusicBrainz_API),
[Navidrome custom tags](https://www.navidrome.org/docs/usage/customtags/), and
[Navidrome 0.65.0 tag mappings](https://github.com/navidrome/navidrome/blob/v0.65.0/resources/mappings.yaml).
