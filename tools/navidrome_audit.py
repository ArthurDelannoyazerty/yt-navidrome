#!/usr/bin/env python3
"""Read-only missing-file diagnosis and before/after Navidrome song-ID checks.

Uses only Python's standard library. Database connections use mode=ro, retain
SQLite WAL visibility, and never initialize/migrate either application's schema.
An importer filename UUID is NOT the Navidrome song ID; snapshots read the latter
from Navidrome's media_file table.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import uuid


@contextmanager
def readonly(path):
    database = Path(path).resolve(strict=True)
    if not database.is_file():
        raise ValueError(f"Not a database file: {database}")
    con = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        yield con
    finally:
        con.close()


def has_table(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone() is not None


def importer_id(value):
    name = str(value).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if name.lower().endswith(".opus"):
        name = name[:-5]
    try:
        return str(uuid.UUID(name))
    except ValueError:
        raise ValueError("Expected an importer track UUID or audio/<uuid>.opus path") from None


def track_summary(row):
    if row is None:
        return None
    data = dict(row)
    return {key: data.get(key) for key in (
        "id", "title", "matched_title", "mbid", "release_id", "file_path", "health",
    )}


def receipt_result(row):
    try:
        result = json.loads(row["result"] or "{}")
        return result if isinstance(result, dict) else {}
    except (TypeError, ValueError):
        return {}


def terminal_receipt(rows, identity):
    """The latest whole-track outcome; moving one origin is not a track merge.

    Historical merge receipts may omit source_orphan. They remain useful when
    the original track is absent, but an explicit False is evidence that the
    source track survived that particular operation.
    """
    for row in rows:
        if row["source_track_id"] != identity:
            continue
        result = receipt_result(row)
        if (result.get("kind") == "DELETED" or
                (result.get("kind") == "DEDUPLICATED" and result.get("source_orphan") is not False)):
            return row, result
    return None, {}


def deleted_track(result):
    previous = result.get("track")
    return track_summary(previous) if isinstance(previous, dict) else None


def lookup(con, user, value):
    """Resolve one UUID within one user's retained importer records."""
    if not con.execute("SELECT 1 FROM users WHERE name=?", (user,)).fetchone():
        raise ValueError("Unknown importer library user: " + user)
    identity = importer_id(value)
    current = track_summary(con.execute(
        "SELECT * FROM tracks WHERE id=? AND user_id=?", (identity, user),
    ).fetchone())
    assets = [dict(row) for row in con.execute(
        """SELECT a.path,a.state,a.source_url,a.track_id,t.title,t.matched_title
           FROM assets a JOIN tracks t ON t.id=a.track_id
           WHERE t.user_id=? AND (a.track_id=? OR
             lower(replace(a.path, char(92), '/')) LIKE ?)
           ORDER BY a.id DESC""", (user, identity, "%/" + identity + ".opus"),
    )]
    receipts = []
    if has_table(con, "operation_receipts"):
        receipts = list(con.execute(
            """SELECT * FROM operation_receipts WHERE user_id=?
               AND (source_track_id=? OR target_track_id=?)
               ORDER BY completed_at DESC, rowid DESC""", (user, identity, identity),
        ))
    history = []
    if has_table(con, "identity_history"):
        history = [dict(row) for row in con.execute(
            """SELECT previous_title,new_title,previous_mbid,new_mbid,reason,changed_at
               FROM identity_history WHERE user_id=? AND track_id=?
               ORDER BY id DESC""", (user, identity),
        )]
    operations = []
    for row in receipts:
        result = receipt_result(row)
        operations.append({
            "operation_id": row["operation_id"], "kind": result.get("kind"),
            "action": row["action"], "source_track_id": row["source_track_id"],
            "target_track_id": row["target_track_id"],
            "source_orphan": result.get("source_orphan"),
            "completed_at": row["completed_at"], "finalized_at": row["finalized_at"],
        })
    terminal, outcome = terminal_receipt(receipts, identity)
    was_deleted = outcome.get("kind") == "DELETED"
    previous = deleted_track(outcome) if was_deleted else None
    deleted_title = (previous or {}).get("matched_title") or (previous or {}).get("title")
    merge_target = terminal["target_track_id"] if outcome.get("kind") == "DEDUPLICATED" else None

    # A canonical track can itself be merged later. Resolve bounded chains, but
    # never cross the selected user's boundary or guess from a matching title.
    canonical, canonical_deletion, chain, seen = None, None, [], {identity}
    target = merge_target
    while target and target not in seen and len(chain) < 32:
        seen.add(target)
        chain.append(target)
        canonical = track_summary(con.execute(
            "SELECT * FROM tracks WHERE id=? AND user_id=?", (target, user),
        ).fetchone())
        if canonical:
            break
        row, result = terminal_receipt(con.execute(
            """SELECT * FROM operation_receipts WHERE user_id=? AND source_track_id=?
               ORDER BY completed_at DESC, rowid DESC""", (user, target),
        ), target)
        if result.get("kind") == "DELETED":
            canonical_deletion = {
                "track": deleted_track(result), "track_id": target,
                "completed_at": row["completed_at"], "finalized_at": row["finalized_at"],
            }
            break
        target = row["target_track_id"] if result.get("kind") == "DEDUPLICATED" else None

    title, title_source = None, None
    candidates = [
        ((current or {}).get("matched_title") or (current or {}).get("title"), "current_track"),
        (deleted_title, "deletion_receipt"),
        (next((row["previous_title"] for row in history if row["previous_title"]), None), "identity_history"),
        ((canonical or {}).get("matched_title") or (canonical or {}).get("title"), "canonical_merge_target"),
        (((canonical_deletion or {}).get("track") or {}).get("matched_title") or
         ((canonical_deletion or {}).get("track") or {}).get("title"), "canonical_merge_target_deletion_receipt"),
        (next((row["matched_title"] or row["title"] for row in assets
               if row["matched_title"] or row["title"]), None), "historical_asset_owner"),
    ]
    for candidate, source in candidates:
        if candidate:
            title, title_source = candidate, source
            break
    status = (
        "CURRENT_TRACK" if current else
        "DELETED_BY_IMPORTER" if was_deleted else
        "MERGED_INTO_DELETED_TRACK" if merge_target and canonical_deletion else
        "MERGED_INTO_TRACK" if merge_target else
        "HISTORICAL_ASSET" if assets else
        "HISTORY_ONLY" if operations or history else "NO_RETAINED_HISTORY"
    )
    return {
        "importer_track_id": identity, "requested_path": str(value), "user_id": user,
        "status": status, "title": title, "title_source": title_source,
        "current_track": current, "canonical_track": canonical,
        "canonical_deletion": canonical_deletion, "merge_chain": chain,
        "assets": assets, "operations": operations, "identity_history": history,
    }


