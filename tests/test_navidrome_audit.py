"""Read-only production diagnostics must not confuse song IDs and tag PIDs."""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import sys
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from navidrome_audit import compare, importer_id, lookup, main, readonly, snapshot


def test_lookup_current_track_and_wrong_user_isolation(db, track):
    db.add_user("other")
    with readonly(db.path) as con:
        result = lookup(con, "admin", "audio/" + track["id"] + ".opus")
        assert result["title"] == "Artist - Song"
        assert result["status"] == "CURRENT_TRACK"
        assert result["title_source"] == "current_track"
        foreign = lookup(con, "other", track["id"])
        assert foreign["status"] == "NO_RETAINED_HISTORY"
        assert not foreign["title"] and not foreign["assets"] and not foreign["operations"]
        with pytest.raises(ValueError, match="Unknown importer"):
            lookup(con, "unknown", track["id"])
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("DELETE FROM tracks")
    assert db.owned("tracks", track["id"], "admin")


def test_lookup_survives_deleted_track_and_assets(db, track):
    db.delete_track_with_receipt(track["id"], "admin", "delete-test", "delete")
    assert not db.one("SELECT id FROM tracks WHERE id=?", (track["id"],))
    with readonly(db.path) as con:
        result = lookup(con, "admin", track["id"])
    assert result["status"] == "DELETED_BY_IMPORTER"
    assert result["title"] == track["title"]
    assert result["title_source"] == "deletion_receipt"
    assert result["operations"][0]["action"] == "DELETE"


def test_lookup_follows_historical_merges_and_moved_asset_ownership(db, track):
    original, middle = str(uuid.uuid4()), str(uuid.uuid4())
    with db.db() as con:
        for source, target in ((original, middle), (middle, track["id"])):
            db._record_receipt_locked(con, "merge-" + source, "admin", source, target,
                                      "approve", {"kind": "DEDUPLICATED"}, finalized=True)
        con.execute(
            """INSERT INTO assets(track_id,path,state,created_at,source_url)
               VALUES (?,?,'REPLACED','2026-12-08','https://youtu.be/abcdefghijk')""",
            (track["id"], "/library/admin/audio/" + original + ".opus"),
        )
    with readonly(db.path) as con:
        result = lookup(con, "admin", original)
    assert result["status"] == "MERGED_INTO_TRACK"
    assert result["merge_chain"] == [middle, track["id"]]
    assert result["canonical_track"]["id"] == track["id"]
    assert result["title"] == track["title"]
    assert result["title_source"] == "canonical_merge_target"
    assert result["assets"][0]["track_id"] == track["id"]


def test_deletion_after_partial_origin_merge_is_a_deleted_track(db, track):
    target = str(uuid.uuid4())
    with db.db() as con:
        db._record_receipt_locked(con, "partial-merge", "admin", track["id"], target,
                                  "approve", {"kind": "DEDUPLICATED", "source_orphan": False},
                                  finalized=True)
    db.delete_track_with_receipt(track["id"], "admin", "later-delete", "delete")
    with readonly(db.path) as con:
        result = lookup(con, "admin", track["id"])
    assert result["status"] == "DELETED_BY_IMPORTER"
    assert result["title"] == track["title"]
    assert result["title_source"] == "deletion_receipt"
    assert result["merge_chain"] == [] and result["canonical_track"] is None
    assert result["operations"][1]["source_orphan"] is False


def test_partial_origin_transfer_alone_does_not_claim_whole_track_merge(db):
    source, target = str(uuid.uuid4()), str(uuid.uuid4())
    with db.db() as con:
        db._record_receipt_locked(con, "partial-only", "admin", source, target,
                                  "approve", {"kind": "DEDUPLICATED", "source_orphan": False})
    with readonly(db.path) as con:
        result = lookup(con, "admin", source)
    assert result["status"] == "HISTORY_ONLY"
    assert not result["merge_chain"] and result["title"] is None


