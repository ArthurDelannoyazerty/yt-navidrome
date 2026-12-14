"""Pinned multimedia release downloads must fail closed and extract safely."""
import hashlib
import io
from pathlib import Path
import stat
import sys
import tarfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import install_media_tools as media


def archive(path, entries):
    with tarfile.open(path, "w:xz") as tar:
        for name, body in entries:
            member = tarfile.TarInfo(name)
            if body is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "/bin/sh"
                tar.addfile(member)
            else:
                member.size = len(body)
                tar.addfile(member, io.BytesIO(body))


def test_install_extracts_only_expected_regular_files_and_not_paths(tmp_path):
    source = tmp_path / "tools.tar.xz"
    archive(source, [("release/bin/ffmpeg", b"encoder"), ("release/bin/ffprobe", b"probe"),
                     ("../../outside", b"bad"), ("release/LICENSE.txt", b"license")])
    dest = tmp_path / "dest"
    media.extract(source, dest, "ffmpeg", ("ffmpeg", "ffprobe"))
    assert (dest / "bin/ffmpeg").read_bytes() == b"encoder"
    assert (dest / "bin/ffprobe").stat().st_mode & stat.S_IXUSR
    assert (dest / "licenses/ffmpeg/LICENSE.txt").read_bytes() == b"license"
    assert not (tmp_path / "outside").exists()


@pytest.mark.parametrize("entries", [
    [("ffmpeg", None), ("ffprobe", b"probe")],
    [("ffmpeg", b"one"), ("other/ffmpeg", b"two"), ("ffprobe", b"probe")],
    [("ffmpeg", b"encoder")],
])
def test_missing_symlinked_or_duplicate_binary_is_rejected(tmp_path, entries):
    source = tmp_path / "tools.tar.xz"
    archive(source, entries)
    with pytest.raises(ValueError):
        media.extract(source, tmp_path / "dest", "ffmpeg", ("ffmpeg", "ffprobe"))


def test_pinned_download_checks_size_and_hash_before_extraction(tmp_path, monkeypatch):
    data = b"official archive"
    monkeypatch.setattr(media.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(data))
    path = tmp_path / "download"
    checksum = hashlib.sha256(data).hexdigest()
    media.download("https://example.invalid/", len(data), checksum, path)
    assert path.read_bytes() == data
    with pytest.raises(ValueError, match="SHA-256"):
        media.download("https://example.invalid/", len(data), "0" * 64, path)
    assert not path.exists()
    with pytest.raises(ValueError, match="pinned size"):
        media.download("https://example.invalid/", len(data) - 1, checksum, path)
    assert not path.exists()


def test_interrupted_download_retries_and_never_uses_partial_bytes(tmp_path, monkeypatch):
    data = b"archive"
    attempts = iter([b"ar", data])
    monkeypatch.setattr(media.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(next(attempts)))
    monkeypatch.setattr(media.time, "sleep", lambda _: None)
    path = tmp_path / "download"
    media.download("https://example.invalid/", len(data), hashlib.sha256(data).hexdigest(), path)
    assert path.read_bytes() == data