def snapshot(database, library_id=None):
    with readonly(database) as con:
        columns = {row["name"] for row in con.execute("PRAGMA table_info(media_file)")}
        required = {"id", "path", "library_id", "missing"}
        if not required <= columns:
            raise ValueError("Unsupported Navidrome database: media_file requires id, path, library_id and missing")
        selected = [field for field in (
            "id", "pid", "library_id", "path", "title", "artist", "album", "missing", "updated_at",
        ) if field in columns]
        sql = "SELECT " + ",".join(selected) + " FROM media_file"
        args = ()
        if library_id is not None:
            sql += " WHERE library_id=?"
            args = (library_id,)
        records = [dict(row) for row in con.execute(sql + " ORDER BY library_id,path,id", args)]
    return {
        "format": "navidrome-song-ids-v1", "captured_at": datetime.now(UTC).isoformat(),
        "scope": {"library_id": library_id}, "records": records,
    }


def compare(before, after):
    """Check every previously available song; old missing entries are separate."""
    for value in (before, after):
        if value.get("format") != "navidrome-song-ids-v1":
            raise ValueError("Expected snapshots made by navidrome_audit.py snapshot")
    if before.get("scope") != after.get("scope"):
        raise ValueError("Snapshots have different library scopes")

    def index(records):
        paths, ids = {}, {}
        for row in records:
            key = (row["library_id"], row["path"])
            if key in paths or row["id"] in ids:
                raise ValueError("Snapshot contains duplicate paths or song IDs")
            paths[key] = row
            ids[row["id"]] = row
        return paths, ids

    _, before_ids = index(before["records"])
    after_paths, after_ids = index(after["records"])
    changed_ids, newly_missing, removed, moved = [], [], [], []
    checked, retained, changed_pids = 0, 0, 0
    for old in before["records"]:
        if old["missing"]:
            continue
        checked += 1
        new = after_paths.get((old["library_id"], old["path"]))
        same_id = after_ids.get(old["id"])
        if same_id:
            if same_id["missing"]:
                newly_missing.append({"before": old, "after": same_id})
            else:
                retained += 1
                changed_pids += old.get("pid") != same_id.get("pid")
                if (old["library_id"], old["path"]) != (same_id["library_id"], same_id["path"]):
                    moved.append({"before": old, "after": same_id})
        elif new and new["id"] != old["id"]:
            changed_ids.append({"before": old, "after": new})
        else:
            removed.append(old)
    if not checked:
        raise ValueError("Before snapshot has no available songs to verify")
    added = [row for row in after["records"] if row["id"] not in before_ids and not row["missing"]]
    return {
        "ok": not (changed_ids or newly_missing or removed),
        "checked_available": checked, "retained_song_ids": retained,
        "changed_pid_with_same_song_id": changed_pids,
        "already_missing_before": sum(bool(row["missing"]) for row in before["records"]),
        "changed_song_ids": changed_ids, "newly_missing": newly_missing,
        "removed": removed, "moved_with_same_song_id": moved, "added": added,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    lookup_parser = commands.add_parser("lookup", help="Identify importer UUID paths, including historical merges/deletions")
    lookup_parser.add_argument("--importer-db", type=Path, default=Path(os.getenv("INGESTOR_STATE_DIR", "/data/state")) / "ingestor.sqlite")
    lookup_parser.add_argument("--user", required=True, help="Importer library user; never inferred from a Navidrome library ID")
    lookup_parser.add_argument("paths", nargs="+")
    missing_parser = commands.add_parser("missing", help="List Navidrome's missing songs with their retained titles")
    capture_parser = commands.add_parser("snapshot", help="Capture the actual Navidrome song IDs after a finished scan")
    for subparser in (missing_parser, capture_parser):
        subparser.add_argument("--navidrome-db", type=Path, required=True)
        subparser.add_argument("--library-id", type=int, help="Optional Navidrome numeric library ID")
    missing_parser.add_argument("--importer-db", type=Path)
    missing_parser.add_argument("--user", help="Required with --importer-db to attach scoped importer history")
    compare_parser = commands.add_parser("compare", help="Compare before/after snapshots; exit 1 if any available song lost its ID")
    compare_parser.add_argument("before", type=Path)
    compare_parser.add_argument("after", type=Path)
    for subparser in (lookup_parser, missing_parser, capture_parser, compare_parser):
        subparser.add_argument("--output", type=Path, help="Write a new JSON file; existing files are never overwritten")
    args = parser.parse_args(argv)
    try:
        if args.command == "lookup":
            with readonly(args.importer_db) as con:
                result = [lookup(con, args.user, value) for value in args.paths]
        elif args.command == "compare":
            result = compare(json.loads(args.before.read_text()), json.loads(args.after.read_text()))
        else:
            result = snapshot(args.navidrome_db, args.library_id)
            if args.command == "missing":
                result["format"] = "navidrome-missing-files-v1"
                if bool(args.importer_db) != bool(args.user):
                    raise ValueError("Supply both --importer-db and --user to attach importer history")
                result["records"] = [row for row in result["records"] if row["missing"]]
                if args.importer_db:
                    if args.library_id is None:
                        raise ValueError("Supply --library-id when correlating one importer user with Navidrome")
                    with readonly(args.importer_db) as con:
                        for row in result["records"]:
                            try:
                                importer_id(row["path"])
                            except ValueError:
                                row["importer"] = {"status": "NOT_AN_IMPORTER_UUID_PATH"}
                            else:
                                row["importer"] = lookup(con, args.user, row["path"])
        payload = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as out:
                out.write(payload)
        else:
            sys.stdout.write(payload)
        return 1 if args.command == "compare" and not result["ok"] else 0
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"error: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
