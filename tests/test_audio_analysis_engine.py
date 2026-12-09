"""Pinned model integrity, real packet identity and local inference contracts."""
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from mutagen.oggopus import OggOpus

import audio_analysis_engine as engine


def opus(path, *, seconds=4, signal=None):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg required")
    source = signal or f"sine=frequency=440:duration={seconds}"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", source,
        "-c:a", "libopus", "-y", str(path),
    ], check=True, timeout=30)
    return path


def test_audio_packet_hash_survives_tags_but_changes_with_audio(tmp_path):
    path = opus(tmp_path / "approved.opus")
    packet_hash = engine.audio_hash(path)
    file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    tags = OggOpus(path)
    tags["TITLE"] = ["A new approved identity"]
    tags["ALBUM"] = ["A selected album"]
    tags["MOOD"] = ["happy"]
    tags.save()
    assert engine.audio_hash(path) == packet_hash
    assert hashlib.sha256(path.read_bytes()).hexdigest() != file_hash
    opus(path, signal="sine=frequency=880:duration=4")
    assert engine.audio_hash(path) != packet_hash


def test_packet_hash_refuses_symlink_and_invalid_ffmpeg_output(tmp_path, monkeypatch):
    path = tmp_path / "track.opus"
    path.write_bytes(b"not audio")
    link = tmp_path / "link.opus"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="regular local"):
        engine.audio_hash(link)
    monkeypatch.setattr(engine.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b"SHA256=invalid"))
    with pytest.raises(RuntimeError, match="SHA-256"):
        engine.audio_hash(path)


def test_manifest_and_status_are_lightweight_and_status_does_not_create_directories(tmp_path):
    script = """
import sys
from audio_analysis_engine import model_status, manifest
value = model_status(sys.argv[1])
assert value['installed'] == 0 and value['total'] == 5
assert 'numpy' not in sys.modules and 'essentia' not in sys.modules
assert all(len(m['sha256']) == 64 for m in manifest()['models'])
"""
    directory = tmp_path / "not-created"
    subprocess.run([sys.executable, "-c", script, str(directory)], check=True,
                   env={**os.environ, "PYTHONPATH": str(Path(engine.__file__).parent)}, timeout=10)
    assert not directory.exists()


def fake_manifest(monkeypatch, data=b"valid model"):
    model = {"name": "fixture", "role": "features", "filename": "fixture.pb",
             "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
             "url": "https://essentia.upf.edu/models/fixture.pb"}
    monkeypatch.setattr(engine, "manifest", lambda: {"models": [model]})
    return model


def fake_download(monkeypatch, data):
    class Opener:
        def open(self, request, timeout):
            assert request.full_url == "https://essentia.upf.edu/models/fixture.pb"
            assert timeout == 30
            return io.BytesIO(data)
    monkeypatch.setattr(engine.urllib.request, "build_opener", lambda *args: Opener())


def test_model_download_is_atomic_and_checksum_checked(tmp_path, monkeypatch):
    data = b"valid model"
    model = fake_manifest(monkeypatch, data)
    fake_download(monkeypatch, data)
    (tmp_path / ".model-abandoned").write_bytes(b"terminated download")
    engine.ensure_models(tmp_path)
    path = tmp_path / model["filename"]
    assert path.read_bytes() == data
    assert not list(tmp_path.glob(".model-*"))
    # A cached verified model never needs the network.
    monkeypatch.setattr(engine, "_download", lambda *a: pytest.fail("valid model downloaded twice"))
    engine.ensure_models(tmp_path)


@pytest.mark.parametrize("corruption", [b"wrong model", b"extra long invalid model", b"short"])
def test_corrupt_download_does_not_replace_existing_model(tmp_path, monkeypatch, corruption):
    model = fake_manifest(monkeypatch)
    target = tmp_path / model["filename"]
    target.write_bytes(b"last-known-file")
    fake_download(monkeypatch, corruption)
    with pytest.raises(engine.ModelUnavailable):
        engine.ensure_models(tmp_path)
    assert target.read_bytes() == b"last-known-file"
    assert not list(tmp_path.glob(".model-*"))


def test_same_size_corrupt_cached_model_is_refetched(tmp_path, monkeypatch):
    model = fake_manifest(monkeypatch)
    (tmp_path / model["filename"]).write_bytes(b"wrong model")
    fake_download(monkeypatch, b"valid model")
    engine.ensure_models(tmp_path)
    assert (tmp_path / model["filename"]).read_bytes() == b"valid model"