def test_chained_merge_to_deleted_track_keeps_labeled_historical_title(db, track):
    original, middle = str(uuid.uuid4()), str(uuid.uuid4())
    with db.db() as con:
        for source, target in ((original, middle), (middle, track["id"])):
            db._record_receipt_locked(con, "merge-" + source, "admin", source, target,
                                      "approve", {"kind": "DEDUPLICATED", "source_orphan": True},
                                      finalized=True)
    db.delete_track_with_receipt(track["id"], "admin", "delete-canonical", "delete")
    with readonly(db.path) as con:
        result = lookup(con, "admin", original)
    assert result["status"] == "MERGED_INTO_DELETED_TRACK"
    assert result["merge_chain"] == [middle, track["id"]]
    assert result["title"] == track["title"]
    assert result["title_source"] == "canonical_merge_target_deletion_receipt"
    assert result["canonical_track"] is None
    assert result["canonical_deletion"]["track_id"] == track["id"]
    assert result["canonical_deletion"]["track"]["id"] == track["id"]


def test_historical_asset_owner_is_an_explicitly_labeled_title_source(db, track):
    original = str(uuid.uuid4())
    db.execute("""INSERT INTO assets(track_id,path,state,created_at)
                  VALUES (?,?,'REPLACED','2026-12-08')""",
               (track["id"], "/library/admin/audio/" + original + ".opus"))
    with readonly(db.path) as con:
        result = lookup(con, "admin", original)
    assert result["status"] == "HISTORICAL_ASSET"
    assert result["title"] == track["title"]
    assert result["title_source"] == "historical_asset_owner"
    assert result["canonical_track"] is None and not result["merge_chain"]


def test_merge_receipt_cannot_expose_another_users_current_track(db, track):
    db.add_user("other")
    original = str(uuid.uuid4())
    with db.db() as con:
        db._record_receipt_locked(con, "cross-user-reference", "other", original, track["id"],
                                  "approve", {"kind": "DEDUPLICATED", "source_orphan": True})
    with readonly(db.path) as con:
        result = lookup(con, "other", original)
    assert result["canonical_track"] is None and result["canonical_deletion"] is None
    assert result["title"] is None and not result["assets"]


def test_unknown_history_and_cyclic_merge_are_not_invented(db):
    identity, target = str(uuid.uuid4()), str(uuid.uuid4())
    with readonly(db.path) as con:
        result = lookup(con, "admin", identity)
    assert result["status"] == "NO_RETAINED_HISTORY" and result["title"] is None
    with db.db() as con:
        for source, destination in ((identity, target), (target, identity)):
            db._record_receipt_locked(con, "cycle-" + source, "admin", source, destination,
                                      "approve", {"kind": "DEDUPLICATED"})
    with readonly(db.path) as con:
        result = lookup(con, "admin", identity)
    assert result["merge_chain"] == [target]
    assert result["canonical_track"] is None and result["title"] is None


def test_uuid_parser_and_absent_database_do_not_create_files(tmp_path):
    identity = "5b01bbc7-a4a9-4895-a8f5-be489fd54838"
    assert importer_id("audio/" + identity + ".opus") == identity
    assert importer_id("C:\\music\\audio\\" + identity.upper() + ".opus") == identity
    with pytest.raises(ValueError, match="Expected an importer"):
        importer_id("'; DELETE FROM tracks; --")
    missing = tmp_path / "absent.sqlite"
    with pytest.raises(FileNotFoundError), readonly(missing):
        pass
    assert not missing.exists()


def navidrome_fixture(path):
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("""CREATE TABLE media_file (
        id TEXT PRIMARY KEY, pid TEXT, library_id INTEGER, path TEXT,
        title TEXT, artist TEXT, album TEXT, missing INTEGER, updated_at TEXT)""")
    con.executemany("INSERT INTO media_file VALUES (?,?,?,?,?,?,?,?,?)", [
        ("song-a", "pid-before", 1, "audio/a.opus", "First song", "Artist", "Album", 0, "first"),
        ("old-missing", "pid-missing", 1, "audio/missing.opus", "Missing song", "Artist", "Album", 1, "first"),
        ("song-other-user", "pid-other", 2, "audio/a.opus", "Other user", "Artist", "Album", 0, "first"),
    ])
    con.commit()
    return con


def test_snapshot_reads_committed_wal_and_scopes_same_path_per_library(tmp_path):
    database = tmp_path / "navidrome.db"
    con = navidrome_fixture(database)
    try:
        before_bytes = database.read_bytes()
        result = snapshot(database, 1)
        assert len(result["records"]) == 2
        assert {row["id"] for row in result["records"]} == {"song-a", "old-missing"}
        con.execute("UPDATE media_file SET title='Committed WAL title' WHERE id='song-a'")
        con.commit()
        assert snapshot(database, 1)["records"][0]["title"] == "Committed WAL title"
        assert database.read_bytes() == before_bytes
        assert len(snapshot(database)["records"]) == 3
    finally:
        con.close()


