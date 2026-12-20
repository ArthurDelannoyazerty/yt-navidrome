"""Offline album clearing uses the regular album journal, backups and undo."""
import asyncio
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid

import pytest
from mutagen.oggopus import OggOpus

import album_management
from album_clusters import AlbumClusters
from artwork import write_front_cover
from audio_analysis_engine import audio_hash
from common import sha256_file, utcnow
from pipeline import Pipeline
from source_metadata import RELEASE_TAGS
from test_artwork import picture
from test_catalogue_album import add_audio_track, setup_catalogue, RECORDING_1, RECORDING_2, RELEASE_A, RELEASE_B
from test_navidrome_integration import NavidromeFixture

ROOT = Path(__file__).resolve().parents[1]


def cli(*args, expected=0):
    result = subprocess.run([sys.executable, ROOT / "tools/clear_albums.py", "--user", "admin", *args],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == expected, result.stdout + result.stderr
    return result.stdout if not expected else result.stderr


@pytest.fixture
def albums(db, environment, monkeypatch):
    monkeypatch.setattr(album_management, "LIBRARY", environment[1])
    _, manager = setup_catalogue(db)
    AlbumClusters(manager).init()
    return manager


def assigned(db, environment):
    tid, path, _ = add_audio_track(db, environment)
    tags = OggOpus(path)
    tags["musicbrainz_albumid"] = [RELEASE_A]
    tags["musicbrainz_recordingid"] = [RECORDING_2]
    tags["albumartist"] = ["Album artist"]
    tags.save()
    sync_asset(db, tid, path)
    return tid, path


def sync_asset(db, tid, path):
    stat = path.stat()
    db.update("assets", db.current_asset(tid)["id"], sha256=sha256_file(path),
              size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)


def test_clear_preserves_audio_and_tags_syncs_beets_and_supports_normal_undo(db, albums, environment):
    tid, path = assigned(db, environment)
    tags = OggOpus(path)
    release_keys = RELEASE_TAGS | {"musicbrainz_albumid", "musicbrainz_albumartistids",
                                   "musicbrainz_album_extra", "originalalbum", "originalalbumartist"}
    for key in release_keys - set(tags):
        tags[key] = ["1"]
    tags["lyrics"] = ["One\nTwo"]
    tags["comment"] = ["Original comment"]
    tags["description"] = ["Different description"]
    tags["r128_track_gain"] = ["-900"]
    tags["r128_album_gain"] = ["-880"]
    tags["replaygain_track_peak"] = ["0.97"]
    tags["replaygain_album_gain"] = ["-4.1 dB"]
    tags["ingestor_custom"] = ["keep"]
    tags.save()
    write_front_cover(path, picture())
    os.utime(path, (1577836800, 1577836800))
    sync_asset(db, tid, path)
    original, packets = path.read_bytes(), audio_hash(path)
    expected = {key: values for key, values in OggOpus(path).items() if key not in release_keys}
    assert "metadata_block_picture" in expected
    clusters = AlbumClusters(albums)
    assert clusters.list("admin", include_assigned=False)["clusters"][0]["pending"] == 0

    # Start with a real, already grouped Beets item in its own process.
    setup = subprocess.run([sys.executable, "-c", """
from beets_bridge import Bridge
from store import Store
db = Store()
track = db.one("SELECT * FROM tracks")
bridge = Bridge("admin", local_only=True)
item_id = bridge.refresh_album_item(track, track["file_path"])["beets_id"]
assert bridge.lib.get_item(item_id).album_id is not None
db.update("tracks", track["id"], beets_id=item_id)
"""], cwd=ROOT / "src", capture_output=True, text=True, timeout=60)
    assert setup.returncode == 0, setup.stderr
    before = db.owned("tracks", tid, "admin")
    assert "to_clear=1" in cli("--dry-run")
    assert path.read_bytes() == original and db.owned("tracks", tid, "admin") == before
    assert not db.rows("SELECT * FROM album_changes") and not albums.backup_root.exists()

    assert "Cleared 1 tracks" in cli("--apply")
    current = db.owned("tracks", tid, "admin")
    assert current["release_id"] is None and current["updated_at"] != before["updated_at"]
    assert current["mbid"] == RECORDING_2 and current["file_path"] == str(path)
    assert current["beets_id"] == before["beets_id"]
    assert dict(OggOpus(path)) == expected and audio_hash(path) == packets
    asset = db.current_asset(tid)
    assert asset["id"] == before["current_asset_id"] and asset["sha256"] == sha256_file(path)
    assert asset["mtime_ns"] == path.stat().st_mtime_ns > 1577836800 * 10**9
    assert asset["size_bytes"] == path.stat().st_size
    with sqlite3.connect(environment[0] / "beets/admin/library.db") as con:
        assert con.execute("SELECT album_id,mb_albumid,mb_trackid FROM items").fetchall() == [
            (None, "", RECORDING_2)]
    result = clusters.list("admin", include_assigned=False)
    assert result["clusters"][0]["pending"] == 1
    assert result["detail"]["tracks"][0]["id"] == tid and result["detail"]["tracks"][0]["in_scope"]
    assert "to_clear=0" in cli("--apply")
    change, = db.rows("SELECT * FROM album_changes")
    assert change["status"] == "DONE" and Path(change["backup_path"]).read_bytes() == original
    albums.undo("admin", change["id"])
    run_album_job(db, albums)
    assert path.read_bytes() == original
    assert db.owned("tracks", tid, "admin")["release_id"] == RELEASE_A
    assert db.current_asset(tid)["sha256"] == sha256_file(path)
    assert albums.history("admin")[0]["status"] == "UNDONE"


def run_album_job(db, albums):
    job = db.claim()
    assert job["kind"] == "album"
    worker = Pipeline(db)
    worker.album_manager = albums
    asyncio.run(album_management.process(worker, job))
    db.finish_job(job["id"])


def test_clear_scope_skips_locked_busy_unstable_and_other_users(db, albums, environment):
    tid, _, _ = add_audio_track(db, environment, RECORDING_1)
    album_job, _, _ = add_audio_track(db, environment, RECORDING_2)
    preview = albums.preview("admin", RELEASE_B, track_ids=[album_job])
    albums.apply("admin", preview["preview_token"])
    db.execute("INSERT INTO album_review_decisions VALUES ('admin',?,?,?)", (tid, RECORDING_1, utcnow()))
    decisions = db.rows("SELECT * FROM album_review_decisions")

    def add(**kwargs):
        return add_audio_track(db, environment, str(uuid.uuid4()), **kwargs)

    locked, _, _ = add()
    AlbumClusters(albums).toggle_lock("admin", locked, True)
    pending, _, _ = add()
    reserved, _, _ = add()
    assert db.enqueue("track", pending, "admin", {"mode": "merge_local", "target_id": reserved})
    running, _, _ = add()
    db.enqueue("track", running, "admin")
    db.execute("UPDATE jobs SET state='RUNNING' WHERE target=?", (running,))
    for fields in ({"operation_state": "QUEUED"}, {"health": "MISSING"}, {"mbid": None},
                   {"release_id": None}, {"current_asset_id": None}):
        db.update("tracks", add()[0], **fields)
    add(user="guest")
    add(legacy=True)
    _, stale, _ = add()
    stale.write_bytes(stale.read_bytes() + b"externally changed")
    _, link, _ = add()
    external = link.rename(environment[0] / "external.opus")
    link.symlink_to(external)
    before = db.rows("SELECT * FROM tracks WHERE id<>? ORDER BY id", (tid,))
    hashes = {row["file_path"]: sha256_file(Path(row["file_path"])) for row in before}
    assert "to_clear=1 skipped_locked=1 skipped_busy=5 skipped_unsafe=3" in cli()
    assert not albums.backup_root.exists() and not (environment[0] / "beets").exists()
    cli("--apply")
    assert db.owned("tracks", tid, "admin")["release_id"] is None
    assert db.rows("SELECT * FROM album_review_decisions") == decisions
    assert db.rows("SELECT * FROM tracks WHERE id<>? ORDER BY id", (tid,)) == before
    assert all(sha256_file(Path(p)) == digest for p, digest in hashes.items())
    assert link.is_symlink()


def test_refuse_running_importer_and_incomplete_migration(db, albums, environment):
    tid, path, original = add_audio_track(db, environment)
    with (environment[0] / "instance.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert "instance.lock" in cli("--apply", expected=1)
    journal = environment[0] / "stable-path-migration.json"
    journal.write_text(json.dumps({"state": "AWAITING_NAVIDROME_SCAN"}))
    for mode in ("--dry-run", "--apply"):
        assert "not acknowledged" in cli(mode, expected=1)
    journal.write_text(json.dumps({"state": "COMPLETE"}))
    assert "to_clear=1" in cli("--dry-run")
    assert not db.rows("SELECT * FROM jobs") and not albums.backup_root.exists()
    assert sha256_file(path) == original and db.owned("tracks", tid, "admin")["release_id"] == RELEASE_A


def test_insufficient_backup_space_stops_before_first_change(db, albums, environment, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    import clear_albums
    files = [add_audio_track(db, environment, recording) for recording in (RECORDING_1, RECORDING_2)]
    monkeypatch.setattr(clear_albums.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(ValueError, match="Insufficient free space"):
        clear_albums.run("admin", apply=True)
    assert not db.rows("SELECT * FROM jobs") and not db.rows("SELECT * FROM album_changes")
    assert not albums.backup_root.exists()
    assert all(sha256_file(path) == digest for _, path, digest in files)


def test_interrupted_beets_refresh_resumes_with_the_original_backup(db, albums, environment, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    import clear_albums
    tid, path = assigned(db, environment)
    original = path.read_bytes()

    def fail(*args):
        raise RuntimeError("interrupted refresh")

    monkeypatch.setattr(clear_albums.Bridge, "refresh_album_item", fail)
    with pytest.raises(RuntimeError, match="interrupted refresh"):
        clear_albums.run("admin", apply=True)
    change = db.one("SELECT * FROM album_changes")
    assert change["status"] == "PREPARED" and sha256_file(path) == change["after_sha"]
    assert "skipped_busy=1" in cli("--dry-run")
    db.recover()
    run_album_job(db, albums)
    assert db.owned("tracks", tid, "admin")["release_id"] is None
    assert Path(change["backup_path"]).read_bytes() == original
    assert db.current_asset(tid)["sha256"] == sha256_file(path)


@pytest.mark.skipif(not os.getenv("NAVIDROME_BINARY"), reason="Real Navidrome binary required")
def test_quick_scan_observes_clear_without_changing_song_id(db, albums, environment, tmp_path):
    tid, path = assigned(db, environment)
    navidrome = NavidromeFixture(tmp_path / "navidrome", environment[1] / "admin")
    key = "audio/" + path.name
    before = navidrome.scan(full=True)[key]
    assert before["mbz_album_id"] == RELEASE_A
    cli("--apply")
    after = navidrome.scan()[key]
    assert not after["mbz_album_id"] and not after["missing"]
    assert after["id"] == before["id"] and after["mbz_recording_id"] == RECORDING_2
