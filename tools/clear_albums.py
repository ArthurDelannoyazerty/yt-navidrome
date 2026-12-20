#!/usr/bin/env python3
"""Clear one user's unlocked album assignments offline. Defaults to a dry run."""
from __future__ import annotations

import argparse
import fcntl
from pathlib import Path
import shutil
import sqlite3
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from album_management import AlbumManager, CLEAR_RELEASE, stable_album_slot
from beets_bridge import Bridge
from common import sha256_file, utcnow
from state_machines import JOB
from store import Store


def busy_tracks(store, user):
    """Include indirect reservations, even when the track itself is still IDLE."""
    busy = {row["target"] for row in store.rows("""
        WITH active AS (SELECT kind,target,payload FROM jobs
            WHERE user_id=? AND state IN ('PENDING','RUNNING'))
        SELECT target FROM active UNION ALL SELECT json_extract(payload,'$.target_id')
        FROM active WHERE kind='track' AND json_extract(payload,'$.mode')='merge_local'""", (user,))}
    if store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='album_changes'"):
        busy.update(row["track_id"] for row in store.rows("""
            SELECT track_id FROM album_changes WHERE user_id=? AND
              (status IN ('PREPARED','UNDO_PREPARED') OR id IN (
                SELECT target FROM jobs WHERE kind='album' AND state IN ('PENDING','RUNNING')
              ))""", (user,)))
    return busy


def plan(store, user):
    busy = busy_tracks(store, user)
    selected = []
    skipped = {"locked": 0, "busy": 0, "unsafe": 0}
    for row in store.rows("""
            SELECT t.id,t.user_id,t.mbid,t.release_id,t.operation_state,t.current_asset_id,
                   t.file_path,t.beets_id,a.path,a.sha256,l.track_id AS locked
            FROM tracks t
            JOIN assets a ON a.id=t.current_asset_id AND a.track_id=t.id AND a.state='CURRENT'
            LEFT JOIN album_track_locks l ON l.track_id=t.id AND l.user_id=t.user_id
            WHERE t.user_id=? AND t.health='AVAILABLE' AND t.current_asset_id IS NOT NULL
              AND t.release_id IS NOT NULL AND t.mbid IS NOT NULL
            ORDER BY t.id""", (user,)):
        if row["locked"]:
            skipped["locked"] += 1
        elif row["operation_state"] != "IDLE" or row["id"] in busy:
            skipped["busy"] += 1
        elif (row["file_path"] != row["path"] or not row["sha256"]
              or not stable_album_slot(row["id"], user, row["path"])
              or sha256_file(Path(row["path"])) != row["sha256"]):
            skipped["unsafe"] += 1
        else:
            selected.append(row)
    return selected, skipped


def clear_one(manager, bridge, track, group_id):
    """Reserve only this track. A crash leaves a recoverable album job."""
    store = manager.store
    change_id = uuid.uuid4().hex
    user = track["user_id"]
    with store.db() as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("""INSERT INTO album_changes
            (id,group_id,user_id,track_id,release_id,old_release_id,release_tags,asset_id,
             path,expected_sha,status,created_at,old_recording_id,new_recording_id)
            VALUES (?,?,?,?,?,?,'{}',?,?,?,'QUEUED',?,?,?)""",
            (change_id, group_id, user, track["id"], CLEAR_RELEASE, track["release_id"],
             track["current_asset_id"], track["path"], track["sha256"], utcnow(),
             track["mbid"], track["mbid"]))
        if not store.enqueue("album", change_id, user, {"mode": "apply"}, con=con):
            raise ValueError("Could not reserve the album change")
        # Store.claim() could pick unrelated work from the stopped importer.
        job_id = con.execute("""UPDATE jobs SET state=? WHERE kind='album' AND target=?
            AND state='PENDING' RETURNING id""", (JOB.send("PENDING", "claim"), change_id)).fetchone()[0]
    try:
        manager.prepare(change_id, user, "apply")
        refreshed = bridge.refresh_album_item(track, track["path"])
        manager.finalize(change_id, user, "apply", refreshed["beets_id"])
        store.finish_job(job_id)
    except Exception as exc:
        # Leave the in-flight job reserved for Store.recover() on startup.
        raise RuntimeError(f"Album change {change_id} interrupted for {track['id']}. "
                           f"Restart the importer to resume it. {exc}") from exc
    print(f"Cleared {track['id']}  change_id={change_id}", flush=True)


def run(user, *, apply=False):
    store = Store()
    if not store.path.is_file():
        raise ValueError(f"No importer database at {store.path}")
    with (store.path.parent / "instance.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Stop the importer first. instance.lock is held.") from None
        manager = AlbumManager(store, None)
        manager.require_migration_complete()
        store.require_user(user)
        selected, skipped = plan(store, user)
        sizes = [Path(row["path"]).stat().st_size for row in selected]
        total = sum(sizes)
        mode = "APPLY" if apply else "DRY RUN"
        print(f"{mode} user={user} to_clear={len(selected)} skipped_locked={skipped['locked']} "
              f"skipped_busy={skipped['busy']} skipped_unsafe={skipped['unsafe']} "
              f"backup_bytes={total}", flush=True)
        if not apply or not selected:
            return
        largest = max(sizes)
        reserve = max(256 * 1024**2, total // 10)
        library = Path(selected[0]["path"]).parent
        # One staged copy in state and one temporary file beside the live audio.
        needed = total + largest + reserve
        if library.stat().st_dev == store.path.parent.stat().st_dev:
            needed += largest
        elif shutil.disk_usage(library).free < largest + reserve:
            raise ValueError("Insufficient free space for atomic publication in the library")
        if shutil.disk_usage(store.path.parent).free < needed:
            raise ValueError("Insufficient free space for album undo backups and staging")
        manager.init()
        bridge = Bridge(user, local_only=True)
        group_id = uuid.uuid4().hex
        for track in selected:
            clear_one(manager, bridge, track, group_id)
        print(f"Cleared {len(selected)} tracks. Album history group_id={group_id}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--user", required=True, help="Importer library user")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Report eligible and skipped tracks (default)")
    mode.add_argument("--apply", action="store_true", help="Back up and clear eligible tracks in place")
    args = parser.parse_args(argv)
    try:
        run(args.user, apply=args.apply)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
