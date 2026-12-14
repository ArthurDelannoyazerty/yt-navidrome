# Local audio analysis engine

Automatic enrichment uses a separate CPU process. Approval, album selection,
downloading and the API do not import TensorFlow. The slim image contains the
pinned requirements but not the large Essentia/TensorFlow wheel. When eligible
analysis work first exists, the worker installs and smoke-tests the isolated
environment in `<state>/audio-analysis/runtime/pinned-*`. It survives container
replacements and is reused when the requirements and Python/platform ABI match.
An incomplete installation is recovered; an incompatible cached environment
is repaired. No install occurs when analysis is disabled or no work is queued.
The first installation needs internet access and sufficient persistent SSD
space. Existing models and database results are retained. The wheel archive
is not retained in the uv cache. Prior versioned runtimes remain available for
image rollback and can be removed manually when the corresponding image is
no longer used.

`AUDIO_ANALYSIS_PYTHON` can explicitly point to another environment installed
from `requirements-audio-analysis.txt`. Remove an explicit obsolete
`/opt/audio-analysis/bin/python` override to use the managed default.

The official `essentia-tensorflow==2.1b6.dev1389` release has CPython 3.13 Linux
**x86-64** wheels. The managed installation deliberately requires wheels rather than
silently trying a source build. An ARM Linux image requires a separately built,
compatible Essentia/TensorFlow runtime; the standard image and CI target x86-64.
NumPy and the other dependencies are pinned separately from beets.

## Models and measurements

The five fixed model files are downloaded automatically on first use to
`<state>/audio-analysis/models`. Their combined size is **24,956,754 bytes**.
The exact URLs, byte sizes, class order, graph nodes and SHA-256 checksums live in
[`src/audio_analysis_models.json`](../src/audio_analysis_models.json).

| Field | Calculation | Meaning and limits |
| --- | --- | --- |
| BPM | Essentia `RhythmExtractor2013`, multifeature, 44.1 kHz | A single tempo estimate, 40–250 BPM. Half/double-tempo ambiguity is still possible. Low beat confidence or conflicting sample estimates leaves BPM empty. |
| Musical key | Essentia `KeyExtractor`, 36-bin HPCP, default `bgate` profile | Major/minor global-key estimate. Low correlation or disagreement leaves the key empty; modulating or atonal music need not have one useful global key. |
| Genre fallback | `mtg_jamendo_genre-discogs-effnet-1` | Up to three genre labels scoring at least 0.20. Public MusicBrainz metadata takes precedence in the enrichment layer. An uncertain classifier may produce no genre. |
| Mood | `mtg_jamendo_moodtheme-discogs-effnet-1` | Up to three mood labels scoring at least 0.25. Theme labels such as film, movie and game are excluded: they cannot establish the origin of a soundtrack. |
| Energy | The same mood model's `energetic` score | A score from 0 to 1 for an energetic musical character. This is not integrated loudness, physical waveform energy, or Spotify's proprietary energy measure. |
| Danceability | `danceability-discogs-effnet-1` | Mean predicted score for the `danceable` class, 0 to 1. |
| Instrumental | `voice_instrumental-discogs-effnet-1` | Mean predicted score for the `instrumental` class, 0 to 1. Brief vocals or unusual vocal timbres can be missed. |

The four classification heads share a `discogs-effnet-bs1-1` feature extractor.
Its internal features stay in subprocess memory and are discarded. No embedding
vector is written to the files, database, API or a sidecar. Named genre and mood
scores are ordinary classifier results, not searchable embeddings.

Scores are estimates from trained models, **not calibrated probabilities of
correctness**. Their reliability depends on the music and differs by field.
Rhythm confidence is Essentia's raw beat confidence, and key strength is an HPCP
profile correlation; neither is a percentage. Thresholds, model versions,
sampling windows and feature definitions accompany the result as provenance.
No star rating is produced or changed.

## Resource bounds and privacy

The process restricts numerical libraries to one thread, requests lower CPU
priority, and uses one available CPU on Linux. The batch-one model avoids the
memory cost of a padded batch of 64. Analysis decodes at most **180 seconds**:
shorter files are processed in full; longer files use three 60-second windows
from the beginning, middle and end. Rhythm and key are measured separately in
each window, so joins between excerpts do not create artificial beats or key
changes. At least two thirds of usable windows must agree to publish either.
The result records the actual sampling strategy. Rare events outside sampled
windows can be missed.