def test_pid_and_missing_timestamp_changes_do_not_report_new_losses(tmp_path):
    database = tmp_path / "navidrome.db"
    con = navidrome_fixture(database)
    try:
        before = snapshot(database)
        con.execute("UPDATE media_file SET title='Approved', album='Chapter 1', pid='pid-after' WHERE id='song-a'")
        con.execute("UPDATE media_file SET updated_at='later' WHERE missing=1")
        con.commit()
        result = compare(before, snapshot(database))
        assert result["ok"]
        assert result["checked_available"] == result["retained_song_ids"] == 2
        assert result["changed_pid_with_same_song_id"] == 1
        assert result["already_missing_before"] == 1
        assert not result["newly_missing"] and not result["changed_song_ids"]
    finally:
        con.close()


@pytest.mark.parametrize("mutation,field", [
    ("UPDATE media_file SET id='new-song-id' WHERE id='song-a'", "changed_song_ids"),
    ("UPDATE media_file SET missing=1 WHERE id='song-a'", "newly_missing"),
    ("DELETE FROM media_file WHERE id='song-a'", "removed"),
])
def test_compare_detects_each_continuity_failure(tmp_path, mutation, field):
    database = tmp_path / "navidrome.db"
    con = navidrome_fixture(database)
    try:
        before = snapshot(database, 1)
        con.execute(mutation)
        con.commit()
        result = compare(before, snapshot(database, 1))
        assert not result["ok"] and len(result[field]) == 1
        assert result["checked_available"] == 1
    finally:
        con.close()


def test_compare_reports_retained_moved_id_and_rejects_bad_scopes(tmp_path):
    database = tmp_path / "navidrome.db"
    con = navidrome_fixture(database)
    try:
        before = snapshot(database, 1)
        con.execute("UPDATE media_file SET path='elsewhere/a.opus' WHERE id='song-a'")
        con.commit()
        after = snapshot(database, 1)
        result = compare(before, after)
        assert result["ok"] and len(result["moved_with_same_song_id"]) == 1
        with pytest.raises(ValueError, match="different library scopes"):
            compare(before, snapshot(database))
        duplicate = deepcopy(after)
        duplicate["records"].append(duplicate["records"][0])
        with pytest.raises(ValueError, match="duplicate"):
            compare(before, duplicate)
        empty = {**before, "records": []}
        with pytest.raises(ValueError, match="no available songs"):
            compare(empty, after)
    finally:
        con.close()


def test_moved_song_retains_id_when_new_song_reuses_its_old_path(tmp_path):
    database = tmp_path / "navidrome.db"
    con = navidrome_fixture(database)
    try:
        before = snapshot(database, 1)
        con.execute("UPDATE media_file SET path='elsewhere/a.opus' WHERE id='song-a'")
        con.execute("""INSERT INTO media_file VALUES
                    ('new-song','new-pid',1,'audio/a.opus','New song','Artist','Album',0,'later')""")
        con.commit()
        result = compare(before, snapshot(database, 1))
        assert result["ok"] and result["retained_song_ids"] == 1
        assert len(result["moved_with_same_song_id"]) == 1
        assert not result["changed_song_ids"] and not result["removed"]
        assert [row["id"] for row in result["added"]] == ["new-song"]
        con.execute("UPDATE media_file SET missing=1 WHERE id='song-a'")
        con.commit()
        result = compare(before, snapshot(database, 1))
        assert not result["ok"] and len(result["newly_missing"]) == 1
    finally:
        con.close()


def test_cli_lists_names_and_does_not_overwrite_existing_files(tmp_path, capsys):
    database = tmp_path / "navidrome.db"
    con = navidrome_fixture(database)
    con.close()
    assert main(["missing", "--navidrome-db", str(database)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert [row["title"] for row in output["records"]] == ["Missing song"]
    destination = tmp_path / "before.json"
    assert main(["snapshot", "--navidrome-db", str(database), "--output", str(destination)]) == 0
    previous = destination.read_bytes()
    with pytest.raises(SystemExit) as error:
        main(["snapshot", "--navidrome-db", str(database), "--output", str(destination)])
    assert error.value.code == 2 and destination.read_bytes() == previous
    assert main(["compare", str(destination), str(destination)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