def test_model_redirect_never_leaves_official_https_host():
    handler = engine._ModelRedirect()
    for url in ("http://essentia.upf.edu/model.pb", "https://example.com/model.pb",
                "https://essentia.upf.edu.evil.invalid/model.pb"):
        with pytest.raises(engine.ModelUnavailable, match="redirect"):
            handler.redirect_request(None, None, 302, "Found", {}, url)


def test_short_and_long_sample_budgets_are_bounded():
    assert engine.sample_windows(120) == [(0, 120)]
    assert engine.sample_windows(180) == [(0, 180)]
    windows = engine.sample_windows(3600)
    assert windows == [(0, 60), (1770, 60), (3540, 60)]
    assert sum(length for _, length in windows) == engine.MAX_ANALYSIS_SECONDS
    for value in (0, -1, math.nan, math.inf, 32 * 86400):
        with pytest.raises(ValueError):
            engine.sample_windows(value)


def test_rhythm_and_key_ambiguity_is_not_filled_with_guessed_values():
    assert engine._summarize_rhythm([(120, 0.1)])[0] is None
    assert engine._summarize_rhythm([(120, 3), (60, 3), (180, 3)])[0] is None
    assert engine._summarize_rhythm([(119, 3), (121, 3), (120, 3)])[0] == 120
    assert engine._summarize_keys([("C", "major", 0.4)])[0] is None
    assert engine._summarize_keys([("C", "major", 0.8), ("D", "minor", 0.8)])[0] is None
    assert engine._summarize_keys([("C", "major", 0.8), ("C", "major", 0.9)])[0] == "C major"


def test_moods_never_use_model_film_game_themes_as_provenance():
    scores = {"film": .99, "movie": .98, "game": .97, "happy": .75, "calm": .4, "sad": .1}
    assert engine._top_labels(scores, engine.MOOD_THRESHOLD, allowed=engine.MOOD_LABELS) == ["happy", "calm"]


def test_invalid_cli_request_writes_a_machine_readable_error(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "_configure_process", lambda: None)
    output = tmp_path / "result.json"
    assert engine.main(["hash", "--output", str(output)]) == 1
    result = json.loads(output.read_text())
    assert result["ok"] is False and result["schema_version"] == 1
    assert result["error"] == "--input is required"
    assert not list(tmp_path.glob(".analysis-*"))


def test_real_pinned_models_analyze_signal_without_writing_audio(tmp_path):
    """Set both env vars in the dedicated CI job; never downloads in unit tests."""
    python = os.getenv("AUDIO_ANALYSIS_TEST_PYTHON")
    models = os.getenv("AUDIO_ANALYSIS_TEST_MODELS")
    if not python or not models:
        if os.getenv("REQUIRE_AUDIO_ANALYSIS") == "1":
            pytest.fail("Real audio-analysis runtime and prepared models are required")
        pytest.skip("isolated audio-analysis runtime/model test is enabled in its own CI job")
    assert engine.model_status(models)["available"]
    signal = "aevalsrc=0.1*(sin(2*PI*261.626*t)+sin(2*PI*329.628*t)+sin(2*PI*391.995*t))+0.5*sin(2*PI*1000*t)*exp(-80*mod(t\\,0.5)):s=48000:d=24"
    path = opus(tmp_path / "known-signal.opus", signal=signal)
    original = path.read_bytes()
    output = tmp_path / "inference.json"
    completed = subprocess.run([
        python, str(Path(engine.__file__)), "analyze", "--input", str(path),
        "--models-dir", models, "--output", str(output),
    ], capture_output=True, timeout=180)
    result = json.loads(output.read_text())
    assert completed.returncode == 0, result
    assert result["ok"] is True
    analysis = result["analysis"]
    assert 118 <= analysis["bpm"] <= 122
    assert analysis["key"] == "C major"
    for field in ("energy", "danceability", "instrumental"):
        assert math.isfinite(analysis[field]) and 0 <= analysis[field] <= 1
    assert isinstance(analysis["genres"], list) and isinstance(analysis["moods"], list)
    assert analysis["provenance"]["analyzed_seconds"] == pytest.approx(24, abs=.1)
    assert path.read_bytes() == original
    assert "embedding" not in output.read_text().lower()
    assert not (set(analysis["moods"]) & {"film", "game", "movie"})