FFmpeg produces bounded mono PCM only inside the worker. The original Opus file
is read, not transcoded or changed by inference. Files shorter than three seconds
and effectively silent samples retain empty features rather than fabricated
measurements. The parent supervises the subprocess, enforces an overall timeout,
and cancels its process group during shutdown.

Audio is never uploaded. Network access by this engine is limited to downloading
the five fixed official model files. Downloads use HTTPS, a pinned size/hash,
temporary files and atomic replacement. A failed or truncated download cannot
replace a cached model; startup recovers partial downloads. Hashes are rechecked
before every inference. A failed setup is reported on the analysis page and can
be retried without blocking approvals.

The encoded audio packet SHA-256 deliberately excludes tags and artwork. A new
title, album, genre or artwork therefore does not trigger another expensive
analysis; replacing the actual audio does. The parent additionally binds cached
results to `ENGINE_VERSION` and guards publication against identity/asset changes.

## Reproduce the real model test

From the repository root, with Python 3.13, `uv` and FFmpeg available:

```bash
uv venv --python 3.13 /tmp/ingestor-audio-runtime
uv pip install --python /tmp/ingestor-audio-runtime/bin/python \
  --only-binary=:all: -r requirements-audio-analysis.txt
/tmp/ingestor-audio-runtime/bin/python src/audio_analysis_engine.py prepare \
  --models-dir /tmp/ingestor-audio-models --output /tmp/ingestor-audio-prepare.json
AUDIO_ANALYSIS_TEST_PYTHON=/tmp/ingestor-audio-runtime/bin/python \
AUDIO_ANALYSIS_TEST_MODELS=/tmp/ingestor-audio-models \
REQUIRE_AUDIO_ANALYSIS=1 \
uv run pytest -q tests/test_audio_analysis_engine.py
```

The inference test generates a known C-major signal with 120 BPM clicks, runs the
real pinned models, checks the tempo/key, checks bounded finite classifier
outputs, and verifies that the audio file is byte-for-byte unchanged. It does
not claim a measured genre or mood accuracy on a real library. The normal unit
suite exercises cache identity, model-integrity failures, download recovery,
ambiguous rhythm/key handling and separation of mood from soundtrack context.

The command-line contract always writes bounded JSON to `--output` with
`schema_version: 1`, `mode`, `engine_version` and `ok`. `prepare` and `probe`
return `engine`; `analyze` returns `analysis`; `hash` returns `audio_sha256`.
Failures include `error`, `error_type`, `retryable`, and exit nonzero. `probe`
checks dependencies and inventories the cache without downloading weights.

## Upstream references and attribution

The models are by the Music Technology Group, Universitat Pompeu Fabra, with
Pablo Alonso credited in the model cards. Their upstream
[README](https://essentia.upf.edu/models/README.md) states CC BY-NC-SA 4.0;
the complete [upstream license file](https://essentia.upf.edu/models/LICENSE)
and model cards are authoritative for model reuse. Essentia itself is distributed
under AGPL-3.0. No pretrained binary is vendored in this repository.

- [Official Python runtime release](https://pypi.org/project/essentia-tensorflow/2.1b6.dev1389/)
- [Discogs-EffNet batch-one model card](https://essentia.upf.edu/models/feature-extractors/discogs-effnet/discogs-effnet-bs1-1.json)
- [Jamendo genre model card](https://essentia.upf.edu/models/classification-heads/mtg_jamendo_genre/mtg_jamendo_genre-discogs-effnet-1.json)
- [Jamendo mood/theme model card](https://essentia.upf.edu/models/classification-heads/mtg_jamendo_moodtheme/mtg_jamendo_moodtheme-discogs-effnet-1.json)
- [Danceability model card](https://essentia.upf.edu/models/classification-heads/danceability/danceability-discogs-effnet-1.json)
- [Voice/instrumental model card](https://essentia.upf.edu/models/classification-heads/voice_instrumental/voice_instrumental-discogs-effnet-1.json)
- [RhythmExtractor2013](https://essentia.upf.edu/reference/std_RhythmExtractor2013.html)
- [KeyExtractor](https://essentia.upf.edu/reference/std_KeyExtractor.html)
- [TensorflowPredictEffnetDiscogs](https://essentia.upf.edu/reference/std_TensorflowPredictEffnetDiscogs.html)
