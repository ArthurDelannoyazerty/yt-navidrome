"""Isolated, read-only CPU analysis of already-approved audio.

The API may import the manifest/status/hash helpers without loading NumPy or
TensorFlow. Run inference in the dedicated interpreter, never in the API thread.
Models are official MTG artifacts, pinned by SHA-256. Audio never leaves the
machine. Intermediate neural features exist only in this subprocess's memory.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

ENGINE_VERSION = "essentia-discogs-v1"
RUNTIME_VERSION = "2.1b6.dev1389"
MANIFEST_PATH = Path(__file__).with_name("audio_analysis_models.json")
MAX_ANALYSIS_SECONDS = 180.0
MIN_AUDIO_SECONDS = 3.0
SAMPLE_RATE = 44100
MODEL_SAMPLE_RATE = 16000
GENRE_THRESHOLD = 0.20
MOOD_THRESHOLD = 0.25
MIN_BPM_CONFIDENCE = 1.5  # Essentia's raw beat confidence, not a probability.
MIN_KEY_STRENGTH = 0.60  # HPCP/profile correlation, not a probability.

# Jamendo's theme labels (e.g. "game", "film") describe musical suitability,
# not the work's origin. They must never become OST provenance or mood tags.
MOOD_LABELS = frozenset({
    "calm", "cool", "dark", "deep", "dramatic", "dream", "emotional",
    "energetic", "epic", "fun", "funny", "groovy", "happy", "heavy",
    "hopeful", "inspiring", "love", "meditative", "melancholic", "motivational",
    "party", "positive", "powerful", "relaxing", "romantic", "sad", "sexy",
    "soft", "upbeat", "uplifting",
})
GENRE_NAMES = {
    "acidjazz": "acid jazz", "alternativerock": "alternative rock",
    "bluesrock": "blues rock", "bossanova": "bossa nova", "classicrock": "classic rock",
    "darkambient": "dark ambient", "deephouse": "deep house",
    "drumnbass": "drum and bass", "easylistening": "easy listening",
    "hardrock": "hard rock", "hiphop": "hip hop", "instrumentalpop": "instrumental pop",
    "instrumentalrock": "instrumental rock", "jazzfusion": "jazz fusion",
    "newage": "new age", "newwave": "new wave", "popfolk": "pop folk",
    "poprock": "pop rock", "postrock": "post-rock", "punkrock": "punk rock",
    "rnb": "r&b", "rocknroll": "rock and roll", "singersongwriter": "singer-songwriter",
    "triphop": "trip hop", "worldfusion": "world fusion",
}


class ModelUnavailable(RuntimeError):
    """Transient model preparation failure; retry in the background."""


@functools.lru_cache(maxsize=1)
def manifest():
    value = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if value.get("schema_version") != 1 or value.get("version") != ENGINE_VERSION:
        raise RuntimeError("Unsupported audio analysis model manifest")
    roles = set()
    for model in value["models"]:
        url = urlsplit(model["url"])
        filename = model["filename"]
        if (url.scheme != "https" or url.netloc != "essentia.upf.edu"
                or not url.path.startswith("/models/") or url.query or url.fragment
                or Path(filename).name != filename or not filename.endswith(".pb")
                or not re.fullmatch(r"[a-f0-9]{64}", model["sha256"])
                or not 0 < model["bytes"] <= 32 * 1024 * 1024
                or model["role"] in roles):
            raise RuntimeError("Invalid audio analysis model manifest")
        roles.add(model["role"])
    if roles != {"features", "genre", "mood", "danceability", "instrumental"}:
        raise RuntimeError("Incomplete audio analysis model manifest")
    return value


def model_status(models_dir):
    """Cheap, read-only inventory. Inference rechecks all hashes before use."""
    directory = Path(models_dir)
    models = manifest()["models"]
    installed = 0
    for model in models:
        path = directory / model["filename"]
        try:
            installed += int(path.is_file() and not path.is_symlink()
                             and path.stat().st_size == model["bytes"])
        except OSError:
            pass
    ready = installed == len(models)
    return {
        "available": ready, "status": "ready" if ready else "models_pending",
        "version": ENGINE_VERSION, "installed": installed, "total": len(models),
        "download_bytes": sum(m["bytes"] for m in models),
        "message": ("Local models are installed; checksums are verified before inference."
                    if ready else "Models download automatically in the background on first use."),
    }


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class _ModelRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != "https" or parsed.netloc != "essentia.upf.edu":
            raise ModelUnavailable("Refused model download redirect outside the official host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(model, directory):
    destination = directory / model["filename"]
    fd, temporary = tempfile.mkstemp(prefix=".model-", dir=directory)
    try:
        request = urllib.request.Request(model["url"], headers={
            "User-Agent": "yt-navidrome-audio-analysis/1 (https://github.com/ArthurDelannoyazerty/yt-navidrome)",
        })
        opener = urllib.request.build_opener(_ModelRedirect())
        digest, received, started = hashlib.sha256(), 0, time.monotonic()
        with os.fdopen(fd, "wb") as handle:
            with opener.open(request, timeout=30) as response:
                while chunk := response.read(256 * 1024):
                    received += len(chunk)
                    if received > model["bytes"] or time.monotonic() - started > 300:
                        raise ModelUnavailable("Model download exceeded its pinned size or time limit")
                    digest.update(chunk)
                    handle.write(chunk)
            if received != model["bytes"] or digest.hexdigest() != model["sha256"]:
                raise ModelUnavailable("Official model download did not match its pinned SHA-256")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except (OSError, urllib.error.URLError) as exc:
        raise ModelUnavailable(f"Could not prepare audio model {model['name']}: {exc}") from exc
    finally:
        Path(temporary).unlink(missing_ok=True)


def ensure_models(models_dir):
    """Install the exact allowlisted models once; never accept unchecked weights."""
    directory = Path(models_dir)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A terminated download can leave a partial tempfile. With the shared
        # lock held, no live downloader owns one, so recovery is safe.
        for abandoned in directory.glob(".model-*"):
            if abandoned.is_file() or abandoned.is_symlink():
                abandoned.unlink()
        for model in manifest()["models"]:
            path = directory / model["filename"]
            if (path.is_file() and not path.is_symlink()
                    and path.stat().st_size == model["bytes"]
                    and _sha256(path) == model["sha256"]):
                continue
            _download(model, directory)
    return {m["role"]: directory / m["filename"] for m in manifest()["models"]}


def audio_hash(path, *, timeout=120):
    """Hash encoded audio packets, excluding Ogg comments and artwork.

    Retagging and album assignment leave this cache key unchanged. Replacing
    the actual audio invalidates it. This does not decode or re-encode audio.
    """
    source = _input_path(path)
    output = subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn", "-c:a", "copy",
        "-f", "hash", "-hash", "sha256", "-",
    ], capture_output=True, check=True, timeout=timeout)
    match = re.fullmatch(rb"SHA256=([a-fA-F0-9]{64})\s*", output.stdout)
    if not match:
        raise RuntimeError("FFmpeg did not return an audio packet SHA-256")
    return match[1].decode("ascii").lower()


def _input_path(value):
    path = Path(value)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Audio analysis requires an existing regular local file")
    return path.resolve()


def sample_windows(duration, maximum=MAX_ANALYSIS_SECONDS):
    """Bound work and memory without taking only a long track's introduction."""
    if not math.isfinite(duration) or duration <= 0 or duration > 31 * 86400:
        raise ValueError("Audio duration is invalid")
    if not math.isfinite(maximum) or not MIN_AUDIO_SECONDS <= maximum <= 600:
        raise ValueError("Analysis sample budget must be between 3 and 600 seconds")
    if duration <= maximum:
        return [(0.0, duration)]
    length = maximum / 3
    return [(0.0, length), ((duration - length) / 2, length), (duration - length, length)]


