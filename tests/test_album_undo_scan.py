"""Album undo stays byte-exact and visible to Navidrome's quick scanner."""
import os

import pytest

import album_management
from common import sha256_file
from test_catalogue_album import add_audio_track, setup_catalogue, RELEASE_B


@pytest.mark.parametrize("interrupt_publication", [False, True])
def test_album_undo_publishes_original_bytes_with_fresh_mtime(
    db, environment, monkeypatch, interrupt_publication,
):
    monkeypatch.setattr(album_management, "LIBRARY", environment[1])
    _, albums = setup_catalogue(db)
    tid, path, original_hash = add_audio_track(db, environment)
    old_mtime = 1_577_836_800_000_000_000  # 2020-01-01; intentionally old metadata.
    os.utime(path, ns=(old_mtime, old_mtime))
    db.execute("UPDATE assets SET mtime_ns=? WHERE track_id=?", (old_mtime, tid))
    preview = albums.preview("admin", RELEASE_B, track_ids=[tid])
    queued = albums.apply("admin", preview["preview_token"])
    change = db.one("SELECT * FROM album_changes WHERE group_id=?", (queued["group_id"],))
    albums.prepare(change["id"], "admin", "apply")
    albums.finalize(change["id"], "admin", "apply", beets_id=None)
    db.execute("UPDATE jobs SET state='DONE' WHERE kind='album' AND target=?", (change["id"],))
    applied_hash, applied_mtime = sha256_file(path), path.stat().st_mtime_ns
    assert applied_hash != original_hash
    albums.undo("admin", change["id"])

    real_copy = album_management.atomic_copy
    publications = []

    def observe_copy(source, destination):
        if destination == path:
            publications.append((source, source.stat().st_mtime_ns, sha256_file(source)))
            if interrupt_publication and len(publications) == 1:
                raise OSError("Interrupted before publishing undo")
        return real_copy(source, destination)

    monkeypatch.setattr(album_management, "atomic_copy", observe_copy)
    if interrupt_publication:
        with pytest.raises(OSError, match="Interrupted before publishing undo"):
            albums.prepare(change["id"], "admin", "undo")
        assert sha256_file(path) == applied_hash
        assert db.one("SELECT status FROM album_changes WHERE id=?", (change["id"],))["status"] == "UNDO_PREPARED"
    albums.prepare(change["id"], "admin", "undo")
    _, backup, staged = albums._paths(change)
    assert publications[-1][0] == staged, "Update mtime before the atomic replacement"
    assert publications[-1][1] > applied_mtime
    assert publications[-1][2] == original_hash
    assert sha256_file(path) == sha256_file(backup) == original_hash
    assert path.stat().st_mtime_ns > applied_mtime
    assert backup.stat().st_mtime_ns == old_mtime, "Keep the undo backup unchanged"
    albums.finalize(change["id"], "admin", "undo", beets_id=None)
    asset = db.current_asset(tid)
    assert asset["sha256"] == original_hash
    assert asset["mtime_ns"] == path.stat().st_mtime_ns