def _decode(path, start, duration):
    import numpy as np
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-ss", f"{start:.6f}", "-i", str(path), "-t", f"{duration:.6f}",
        "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-filter_threads", "1", "-f", "f32le", "-",
    ], capture_output=True, check=True, timeout=90)
    maximum_bytes = (int(duration * SAMPLE_RATE) + SAMPLE_RATE) * 4
    if len(result.stdout) > maximum_bytes or len(result.stdout) % 4:
        raise ValueError("FFmpeg returned an invalid audio sample")
    signal = np.frombuffer(result.stdout, dtype="<f4").copy()
    if not np.all(np.isfinite(signal)):
        raise ValueError("Decoded audio contains non-finite samples")
    return signal


def _configure_process():
    # These are worker-only settings: the web API and beets keep their own env.
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                 "NUMEXPR_NUM_THREADS", "TF_NUM_INTRAOP_THREADS", "TF_NUM_INTEROP_THREADS"):
        os.environ[name] = "1"
    os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"
    with contextlib.suppress(AttributeError, OSError):
        os.nice(10)
    with contextlib.suppress(AttributeError, OSError):
        cores = os.sched_getaffinity(0)
        if cores:
            os.sched_setaffinity(0, {min(cores)})


def _runtime():
    version = importlib.metadata.version("essentia-tensorflow")
    if version != RUNTIME_VERSION:
        raise RuntimeError(f"Audio analysis requires essentia-tensorflow {RUNTIME_VERSION}; found {version}")
    import essentia
    # This wheel emits "No network created" for every reset of its internal
    # inference graph. Errors still raise; avoid flooding the activity log with
    # hundreds of these expected graph-lifecycle messages per track.
    essentia.log.infoActive = False
    essentia.log.warningActive = False
    import essentia.standard as es
    for algorithm in ("TensorflowPredictEffnetDiscogs", "TensorflowPredict2D", "RhythmExtractor2013", "KeyExtractor"):
        if not hasattr(es, algorithm):
            raise RuntimeError(f"Audio runtime is missing {algorithm}; rebuild the audio-analysis environment")
    return es


def _scores(predictions, labels):
    import numpy as np
    array = np.asarray(predictions, dtype=np.float64)
    if array.ndim != 2 or not len(array) or array.shape[1] != len(labels) or not np.isfinite(array).all():
        raise ValueError("The audio classifier returned invalid predictions")
    values = array.mean(axis=0)
    if np.any(values < -0.00001) or np.any(values > 1.00001):
        raise ValueError("The audio classifier returned scores outside 0–1")
    return {label: round(float(np.clip(value, 0, 1)), 6) for label, value in zip(labels, values)}


def _top_labels(scores, threshold, *, allowed=None, limit=3):
    selected = [(name, value) for name, value in scores.items()
                if value >= threshold and (allowed is None or name in allowed)]
    return [name for name, _ in sorted(selected, key=lambda x: (-x[1], x[0]))[:limit]]


def _summarize_rhythm(estimates):
    valid = [(bpm, confidence) for bpm, confidence in estimates
             if math.isfinite(bpm) and math.isfinite(confidence)
             and 40 <= bpm <= 250 and confidence >= MIN_BPM_CONFIDENCE]
    if not valid:
        return None, max((c for _, c in estimates if math.isfinite(c)), default=0.0)
    center = statistics.median(bpm for bpm, _ in valid)
    agreement = [(bpm, c) for bpm, c in valid if abs(bpm - center) / center <= 0.08]
    if len(agreement) < math.ceil(len(estimates) * 2 / 3):
        return None, max(c for _, c in valid)
    value = sum(bpm * c for bpm, c in agreement) / sum(c for _, c in agreement)
    return round(value, 2), round(statistics.mean(c for _, c in agreement), 4)


def _summarize_keys(estimates):
    votes = {}
    for key, scale, strength in estimates:
        if (key not in {"A", "A#", "Bb", "B", "C", "C#", "Db", "D", "D#", "Eb", "E", "F", "F#", "Gb", "G", "G#", "Ab"}
                or scale not in {"major", "minor"} or not math.isfinite(strength)
                or strength < MIN_KEY_STRENGTH):
            continue
        votes.setdefault(f"{key} {scale}", []).append(strength)
    if not votes:
        return None, 0.0
    name = max(votes, key=lambda x: (len(votes[x]), sum(votes[x]), x))
    strength = round(statistics.mean(votes[name]), 4)
    return (name if len(votes[name]) >= math.ceil(len(estimates) * 2 / 3) else None), strength


def analyze(path, models_dir, *, maximum_seconds=MAX_ANALYSIS_SECONDS):
    import numpy as np
    import mutagen

    path = _input_path(path)
    audio = mutagen.File(path)
    if audio is None or not audio.info:
        raise ValueError("Audio duration could not be read")
    duration = float(audio.info.length)
    windows = sample_windows(duration, maximum_seconds)
    es = _runtime()
    models = ensure_models(models_dir)
    specs = {model["role"]: model for model in manifest()["models"]}
    result = {
        "bpm": None, "bpm_confidence": 0.0, "key": None, "key_confidence": 0.0,
        "energy": None, "danceability": None, "instrumental": None,
        "genres": [], "moods": [], "genre_scores": {}, "mood_scores": {},
        "warnings": [],
        "provenance": {
            "engine": ENGINE_VERSION, "runtime": "essentia-tensorflow " + RUNTIME_VERSION,
            "models": {role: model["name"] for role, model in specs.items()},
            "source_duration_seconds": round(duration, 3),
            "analyzed_seconds": 0.0,
            "sample_windows": [{"start": round(start, 3), "seconds": round(length, 3)}
                               for start, length in windows],
            "sampling": "full" if len(windows) == 1 else "beginning_middle_end",
            "definitions": {
                "energy": "MTG Jamendo 'energetic' classifier score (0–1); not loudness or Spotify energy",
                "danceability": "MTG danceable-class score (0–1)",
                "instrumental": "MTG instrumental-class score (0–1); may miss brief vocals",
                "bpm_confidence": "RhythmExtractor2013 multifeature confidence; not a calibrated probability",
                "key_confidence": "HPCP key-profile correlation; not a calibrated probability",
                "scores": "Track averages of local model predictions; estimates, not verified musical facts",
            },
            "thresholds": {"genre": GENRE_THRESHOLD, "mood": MOOD_THRESHOLD,
                           "bpm_confidence": MIN_BPM_CONFIDENCE, "key_strength": MIN_KEY_STRENGTH},
        },
    }
    if duration < MIN_AUDIO_SECONDS:
        result["warnings"].append("too_short_for_reliable_analysis")
        return result

    # Batch-one graph avoids the substantial RAM cost of padding to 64 patches.
    feature_model = es.TensorflowPredictEffnetDiscogs(
        graphFilename=str(models["features"]), input=specs["features"]["input"],
        output=specs["features"]["output"], batchSize=1, lastPatchMode="repeat",
    )
    classifier_models = {role: es.TensorflowPredict2D(
        graphFilename=str(models[role]), input=specs[role]["input"], output=specs[role]["output"],
    ) for role in ("genre", "mood", "danceability", "instrumental")}
    rhythm, keys, predictions = [], [], {role: [] for role in classifier_models}
    analyzed = 0.0
    for start, length in windows:
        signal = _decode(path, start, length)
        analyzed += len(signal) / SAMPLE_RATE
        if len(signal) < MIN_AUDIO_SECONDS * SAMPLE_RATE or float(np.sqrt(np.mean(signal.astype(np.float64) ** 2))) < 1e-5:
            continue
        bpm, ticks, confidence, _, _ = es.RhythmExtractor2013(method="multifeature", maxTempo=250)(signal)
        rhythm.append((float(bpm), float(confidence) if len(ticks) >= 4 else 0.0))
        key, scale, strength = es.KeyExtractor(sampleRate=SAMPLE_RATE, hpcpSize=36)(signal)
        keys.append((str(key), str(scale), float(strength)))
        sampled = es.Resample(inputSampleRate=SAMPLE_RATE, outputSampleRate=MODEL_SAMPLE_RATE)(signal)
        features = feature_model(sampled)
        if features.ndim != 2 or features.shape[1] != 1280 or not np.isfinite(features).all():
            raise ValueError("Audio feature extractor returned invalid internal features")
        for role, classifier in classifier_models.items():
            predictions[role].append(classifier(features))
        del features, sampled, signal
    result["provenance"]["analyzed_seconds"] = round(analyzed, 3)
    if not rhythm:
        result["warnings"].append("insufficient_audible_signal")
        return result
    result["bpm"], result["bpm_confidence"] = _summarize_rhythm(rhythm)
    result["key"], result["key_confidence"] = _summarize_keys(keys)
    scores = {role: _scores(np.concatenate(chunks, axis=0), specs[role]["classes"])
              for role, chunks in predictions.items()}
    result["energy"] = scores["mood"]["energetic"]
    result["danceability"] = scores["danceability"]["danceable"]
    result["instrumental"] = scores["instrumental"]["instrumental"]
    result["genre_scores"] = {GENRE_NAMES.get(name, name): value for name, value in scores["genre"].items()}
    result["mood_scores"] = {name: value for name, value in scores["mood"].items() if name in MOOD_LABELS}
    result["genres"] = _top_labels(result["genre_scores"], GENRE_THRESHOLD)
    result["moods"] = _top_labels(result["mood_scores"], MOOD_THRESHOLD, allowed=MOOD_LABELS)
    if result["bpm"] is None:
        result["warnings"].append("tempo_uncertain_or_variable")
    if result["key"] is None:
        result["warnings"].append("key_uncertain_or_variable")
    if len(windows) > 1:
        result["warnings"].append("long_track_sampled")
    return result


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".analysis-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("probe", "prepare", "hash", "analyze"))
    parser.add_argument("--input", type=Path)
    parser.add_argument("--models-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    _configure_process()
    result = {"schema_version": 1, "engine_version": ENGINE_VERSION, "mode": args.mode, "ok": False}
    try:
        if args.mode == "hash":
            if not args.input:
                raise ValueError("--input is required")
            result["audio_sha256"] = audio_hash(args.input)
        else:
            if not args.models_dir:
                raise ValueError("--models-dir is required")
            _runtime()
            if args.mode == "prepare":
                ensure_models(args.models_dir)
                result["engine"] = model_status(args.models_dir)
            elif args.mode == "probe":
                result["engine"] = model_status(args.models_dir)
            else:
                if not args.input:
                    raise ValueError("--input is required")
                result["analysis"] = analyze(args.input, args.models_dir)
        result["ok"] = True
    except Exception as exc:
        result["error"] = str(exc)[:2000]
        result["error_type"] = type(exc).__name__
        result["retryable"] = isinstance(exc, (ModelUnavailable, OSError, subprocess.TimeoutExpired))
    _atomic_json(args.output, result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
