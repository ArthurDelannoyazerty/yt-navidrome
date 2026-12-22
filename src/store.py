"""Durable application state for sources, logical tracks, origins and assets."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from audio_tags import REPAIRABLE_ISSUES
from audio_analysis_schema import SCHEMA as AUDIO_ANALYSIS_SCHEMA
from language_review_schema import SCHEMA as LANGUAGE_REVIEW_SCHEMA
from artwork import SCHEMA as ARTWORK_SCHEMA, Artwork, transfer_origin
from library_query import track_where
from common import LIBRARY, STATE, utcnow, user_name
from source_metadata import SCHEMA as METADATA_SCHEMA, correction_revision, prepare_correction
from state_machines import (
    JOB, JOB_CONTROL, SOURCE, RECEIPT, DOWNLOAD_PERMISSION, COMMIT_STAGES, JOB_STAGES, SOURCE_INACTIVE,
    SOURCE_PURGING, JobPhase, InvalidTransition, job_phase, receipt_state,
    guard_schema, validate_database,
)

SCHEMA_VERSION = 12


class JobCancelled(RuntimeError):
    """A durable user cancellation, distinct from service shutdown."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
 name TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS sources (
 id TEXT PRIMARY KEY,
 user_id TEXT NOT NULL REFERENCES users(name),
 provider TEXT NOT NULL,
 source_key TEXT NOT NULL,
 url TEXT NOT NULL,
 title TEXT NOT NULL,
 is_playlist INTEGER NOT NULL,
 monitored INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'PENDING',
 error TEXT,
 synced_at TEXT,
 next_sync REAL NOT NULL DEFAULT 0,
 playlist_path TEXT,
 UNIQUE(user_id, provider, source_key)
);

CREATE TABLE IF NOT EXISTS tracks (
 id TEXT PRIMARY KEY,
 user_id TEXT NOT NULL REFERENCES users(name),
 title TEXT NOT NULL,
 first_seen_at TEXT,
 playlist_discovered_at TEXT,
 discovered_at TEXT,
 discovery_basis TEXT NOT NULL,
 health TEXT NOT NULL DEFAULT 'UNAVAILABLE',
 operation_state TEXT NOT NULL DEFAULT 'IDLE',
 operation_kind TEXT,
 operation_error TEXT,
 file_path TEXT,
 temp_path TEXT,
 choices TEXT NOT NULL DEFAULT '[]',
 selected TEXT,
 pending_operation TEXT,
 beets_id INTEGER,
 matched_title TEXT,
 mbid TEXT,
 release_id TEXT,
 current_origin_id TEXT,
 current_asset_id INTEGER,
 temporary_candidate_sha256 TEXT,
 metadata_source TEXT NOT NULL DEFAULT 'unknown',
 metadata_edited INTEGER NOT NULL DEFAULT 0,
 metadata_reviewed_at TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_track_per_recording
 ON tracks(user_id, mbid) WHERE mbid IS NOT NULL AND mbid <> '';
CREATE INDEX IF NOT EXISTS track_user_health
 ON tracks(user_id, health, operation_state);
CREATE TABLE IF NOT EXISTS album_track_locks (
 user_id TEXT NOT NULL REFERENCES users(name),
 track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
 locked_at TEXT NOT NULL,
 PRIMARY KEY(user_id,track_id)
);

CREATE TABLE IF NOT EXISTS track_origins (
 id TEXT PRIMARY KEY,
 track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
 user_id TEXT NOT NULL REFERENCES users(name),
 provider TEXT NOT NULL,
 media_key TEXT NOT NULL,
 url TEXT NOT NULL,
 title TEXT NOT NULL,
 channel TEXT,
 downloadable INTEGER NOT NULL DEFAULT 1,
 is_discovery INTEGER NOT NULL DEFAULT 1,
 availability TEXT NOT NULL DEFAULT 'UNKNOWN',
 download_enabled INTEGER NOT NULL DEFAULT 1,
 disabled_at TEXT,
 disabled_reason TEXT,
 first_seen_at TEXT NOT NULL,
 playlist_discovered_at TEXT,
 last_seen_at TEXT NOT NULL,
 last_download_at TEXT,
 last_error TEXT,
 UNIQUE(user_id, provider, media_key)
);
CREATE INDEX IF NOT EXISTS origin_track ON track_origins(track_id);

CREATE TABLE IF NOT EXISTS spotify_audio_links (
 spotify_origin_id TEXT PRIMARY KEY REFERENCES track_origins(id) ON DELETE CASCADE,
 audio_origin_id TEXT NOT NULL REFERENCES track_origins(id) ON DELETE CASCADE,
 resolver_version TEXT,
 resolved_metadata TEXT NOT NULL DEFAULT '{}',
 resolved_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS spotify_audio_origin ON spotify_audio_links(audio_origin_id);

CREATE TABLE IF NOT EXISTS origin_identity_rejections (
 origin_id TEXT NOT NULL REFERENCES track_origins(id) ON DELETE CASCADE,
 mbid TEXT NOT NULL,
 created_at TEXT NOT NULL,
 PRIMARY KEY(origin_id, mbid)
);

CREATE TABLE IF NOT EXISTS memberships (
 source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
 entry_id TEXT NOT NULL,
 origin_id TEXT NOT NULL REFERENCES track_origins(id) ON DELETE CASCADE,
 added_at TEXT,
 position INTEGER NOT NULL,
 PRIMARY KEY(source_id, entry_id)
);

-- A durable source-to-origin association survives playlist resyncs. Memberships
-- alone are not sufficient to identify files to clean up after entries change.
CREATE TABLE IF NOT EXISTS source_origins (
 source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
 origin_id TEXT NOT NULL REFERENCES track_origins(id) ON DELETE CASCADE,
 PRIMARY KEY(source_id, origin_id)
);
CREATE INDEX IF NOT EXISTS source_origin_origin ON source_origins(origin_id);
CREATE INDEX IF NOT EXISTS membership_origin ON memberships(origin_id);

CREATE TABLE IF NOT EXISTS assets (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
 origin_id TEXT REFERENCES track_origins(id) ON DELETE SET NULL,
 path TEXT NOT NULL,
 state TEXT NOT NULL,
 created_at TEXT NOT NULL,
 activated_at TEXT,
 replaced_at TEXT,
 sha256 TEXT,
 size_bytes INTEGER,
 mtime_ns INTEGER,
 downloader_name TEXT,
 downloader_version TEXT,
 source_url TEXT,
 error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_current_asset
 ON assets(track_id) WHERE state='CURRENT';
CREATE INDEX IF NOT EXISTS asset_track ON assets(track_id, state);

CREATE TABLE IF NOT EXISTS identity_history (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 user_id TEXT NOT NULL,
 track_id TEXT,
 origin_id TEXT,
 origin_provider TEXT,
 origin_media_key TEXT,
 origin_url TEXT,
 previous_mbid TEXT,
 previous_release_id TEXT,
 previous_title TEXT,
 new_mbid TEXT,
 new_release_id TEXT,
 new_title TEXT,
 changed_at TEXT NOT NULL,
 reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS identity_history_track
 ON identity_history(user_id, track_id, changed_at);

CREATE TABLE IF NOT EXISTS ignored_tracks (
 id TEXT PRIMARY KEY,
 user_id TEXT NOT NULL REFERENCES users(name),
 mbid TEXT,
 title TEXT NOT NULL,
 created_at TEXT NOT NULL,
 reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ignored_recording
 ON ignored_tracks(user_id, mbid) WHERE mbid IS NOT NULL AND mbid <> '';

CREATE TABLE IF NOT EXISTS ignored_origins (
 user_id TEXT NOT NULL REFERENCES users(name),
 provider TEXT NOT NULL,
 media_key TEXT NOT NULL,
 url TEXT NOT NULL,
 title TEXT NOT NULL,
 ignored_track_id TEXT NOT NULL REFERENCES ignored_tracks(id) ON DELETE CASCADE,
 created_at TEXT NOT NULL,
 PRIMARY KEY(user_id, provider, media_key)
);

CREATE TABLE IF NOT EXISTS integrity_issues (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 user_id TEXT NOT NULL REFERENCES users(name),
 issue_key TEXT NOT NULL,
 track_id TEXT REFERENCES tracks(id) ON DELETE CASCADE,
 asset_id INTEGER REFERENCES assets(id) ON DELETE SET NULL,
 kind TEXT NOT NULL,
 severity TEXT NOT NULL,
 message TEXT NOT NULL,
 details TEXT NOT NULL DEFAULT '{}',
 detected_at TEXT NOT NULL,
 resolved_at TEXT,
 UNIQUE(user_id, issue_key)
);
CREATE INDEX IF NOT EXISTS integrity_active
 ON integrity_issues(user_id, resolved_at, severity);

CREATE TABLE IF NOT EXISTS jobs (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 user_id TEXT NOT NULL,
 kind TEXT NOT NULL,
 target TEXT NOT NULL,
 payload TEXT NOT NULL DEFAULT '{}',
 state TEXT NOT NULL DEFAULT 'PENDING',
 error TEXT,
 created_at TEXT NOT NULL,
 finished_at TEXT,
 not_before REAL NOT NULL DEFAULT 0,
 defer_count INTEGER NOT NULL DEFAULT 0,
 download_failures INTEGER NOT NULL DEFAULT 0,
 cancel_requested INTEGER NOT NULL DEFAULT 0,
 stage TEXT NOT NULL DEFAULT 'queued'
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_job
 ON jobs(kind, target) WHERE state IN ('PENDING', 'RUNNING');

CREATE TABLE IF NOT EXISTS operation_receipts (
 operation_id TEXT PRIMARY KEY,
 user_id TEXT NOT NULL,
 source_track_id TEXT,
 target_track_id TEXT,
 action TEXT NOT NULL,
 result TEXT NOT NULL DEFAULT '{}',
 completed_at TEXT NOT NULL,
 finalized_at TEXT
);
CREATE INDEX IF NOT EXISTS operation_receipt_user
 ON operation_receipts(user_id, completed_at);
CREATE INDEX IF NOT EXISTS operation_receipt_finalized
 ON operation_receipts(completed_at DESC) WHERE finalized_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 at TEXT NOT NULL,
 level TEXT NOT NULL,
 message TEXT NOT NULL,
 user_id TEXT,
 target TEXT
);

CREATE TABLE IF NOT EXISTS settings (
 key TEXT PRIMARY KEY,
 value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_clock (
 host TEXT PRIMARY KEY,
 next_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS musicbrainz_waiters (
 id TEXT PRIMARY KEY,
 request_id TEXT NOT NULL,
 priority INTEGER NOT NULL,
 requested_at REAL NOT NULL,
 expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS musicbrainz_waiter_order
 ON musicbrainz_waiters(priority,requested_at,id);
CREATE TABLE IF NOT EXISTS quota (
 day TEXT PRIMARY KEY,
 used INTEGER NOT NULL
);
"""

# SQLite maintains membership when a receipt is finalized or its artwork flag
# is consumed. Keep the query predicate identical so it can use the sparse index.
RECEIPT_FOLLOWUP = """finalized_at IS NOT NULL AND CASE WHEN json_valid(result) THEN
 (json_extract(result, '$.reingest_origin_id') <> '' OR json_extract(result, '$.artwork_pending') = 1)
 END"""
SCHEMA += f"""
CREATE INDEX IF NOT EXISTS operation_receipt_followup
 ON operation_receipts(completed_at DESC) WHERE {RECEIPT_FOLLOWUP};
"""

DROP_ORDER = [
    "language_change_members", "language_changes",
    "audio_analysis_tracks", "audio_analysis_cache",
    "spotify_audio_links",
    "artwork_preferences", "artwork_candidates",
    "metadata_artist_aliases",
    "origin_identity_rejections", "origin_metadata", "identification_reports", "integrity_issues", "ignored_origins", "ignored_tracks", "identity_history",
    "assets", "source_origins", "memberships", "track_origins", "tracks", "operation_receipts",
    "jobs", "sources", "state_transition_log",
    "events", "settings", "musicbrainz_waiters", "api_clock", "quota", "users",
]


def _downloads_from_origin(payload: dict) -> bool:
    """Source disabling concerns network audio, not a review of retained bytes."""
    actions = {"ingest", "redownload", "reprocess", "replace_source"}
    mode = payload.get("mode", "ingest")
    if mode == "resume":
        action = payload.get("action") or payload.get("pending_action") or "ingest"
        return action in actions and not payload.get("reviewed_correction")
    return mode in actions


def redact(message: Any) -> str:
    """Remove configured API secrets and common sensitive URL parameters."""
    message = str(message)
    for key in ("YT_API_KEY", "ACOUSTID_API_KEY"):
        if os.getenv(key):
            message = message.replace(os.environ[key], "[REDACTED]")
    return re.sub(
        r"(?i)([?&](?:key|token|sig|signature|expire|client)=)[^&\s]+",
        r"\1[REDACTED]",
        message,
    )


def _earliest(*values: str | None) -> str | None:
    present = [value for value in values if value]
    return min(present) if present else None


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or STATE / "ingestor.sqlite"

    @contextmanager
    def db(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA temp_store=MEMORY")
        try:
            with con:
                yield con
        finally:
            con.close()

    def _tables(self, con) -> set[str]:
        return {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }

    def init(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as con:
            con.execute("PRAGMA journal_mode=WAL")
            version = con.execute("PRAGMA user_version").fetchone()[0]
            tables = self._tables(con)

            if version == 0 and tables:
                # Version 0 is the pre-provider-aware schema. Refuse to silently
                # destroy a populated database.
                populated = 0
                for table in ("tracks", "sources", "memberships"):
                    if table in tables:
                        populated += con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                if populated:
                    raise RuntimeError(
                        "The unversioned database contains data. Back it up and migrate or "
                        "start with an empty state directory before using schema v2."
                    )
                con.execute("PRAGMA foreign_keys=OFF")
                for table in DROP_ORDER:
                    con.execute(f"DROP TABLE IF EXISTS {table}")
                con.execute("PRAGMA foreign_keys=ON")
                tables = set()

            if version not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, SCHEMA_VERSION):
                raise RuntimeError(
                    f"Unsupported database schema {version}; expected {SCHEMA_VERSION}. "
                    "Restore a backup or run a supported migration."
                )

            if version == 1:
                backup_dir = self.path.parent / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                destination = backup_dir / f"ingestor-schema-v1-{int(time.time())}.sqlite"
                target = sqlite3.connect(destination)
                try:
                    con.backup(target)
                finally:
                    target.close()
                # sqlite3's legacy transaction mode does not begin transactions
                # for DDL. Include every ALTER and user_version in one explicit unit.
                con.execute("BEGIN IMMEDIATE")
                self._migrate_v1(con)
                con.commit()
                version = 2

            if version == 2:
                self.backup_database("schema-v2")
                con.execute("BEGIN IMMEDIATE")
                if "temporary_candidate_sha256" not in {row["name"] for row in con.execute("PRAGMA table_info(tracks)")}:
                    con.execute("ALTER TABLE tracks ADD COLUMN temporary_candidate_sha256 TEXT")
                con.execute("PRAGMA user_version=3")
                con.commit()

            if version in (1, 2, 3):
                self.backup_database("schema-v3")
                con.execute("BEGIN IMMEDIATE")
                if "channel" not in {row["name"] for row in con.execute("PRAGMA table_info(track_origins)")}:
                    con.execute("ALTER TABLE track_origins ADD COLUMN channel TEXT")
                con.execute("PRAGMA user_version=4")
                con.commit()

            if version in (1, 2, 3, 4):
                self.backup_database("schema-v4")
                con.execute("BEGIN IMMEDIATE")
                for table, fields in (
                    ("track_origins", (("download_enabled", "INTEGER NOT NULL DEFAULT 1"),
                                       ("disabled_at", "TEXT"), ("disabled_reason", "TEXT"))),
                    ("jobs", (("download_failures", "INTEGER NOT NULL DEFAULT 0"),
                              ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
                              ("stage", "TEXT NOT NULL DEFAULT 'queued'"))),
                ):
                    columns = {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
                    for name, definition in fields:
                        if name not in columns:
                            con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                con.execute("PRAGMA user_version=5")
                con.commit()

            if version in (1, 2, 3, 4, 5):
                self.backup_database("schema-v5")
                con.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in con.execute("PRAGMA table_info(tracks)")}
                for name, definition in (
                    ("metadata_source", "TEXT NOT NULL DEFAULT 'unknown'"),
                    ("metadata_edited", "INTEGER NOT NULL DEFAULT 0"),
                    ("metadata_reviewed_at", "TEXT"),
                ):
                    if name not in columns:
                        con.execute(f"ALTER TABLE tracks ADD COLUMN {name} {definition}")
                # Missing identity alone is not proof that source metadata was chosen.
                con.execute("UPDATE tracks SET metadata_source='musicbrainz' WHERE mbid IS NOT NULL AND mbid<>'' AND metadata_source='unknown'")
                con.execute("UPDATE tracks SET metadata_source='pending' WHERE temporary_candidate_sha256 IS NOT NULL AND metadata_source='unknown'")
                con.execute("""UPDATE tracks SET metadata_source='source' WHERE metadata_source='unknown'
                    AND EXISTS(SELECT 1 FROM operation_receipts r WHERE r.target_track_id=tracks.id
                        AND r.action='RESTORE_SOURCE' AND r.finalized_at IS NOT NULL
                        AND NOT EXISTS(SELECT 1 FROM operation_receipts newer
                            WHERE newer.target_track_id=tracks.id AND newer.rowid>r.rowid
                            AND newer.action NOT IN ('COMMENT','REPAIR','SOURCE_LINKS','ARTWORK')))""")
                con.execute("PRAGMA user_version=6")
                con.commit()

            spotify_migration = ""
            if version in (1, 2, 3, 4, 5, 6, 7, 8):
                migration_version = con.execute("PRAGMA user_version").fetchone()[0]
                self.backup_database(f"schema-v{migration_version}")
                columns = {row["name"] for row in con.execute("PRAGMA table_info(track_origins)")}
                if "is_discovery" not in columns:
                    spotify_migration = "ALTER TABLE track_origins ADD COLUMN is_discovery INTEGER NOT NULL DEFAULT 1;\n"
            if version == 9:
                self.backup_database("schema-v9")
            if version == 10:
                self.backup_database("schema-v10")
            if version == 11:
                self.backup_database("schema-v11")
            validate_database(con)
            backfill = "" if version >= 9 else (
                "INSERT OR IGNORE INTO source_origins(source_id,origin_id) "
                "SELECT source_id,origin_id FROM memberships;\n"
            )
            # Attribution backfill, guards and version advance commit together.
            con.executescript("BEGIN IMMEDIATE;\n" + spotify_migration + SCHEMA + METADATA_SCHEMA + ARTWORK_SCHEMA + AUDIO_ANALYSIS_SCHEMA + LANGUAGE_REVIEW_SCHEMA
                              + backfill + guard_schema()
                              + f"\nPRAGMA user_version={SCHEMA_VERSION};\nCOMMIT;")
            con.executemany(
                "INSERT OR IGNORE INTO users VALUES (?)",
                [("admin",), ("guest",)],
            )

    def _migrate_v1(self, con):
        """Called inside an explicit transaction; tolerate old partial v1 ALTERs."""
        columns = {row["name"] for row in con.execute("PRAGMA table_info(jobs)")}
        for name, definition in (
            ("not_before", "REAL NOT NULL DEFAULT 0"),
            ("defer_count", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                con.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
        # Preserve staged approvals that v1's monitored-source resync requeued.
        for row in con.execute(
            """SELECT id,pending_operation,temp_path,choices FROM tracks
               WHERE operation_state IN ('QUEUED','RUNNING')
                 AND pending_operation IS NOT NULL AND temp_path IS NOT NULL
                 AND choices <> '[]'"""
        ).fetchall():
            if not Path(row["temp_path"]).is_file():
                continue
            try:
                pending = json.loads(row["pending_operation"] or "{}")
            except (TypeError, ValueError):
                continue
            action = str(pending.get("action") or "ingest").upper()
            con.execute(
                """UPDATE jobs SET state='CANCELLED',finished_at=?,error=?
                   WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')""",
                (utcnow(), "Cancelled during schema v2 migration: preserved staged approval candidate", row["id"]),
            )
            con.execute(
                """UPDATE tracks SET operation_state='NEEDS_APPROVAL',operation_kind=?,
                   operation_error=NULL,updated_at=? WHERE id=?""",
                (action, utcnow(), row["id"]),
            )
        con.execute("PRAGMA user_version=2")

    def backup_database(self, label: str) -> Path:
        """Create a consistent SQLite backup for future explicit migrations."""
        backup_dir = self.path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        destination = backup_dir / f"ingestor-{label}-{int(time.time())}.sqlite"
        source = sqlite3.connect(self.path)
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        return destination

    def rows(self, sql, args=()):
        with self.db() as con:
            return [dict(row) for row in con.execute(sql, args)]

    def one(self, sql, args=()):
        rows = self.rows(sql, args)
        return rows[0] if rows else None

    def execute(self, sql, args=()):
        with self.db() as con:
            return con.execute(sql, args).rowcount

    def update(self, table, row_id, **values):
        if table not in {
            "tracks", "sources", "jobs", "track_origins", "assets",
            "integrity_issues",
        }:
            raise ValueError("Invalid table")
        for field in ("error", "operation_error", "last_error"):
            if values.get(field):
                values[field] = redact(values[field])
        if not values:
            return 0
        assignments = ",".join(f"{key}=?" for key in values)
        return self.execute(
            f"UPDATE {table} SET {assignments} WHERE id=?",
            (*values.values(), row_id),
        )

    def add_user(self, name):
        self.execute("INSERT OR IGNORE INTO users VALUES (?)", (user_name(name),))

    def require_user(self, name):
        user_name(name)
        if not self.one("SELECT name FROM users WHERE name=?", (name,)):
            raise ValueError("Unknown user")
        return name

    def owned(self, table, target, user):
        if table not in {"sources", "tracks", "jobs", "track_origins"}:
            raise ValueError("Invalid table")
        row = self.one(f"SELECT * FROM {table} WHERE id=? AND user_id=?", (target, user))
        if not row:
            raise LookupError("Item not found for this user")
        return row

    def event(self, level, message, user=None, target=None):
        message = redact(message)
        self.execute(
            "INSERT INTO events(at,level,message,user_id,target) VALUES (?,?,?,?,?)",
            (utcnow(), level, message[:16000], user, target),
        )
        print(f"{level} {message}", flush=True)

    def setting(self, key, default=None):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_setting(self, key, value):
        self.execute(
            "INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    def enqueue(self, kind, target, user, payload=None, con=None):
        payload = dict(payload or {})
        if kind == "track":
            payload.setdefault("operation", uuid.uuid4().hex)
        args = (user, kind, target, json.dumps(payload), utcnow())
        sql = "INSERT OR IGNORE INTO jobs(user_id,kind,target,payload,created_at) VALUES (?,?,?,?,?)"
        if con is None:
            with self.db() as connection:
                connection.execute("BEGIN IMMEDIATE")
                return self.enqueue(kind, target, user, payload, con=connection)
        if kind == "track" and self._local_merge_reserved_locked(con, user, target):
            return False
        if kind == "album" and con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='album_changes'"
        ).fetchone():
            album_track = con.execute("SELECT track_id FROM album_changes WHERE id=?", (target,)).fetchone()
            if album_track and self._local_merge_reserved_locked(con, user, album_track["track_id"]):
                return False
        if kind == "track":
            has_albums = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='album_changes'").fetchone()
            if has_albums and con.execute("""SELECT 1 FROM jobs j JOIN album_changes a ON a.id=j.target
                WHERE j.kind='album' AND j.state IN ('PENDING','RUNNING') AND a.track_id=? AND j.user_id=? LIMIT 1""",
                (target, user)).fetchone():
                raise ValueError("An album-only operation is in progress for this track")
        if kind == "sync":
            source = con.execute("SELECT status FROM sources WHERE id=? AND user_id=?", (target, user)).fetchone()
            if not source or source["status"] in SOURCE_INACTIVE:
                return False
        if kind == "track" and con.execute(
            """SELECT 1 FROM source_origins so JOIN sources s ON s.id=so.source_id
               JOIN track_origins o ON o.id=so.origin_id
               WHERE o.track_id=? AND o.user_id=? AND s.user_id=?
                 AND s.status IN ('PURGING','PURGE_FAILED') LIMIT 1""", (target, user, user)
        ).fetchone():
            from source_purge import _plan
            for source in con.execute(
                "SELECT id FROM sources WHERE user_id=? AND status IN ('PURGING','PURGE_FAILED')", (user,)
            ).fetchall():
                exclusive, _ = _plan(con, source["id"], user)
                if target in exclusive:
                    raise ValueError("Source cleanup is in progress for this track")
        return con.execute(sql, args).rowcount > 0

    @staticmethod
    def _finish_cancelled_locked(con, job):
        if job["state"] in {"DONE", "FAILED", "CANCELLED"}:
            return
        target_state = JOB.send(job["state"], "cancel")
        con.execute("UPDATE jobs SET state=?,cancel_requested=1,finished_at=? WHERE id=?",
                    (target_state, utcnow(), job["id"]))
        if job["kind"] == "track":
            con.execute(
                """UPDATE tracks SET operation_state='STOPPED',operation_error=?,updated_at=?
                   WHERE id=? AND NOT EXISTS(SELECT 1 FROM jobs WHERE kind='track' AND target=?
                     AND id>? )""",
                ("Stopped by user; choose another video or enable this URL before retrying.",
                 utcnow(), job["target"], job["target"], job["id"]),
            )

    def request_job_cancellation(self, con, job, reason: str) -> str:
        """A durable cancel request never interrupts a filesystem commit.

        Callers may signal the event-loop task *after* this transaction commits.
        Delayed jobs use PENDING + not_before and are cancelled here immediately.
        """
        if job["state"] not in {"PENDING", "RUNNING"}:
            return "TERMINAL"
        payload = json.loads(job["payload"] or "{}")
        committed = con.execute("SELECT 1 FROM operation_receipts WHERE operation_id=?",
                                (payload.get("operation"),)).fetchone()
        stage = STATE / "staging" / job["target"]
        if (committed or job["stage"] in COMMIT_STAGES
                or (job["kind"] == "track" and (stage / "apply-request.json").exists())):
            payload["stop_after_commit"] = True
            con.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps(payload), job["id"]))
            JOB_CONTROL.send("COMMITTING", "request_stop_after_commit")
            return "COMMITTING"
        phase = job_phase(dict(job), time.time())
        if phase == JobPhase.CANCELLING:
            return "CANCELLING"
        JOB_CONTROL.send(phase, "cancel" if job["state"] == "PENDING" else "request_cancel")
        con.execute("UPDATE jobs SET cancel_requested=1,error=? WHERE id=?", (redact(reason), job["id"]))
        if job["state"] == "PENDING":
            self._finish_cancelled_locked(con, job)
            return "CANCELLED"
        return "CANCELLING"

    def transition_source(self, con, source_id: str, user: str, event: str, **fields):
        source = con.execute("SELECT * FROM sources WHERE id=? AND user_id=?", (source_id, user)).fetchone()
        if not source:
            raise LookupError("Source not found for this library user")
        target = SOURCE.send(source["status"], event)
        allowed = {"monitored", "next_sync", "error", "playlist_path", "synced_at", "title"}
        if not fields.keys() <= allowed:
            raise ValueError("Invalid source transition fields")
        if target in SOURCE_INACTIVE:
            fields.update(monitored=0, next_sync=0)
        fields["status"] = target
        assignments = ",".join(f"{key}=?" for key in fields)
        con.execute(f"UPDATE sources SET {assignments} WHERE id=? AND user_id=?",
                    (*fields.values(), source_id, user))
        return target

    def job_checkpoint(self, job_id: int, stage: str | None = None):
        """Serialize stop requests with stage boundaries, before any publication."""
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job or job["state"] == "CANCELLED" or job["cancel_requested"]:
                raise JobCancelled("Track operation was stopped")
            next_stage = stage or job["stage"]
            payload = json.loads(job["payload"] or "{}")
            if next_stage not in COMMIT_STAGES and payload.get("stop_after_commit"):
                receipt = con.execute("SELECT finalized_at FROM operation_receipts WHERE operation_id=?",
                                      (payload.get("operation"),)).fetchone()
                applying = (STATE / "staging" / job["target"] / "apply-request.json").exists()
                # Recover an already-started swap/receipt before stopping. A mere
                # queued stage after restart is not evidence that cleanup is safe.
                unfinished = (receipt is not None and receipt["finalized_at"] is None) or (receipt is None and applying)
                if not unfinished:
                    raise JobCancelled("Source removed; committed work finished at a safe boundary")
            if stage:
                if stage not in JOB_STAGES:
                    raise InvalidTransition(f"Unknown job stage: {stage!r}")
                con.execute("UPDATE jobs SET stage=? WHERE id=?", (stage, job_id))

    def finish_job(self, job_id: int):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                return
            if job["cancel_requested"] or job["state"] == "CANCELLED":
                self._finish_cancelled_locked(con, job)
            elif job["state"] == "RUNNING":
                con.execute("UPDATE jobs SET state=?,finished_at=?,error=NULL WHERE id=?",
                            (JOB.send(job["state"], "finish"), utcnow(), job_id))
                if job["kind"] == "album":
                    from album_covers import follow_up
                    follow_up(self, con, job)

    def finish_cancelled_job(self, job_id: int):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job:
                self._finish_cancelled_locked(con, job)

    def fail_job(self, job, kind: str, error: str, *, stopped: bool = False):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            current = con.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
            if not current:
                return
            if current["cancel_requested"] or current["state"] == "CANCELLED":
                self._finish_cancelled_locked(con, current)
                return
            if current["state"] not in {"PENDING", "RUNNING"}:
                return
            con.execute("UPDATE jobs SET state=?,error=?,finished_at=? WHERE id=?",
                        (JOB.send(current["state"], "fail"), redact(error), utcnow(), job["id"]))
            if job["kind"] == "track":
                con.execute("UPDATE tracks SET operation_state=?,operation_kind=?,operation_error=?,updated_at=? WHERE id=?",
                            ("STOPPED" if stopped else "FAILED", kind.upper(), redact(error), utcnow(), job["target"]))
            elif job["kind"] == "sync":
                con.execute("UPDATE sources SET status='FAILED',error=? WHERE id=? AND status NOT IN ('REMOVED','PURGING','PURGE_FAILED')", (redact(error), job["target"]))
            elif job["kind"] == "purge_source":
                con.execute("UPDATE sources SET status='PURGE_FAILED',error=? WHERE id=? AND user_id=? AND status='PURGING'",
                            (redact(error), job["target"], job["user_id"]))
            elif job["kind"] == "album":
                con.execute("UPDATE album_changes SET error=? WHERE id=? AND user_id=?",
                            (redact(error), job["target"], job["user_id"]))

    def disable_origin(self, track_id: str, origin_id: str, user: str, reason: str = "Disabled by user"):
        """Disable network use without removing audio, provenance or memberships."""
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            origin = con.execute("SELECT * FROM track_origins WHERE id=? AND track_id=? AND user_id=?",
                                 (origin_id, track_id, user)).fetchone()
            if not origin:
                raise LookupError("Origin not found on this track in the selected library")
            if not origin["downloadable"]:
                raise ValueError("This origin provides metadata only; it has no audio download to disable")
            if origin["download_enabled"]:
                DOWNLOAD_PERMISSION.send("ENABLED", "disable")
            con.execute("UPDATE track_origins SET download_enabled=0,disabled_at=COALESCE(disabled_at,?),disabled_reason=? WHERE id=?",
                        (utcnow(), redact(reason)[:1000], origin_id))
            job = con.execute("SELECT * FROM jobs WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')",
                              (track_id,)).fetchone()
            result = {"origin_id": origin_id, "cancelled": False, "cancellation_pending": False,
                      "publication_finishing": False, "job_id": None}
            payload = json.loads(job["payload"] or "{}") if job else {}
            if job and payload.get("origin_id") == origin_id and _downloads_from_origin(payload):
                directory = STATE / "staging" / track_id
                committed = con.execute("SELECT 1 FROM operation_receipts WHERE operation_id=?",
                                        (payload.get("operation"),)).fetchone()
                # A process may already have written/moved the new file. Complete
                # its recoverable publication rather than interrupting its commit.
                if job["stage"] in {"applying", "publishing"} or (directory / "apply-request.json").exists() or committed:
                    result["publication_finishing"] = True
                else:
                    con.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job["id"],))
                    result["job_id"] = job["id"]
                    if job["state"] == "PENDING":
                        self._finish_cancelled_locked(con, job)
                        result["cancelled"] = True
                    else:
                        result["cancellation_pending"] = True
            return result

    def enable_origin(self, track_id: str, origin_id: str, user: str):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            origin = con.execute("SELECT * FROM track_origins WHERE id=? AND track_id=? AND user_id=?",
                                 (origin_id, track_id, user)).fetchone()
            if not origin:
                raise LookupError("Origin not found on this track in the selected library")
            if not origin["downloadable"]:
                raise ValueError("This origin provides metadata only")
            if not origin["download_enabled"]:
                DOWNLOAD_PERMISSION.send("DISABLED", "enable")
            changed = con.execute(
                "UPDATE track_origins SET download_enabled=1,disabled_at=NULL,disabled_reason=NULL WHERE id=? AND track_id=? AND user_id=?",
                (origin_id, track_id, user),
            ).rowcount
            if not changed:
                raise LookupError("Origin not found on this track in the selected library")
        return {"message": "Video enabled. Retry explicitly when ready."}

    def disabled_origins(self, user: str):
        self.require_user(user)
        return self.rows(
            """SELECT o.*,COALESCE(t.matched_title,t.title) AS track_title,t.health,t.operation_state
               FROM track_origins o JOIN tracks t ON t.id=o.track_id
               WHERE o.user_id=? AND o.download_enabled=0 ORDER BY o.disabled_at DESC,o.id""", (user,),
        )

    @staticmethod
    def _can_merge_local(track, origins):
        """Only failed/stopped unavailable-video placeholders without audio."""
        reason = "video unavailable, private, or removed"
        return (
            track["operation_state"] in {"FAILED", "STOPPED"}
            and track["health"] in {"UNAVAILABLE", "MISSING"}
            and not track["current_asset_id"] and not track["file_path"] and not track["beets_id"]
            and any(o["provider"] == "youtube" and (
                reason in (o["disabled_reason"] or "").lower()
                or "replacement video is unavailable" in (o["disabled_reason"] or "").lower()
                or reason in (o["last_error"] or "").lower()
                or (o["availability"] == "UNAVAILABLE" and reason in (track["operation_error"] or "").lower())
            ) for o in origins)
        )

    @staticmethod
    def _local_merge_reserved_locked(con, user, track_id, except_job=None):
        return con.execute(
            """SELECT 1 FROM jobs WHERE user_id=? AND kind='track'
               AND state IN ('PENDING','RUNNING') AND json_extract(payload,'$.mode')='merge_local'
               AND json_extract(payload,'$.target_id')=? AND id<>COALESCE(?, -1)""",
            (user, track_id, except_job),
        ).fetchone()

    def local_merge_candidates(self, track_id, user, query="", page=1, limit=40):
        self.require_user(user)
        self.owned("tracks", track_id, user)
        where, params = track_where(user, "AVAILABLE", query)
        where += """ AND t.id<>? AND t.operation_state='IDLE' AND t.current_asset_id IS NOT NULL
            AND t.file_path=a.path AND a.state='CURRENT' AND a.track_id=t.id AND a.sha256 IS NOT NULL
            AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.user_id=t.user_id AND j.kind='track'
                AND j.state IN ('PENDING','RUNNING') AND
                (j.target=t.id OR (json_extract(j.payload,'$.mode')='merge_local'
                AND json_extract(j.payload,'$.target_id')=t.id)))"""
        with self.db() as con:
            con.execute("BEGIN")
            total = con.execute(
                f"SELECT COUNT(*) FROM tracks t JOIN assets a ON a.id=t.current_asset_id WHERE {where}",
                (*params, track_id),
            ).fetchone()[0]
            rows = con.execute(
                f"""SELECT t.id,t.title,t.matched_title,t.discovered_at,t.mbid
                    FROM tracks t JOIN assets a ON a.id=t.current_asset_id WHERE {where}
                    ORDER BY COALESCE(NULLIF(t.matched_title,''),t.title) COLLATE NOCASE,t.id LIMIT ? OFFSET ?""",
                (*params, track_id, limit, (page - 1) * limit),
            ).fetchall()
        return {"tracks": [dict(row) for row in rows], "total": total, "page": page, "limit": limit}

    def _local_merge_pair_locked(self, con, source_id, target_id, user, *, job_id=None):
        if source_id == target_id:
            raise ValueError("Choose a different existing track")
        source = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (source_id, user)).fetchone()
        target = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (target_id, user)).fetchone()
        if not source or not target:
            raise LookupError("Both tracks must belong to the selected library")
        origins = con.execute("SELECT * FROM track_origins WHERE track_id=? ORDER BY id", (source_id,)).fetchall()
        if job_id is None:
            if not self._can_merge_local(source, origins):
                raise ValueError("Only an unavailable video without local audio can be merged")
        elif source["operation_state"] != "RUNNING" or source["operation_kind"] != "MERGE_LOCAL":
            raise ValueError("The unavailable entry changed; reopen the merge")
        if (source["health"] not in {"UNAVAILABLE", "MISSING"} or source["current_asset_id"]
                or source["file_path"] or source["beets_id"] or not origins
                or con.execute("SELECT 1 FROM assets WHERE track_id=?", (source_id,)).fetchone()):
            raise ValueError("The source has audio history; refusing to discard it")
        if target["health"] != "AVAILABLE" or target["operation_state"] != "IDLE":
            raise ValueError("Choose an idle, playable local track")
        asset = con.execute(
            "SELECT * FROM assets WHERE id=? AND track_id=? AND state='CURRENT'",
            (target["current_asset_id"], target_id),
        ).fetchone()
        if not asset or not asset["sha256"] or target["file_path"] != asset["path"]:
            raise ValueError("The destination has no verified current audio")
        for identity in (source_id, target_id):
            if con.execute(
                """SELECT 1 FROM jobs WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')
                   AND id<>COALESCE(?, -1)""", (identity, job_id),
            ).fetchone() or self._local_merge_reserved_locked(con, user, identity, job_id):
                raise ValueError("Finish the current track operation before merging")
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='album_changes'").fetchone() and con.execute(
                """SELECT 1 FROM jobs j JOIN album_changes a ON a.id=j.target
                   WHERE j.kind='album' AND a.track_id=? AND j.state IN ('PENDING','RUNNING')""",
                (identity,),
            ).fetchone():
                raise ValueError("An album-only operation is pending for this music")
            if con.execute("""SELECT 1 FROM source_origins so JOIN sources s ON s.id=so.source_id
                    JOIN track_origins o ON o.id=so.origin_id WHERE o.track_id=?
                    AND s.status IN ('PURGING','PURGE_FAILED')""", (identity,)).fetchone():
                raise ValueError("Finish source cleanup before merging")
            if (STATE / "staging" / identity / "apply-request.json").exists():
                raise ValueError("Retry the interrupted metadata application before merging")
        return source, target, origins, asset

    def queue_local_merge(self, source_id, target_id, user):
        """Reserve the placeholder and its destination until receipt cleanup finishes."""
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            source, target, origins, asset = self._local_merge_pair_locked(con, source_id, target_id, user)
            payload = {"mode": "merge_local", "target_id": target_id, "asset_id": asset["id"],
                       "asset_sha256": asset["sha256"], "origin_ids": [o["id"] for o in origins]}
            if not self.enqueue("track", source_id, user, payload, con=con):
                raise ValueError("The unavailable entry already has an active job")
            con.execute("""UPDATE tracks SET operation_state='QUEUED',operation_kind='MERGE_LOCAL',
                operation_error=NULL,updated_at=? WHERE id=?""", (utcnow(), source_id))
        return {"message": "Local merge queued. Existing audio is kept; discovery and playlists will be combined."}

    def commit_local_merge(self, job, payload, operation):
        """Move associations, not audio; the receipt finalizer rewrites tags/playlists."""
        source_id, target_id, user = job["target"], payload["target_id"], job["user_id"]
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            source, target, origins, asset = self._local_merge_pair_locked(
                con, source_id, target_id, user, job_id=job["id"],
            )
            if ([o["id"] for o in origins] != payload["origin_ids"]
                    or asset["id"] != payload["asset_id"] or asset["sha256"] != payload["asset_sha256"]):
                raise ValueError("Tracks or current audio changed; reopen the merge")
            # Memberships, Spotify links and source metadata reference origin IDs.
            # Preserve disabled URLs so a monitored sync cannot re-download them.
            con.execute("UPDATE track_origins SET track_id=? WHERE track_id=?", (target_id, source_id))
            con.execute("UPDATE artwork_candidates SET track_id=? WHERE track_id=?", (target_id, source_id))
            con.execute("UPDATE identity_history SET track_id=? WHERE track_id=? AND user_id=?",
                        (target_id, source_id, user))
            con.execute("UPDATE tracks SET first_seen_at=?,playlist_discovered_at=? WHERE id=?", (
                _earliest(target["first_seen_at"], source["first_seen_at"]),
                _earliest(target["playlist_discovered_at"], source["playlist_discovered_at"]), target_id,
            ))
            self._recompute_discovery_locked(con, target_id)
            for origin in origins:
                self._insert_history_locked(con, {
                    "source_track": dict(source), "working_track": dict(target), "origin": dict(origin),
                }, dict(target), "merge_local")
            result = {"kind": "DEDUPLICATED", "local_merge": True, "source_id": source_id,
                      "target_id": target_id, "source_orphan": True, "new_path": asset["path"]}
            self._record_receipt_locked(con, operation, user, source_id, target_id, "merge_local", result)
        return result

    def queue_replacement(self, track_id: str, user: str, url: str):
        from providers import parse_source
        ref = parse_source(url)
        if ref.provider != "youtube" or ref.is_playlist:
            raise ValueError("Choose a single YouTube video as replacement audio")
        media_key = ref.key.split(":", 1)[1]
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            track = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (track_id, user)).fetchone()
            if not track:
                raise LookupError("Track not found for this user")
            if con.execute("SELECT 1 FROM jobs WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')", (track_id,)).fetchone():
                raise ValueError("Stop the current download and wait until it has stopped before choosing another video")
            if track["operation_kind"] == "SPOTIFY_LINK" and track["operation_state"] in {"QUEUED", "RUNNING", "DEFERRED"}:
                raise ValueError("Wait for the Spotify link to finish updating this track")
            if (STATE / "staging" / track_id / "apply-request.json").exists():
                raise ValueError("Retry the previous metadata application before choosing a replacement video")
            if self._origin_ignored(con, user, ref.provider, media_key):
                raise ValueError("This video URL is ignored. Restore that specific URL before using it.")
            origin = con.execute("SELECT * FROM track_origins WHERE user_id=? AND provider=? AND media_key=?",
                                 (user, ref.provider, media_key)).fetchone()
            if origin and origin["track_id"] != track_id:
                raise ValueError("This video already belongs to another library track. Review that track instead of silently merging its identity.")
            if origin and not origin["download_enabled"]:
                raise ValueError("This video is disabled. Enable it explicitly before selecting it again.")
            origin_id = origin["id"] if origin else str(uuid.uuid4())
            if not origin:
                now = utcnow()
                con.execute(
                    """INSERT INTO track_origins(id,track_id,user_id,provider,media_key,url,title,
                       downloadable,first_seen_at,last_seen_at) VALUES (?,?,?,?,?,?,?,1,?,?)""",
                    (origin_id, track_id, user, ref.provider, media_key, ref.url, track["title"], now, now),
                )
            payload = {"mode": "replace_source", "origin_id": origin_id, "source_key": ref.key,
                       "expected_mbid": track["mbid"], "expected_asset_id": track["current_asset_id"]}
            if not self.enqueue("track", track_id, user, payload, con=con):
                raise ValueError("This track already has an active job")
            con.execute("UPDATE tracks SET operation_state='QUEUED',operation_kind='REPLACE_SOURCE',operation_error=NULL,pending_operation=NULL,updated_at=? WHERE id=?",
                        (utcnow(), track_id))
        return {"message": "Replacement video queued. Existing audio and playlists are kept until validation succeeds.",
                "origin_id": origin_id}

    def defer_job(self, job_id: int, reason: str, *, retry_at: float | None = None,
                  base_delay: float = 60.0, download_failure: bool = False,
                  provider_slot_wait: bool = False,
                  provider_cooldown: bool = False) -> float | None:
        """Return a running job to the durable queue without losing staged work."""
        reason = redact(reason)
        now = time.time()
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise LookupError("Job not found")
            if job["cancel_requested"] or job["state"] == "CANCELLED":
                self._finish_cancelled_locked(con, job)
                return None
            if job["state"] not in {"PENDING", "RUNNING"}:
                return None
            failures = int(job["download_failures"] or 0) + int(download_failure)
            try:
                maximum = max(1, int(os.getenv("DOWNLOAD_MAX_ATTEMPTS", "5")))
            except ValueError:
                maximum = 5
            if download_failure and failures >= maximum:
                message = f"Stopped after {failures} failed download attempts. Choose another video or retry explicitly. {reason}"
                con.execute("UPDATE jobs SET state='FAILED',error=?,finished_at=?,download_failures=? WHERE id=?",
                            (message, utcnow(), failures, job_id))
                if job["kind"] == "track":
                    con.execute("UPDATE tracks SET operation_state='FAILED',operation_error=?,updated_at=? WHERE id=?",
                                (message, utcnow(), job["target"]))
                return None
            # Merely waiting for the shared MusicBrainz request slot is not
            # another failed ingest attempt. Exponential backoff on these waits
            # can otherwise grow to 30 minutes per track during busy imports.
            shared_wait = provider_slot_wait or provider_cooldown
            count = int(job["defer_count"] or 0) + (0 if shared_wait else 1)
            backoff_at = (now + 5.0 if shared_wait else
                          now + min(1800.0, base_delay * (2 ** min(count - 1, 5))))
            retry_at = max(float(retry_at or 0), backoff_at, now + 1.0)
            con.execute(
                """UPDATE jobs SET state='PENDING',error=?,finished_at=NULL,
                   not_before=?,defer_count=?,download_failures=? WHERE id=?""",
                (reason, retry_at, count, failures, job_id),
            )
            if job["kind"] == "track":
                con.execute(
                    """UPDATE tracks SET operation_state='DEFERRED',
                       operation_error=?,updated_at=? WHERE id=?""",
                    (reason, utcnow(), job["target"]),
                )
            elif job["kind"] == "sync":
                con.execute("UPDATE sources SET status='DEFERRED',error=? WHERE id=? AND status NOT IN ('REMOVED','PURGING','PURGE_FAILED')", (reason, job["target"]))
        return retry_at

    def defer_pending_youtube_jobs(self, retry_at: float, reason: str) -> int:
        """Pause queued YouTube downloads when the shared circuit breaker opens."""
        reason = redact(reason)
        changed = 0
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            pending = con.execute(
                "SELECT id,target,payload,not_before FROM jobs WHERE kind='track' AND state='PENDING' AND cancel_requested=0"
            ).fetchall()
            for job in pending:
                try:
                    payload = json.loads(job["payload"] or "{}")
                    if not _downloads_from_origin(payload):
                        continue
                    origin_id = payload.get("origin_id")
                except (TypeError, ValueError):
                    continue
                if not origin_id:
                    continue
                origin = con.execute("SELECT provider,url FROM track_origins WHERE id=?", (origin_id,)).fetchone()
                if not origin or origin["provider"] != "youtube":
                    continue
                # Metadata retries with staged audio do not need YouTube again.
                directory = STATE / "staging" / job["target"]
                candidate = directory / f"temp_{job['target']}.opus"
                plan_file = directory / "operation.json"
                receipt_file = directory / "download-complete.json"
                if candidate.is_file() and plan_file.is_file() and receipt_file.is_file():
                    try:
                        plan = json.loads(plan_file.read_text())
                        receipt = json.loads(receipt_file.read_text())
                        payload = json.loads(job["payload"] or "{}")
                        if plan.get("operation") == payload.get("operation") and receipt.get("source_url") == origin["url"]:
                            continue
                    except (OSError, TypeError, ValueError):
                        pass
                con.execute("UPDATE jobs SET not_before=MAX(not_before,?),error=? WHERE id=?", (retry_at, reason, job["id"]))
                con.execute(
                    """UPDATE tracks SET operation_state='DEFERRED',operation_error=?,updated_at=?
                       WHERE id=? AND operation_state='QUEUED'""",
                    (reason, utcnow(), job["target"]),
                )
                changed += 1
        return changed

    def operation_receipt(self, operation_id: str | None):
        if not operation_id:
            return None
        row = self.one("SELECT * FROM operation_receipts WHERE operation_id=?", (operation_id,))
        if row:
            row["result"] = json.loads(row["result"] or "{}")
            row["phase"] = receipt_state(row)
        return row

    @staticmethod
    def _record_receipt_locked(con, operation_id: str, user: str,
                               source_track_id: str | None,
                               target_track_id: str | None,
                               action: str, result: dict,
                               finalized: bool = False):
        con.execute(
            """INSERT INTO operation_receipts(
               operation_id,user_id,source_track_id,target_track_id,action,result,
               completed_at,finalized_at
            ) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(operation_id) DO NOTHING""",
            (operation_id, user, source_track_id, target_track_id, action.upper(),
             json.dumps(result), utcnow(), utcnow() if finalized else None),
        )

    def finalize_receipt(self, operation_id: str):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT finalized_at FROM operation_receipts WHERE operation_id=?", (operation_id,)).fetchone()
            if not row or receipt_state(row) == "FINALIZED":
                return
            RECEIPT.send(receipt_state(row), "finalize")
            con.execute("UPDATE operation_receipts SET finalized_at=? WHERE operation_id=?", (utcnow(), operation_id))

    def receipts_with_followups(self):
        # Keep the existing recovery window: old split receipts retain their
        # origin id indefinitely. Check only index rowids before reading JSON.
        rows = self.rows(f"""
            SELECT * FROM operation_receipts INDEXED BY operation_receipt_followup
            WHERE {RECEIPT_FOLLOWUP} AND rowid IN (
                SELECT rowid FROM operation_receipts WHERE finalized_at IS NOT NULL
                ORDER BY completed_at DESC LIMIT 2000
            ) ORDER BY completed_at DESC""")
        for row in rows:
            row["result"] = json.loads(row["result"])
        return rows

    def claim(self, *, skip_tracks: bool = False, ready_artwork=None):
        """Claim due work; leave *previously identified-stage* tracks on hold.

        New ingestion downloads can continue and preserve staged candidates
        during a provider-wide MusicBrainz outage. Jobs already at the
        identifying stage must not be re-claimed and deferred repeatedly.
        """
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            query = ("SELECT * FROM jobs WHERE state='PENDING' AND cancel_requested=0 "
                     "AND not_before<=?")
            args = [time.time()]
            if ready_artwork is not None:
                # The durable bulk jobs stay pending until their cache-only
                # preparation has completed; interactive jobs remain runnable.
                marks = ",".join("?" for _ in ready_artwork) or "NULL"
                query += (" AND (COALESCE(json_extract(payload,'$.mode'),'')!='artwork' "
                          "OR COALESCE(json_extract(payload,'$.repair_shared'),0)!=1 "
                          f"OR id IN ({marks}))")
                args.extend(ready_artwork)
            if skip_tracks:
                # Do not block fresh downloads or already-started commits:
                # only metadata retries that have reached identification wait.
                query += (" AND (kind!='track' OR stage!='identifying' "
                          "OR json_extract(payload,'$.stop_after_commit')=1)")
            query += (" ORDER BY CASE WHEN json_extract(payload,'$.stop_after_commit')=1 "
                      "THEN 0 WHEN kind='purge_source' THEN 1 "
                      "WHEN json_extract(payload,'$.mode')='language_change' THEN 3 "
                      "WHEN json_extract(payload,'$.mode')='artwork' AND json_extract(payload,'$.repair_shared')=1 THEN 4 "
                      "WHEN json_extract(payload,'$.mode')='audio_analysis' THEN 4 "
                      "ELSE 2 END,"
                      "CASE WHEN json_extract(payload,'$.mode')='artwork' "
                      "AND json_extract(payload,'$.repair_shared')=1 THEN "
                      "(SELECT COALESCE(NULLIF(t.release_id,''),t.id) FROM tracks t "
                      "WHERE t.id=jobs.target AND t.user_id=jobs.user_id) ELSE '' END,id LIMIT 1")
            row = con.execute(query, args).fetchone()
            if not row:
                return None
            con.execute("UPDATE jobs SET state=?,error=NULL WHERE id=?", (JOB.send(row["state"], "claim"), row["id"]))
            if row["kind"] == "track":
                con.execute(
                    "UPDATE tracks SET operation_state='RUNNING',operation_error=NULL,updated_at=? WHERE id=?",
                    (utcnow(), row["target"]),
                )
            return dict(con.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())

    def recover(self):
        # Import here to avoid a module-level dependency cycle with HttpPolicy.
        from http_policy import is_musicbrainz_transient

        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            for job in con.execute("SELECT * FROM jobs WHERE cancel_requested=1 AND state IN ('PENDING','RUNNING')").fetchall():
                self._finish_cancelled_locked(con, job)
            con.execute("UPDATE jobs SET state='PENDING' WHERE state='RUNNING'")
            con.execute("UPDATE tracks SET operation_state='QUEUED',updated_at=? WHERE operation_state='RUNNING'", (utcnow(),))
            con.execute("UPDATE sources SET status='PENDING' WHERE status='SYNCING'")
            # Older releases sometimes treated *provider-wide* MusicBrainz
            # outages as per-track failures, creating 30-minute retry delays.
            # Repair only strictly classified transient MusicBrainz errors.
            # Respect the shared provider clock (including Retry-After), so
            # recovery cannot cause an early retry or thundering herd.
            now = time.time()
            clock = con.execute(
                "SELECT next_at FROM api_clock WHERE host='musicbrainz.org'"
            ).fetchone()
            next_allowed = max(now + 5, float(clock["next_at"]) if clock else 0.0)
            affected = con.execute(
                """SELECT id,error,not_before FROM jobs
                   WHERE kind='track' AND state='PENDING' AND cancel_requested=0
                     AND error LIKE 'musicbrainz.org:%'"""
            ).fetchall()
            for job in affected:
                if (float(job["not_before"]) > next_allowed + 60
                        and is_musicbrainz_transient(job["error"] or "")):
                    con.execute(
                        "UPDATE jobs SET not_before=?,defer_count=0 WHERE id=?",
                        (next_allowed, job["id"]),
                    )
        from state_machines import UPDATE, transition_setting
        for key in ("downloader_update", "spotdl_update"):
            value = self.setting(key, {})
            phase = value.get("phase", value.get("status"))
            if phase in {"RUNNING", "INSTALLING", "VALIDATING", "ACTIVATING"}:
                transition_setting(self, key, UPDATE, "recover", error="Service restarted during update")
        # Publish candidates left waiting by older versions without changing
        # their reviewed bytes, choices, operation ID or approval token.
        for track in self.rows("SELECT * FROM tracks WHERE operation_state='NEEDS_APPROVAL' AND current_asset_id IS NULL"):
            pending = json.loads(track["pending_operation"] or "{}")
            if pending.get("origin_id") and track["temp_path"] and Path(track["temp_path"]).is_file():
                self.enqueue("track", track["id"], track["user_id"], {"mode": "publish_waiting"})

    def add_source(self, ref, user, monitored=False, label=None):
        self.require_user(user)
        with self.db() as con:
            existing = con.execute(
                "SELECT status FROM sources WHERE user_id=? AND provider=? AND source_key=?",
                (user, ref.provider, ref.key),
            ).fetchone()
            if existing and (existing["status"] in SOURCE_INACTIVE or con.execute(
                """SELECT 1 FROM jobs WHERE kind='purge_source' AND user_id=?
                   AND target IN (
                       SELECT id FROM sources
                       WHERE user_id=? AND provider=? AND source_key=?
                   ) AND state IN ('PENDING','RUNNING')""",
                (user, user, ref.provider, ref.key),
            ).fetchone()):
                raise ValueError("Wait for this source's purge to finish before adding it again")
            con.execute(
                """INSERT INTO sources(
                    id,user_id,provider,source_key,url,title,is_playlist,monitored
                ) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id,provider,source_key)
                DO UPDATE SET monitored=MAX(monitored,excluded.monitored)""",
                (str(uuid.uuid4()), user, ref.provider, ref.key, ref.url,
                 label or ref.key, int(ref.is_playlist), int(monitored)),
            )
            row = con.execute("SELECT * FROM sources WHERE user_id=? AND provider=? AND source_key=?", (user, ref.provider, ref.key)).fetchone()
            self.enqueue("sync", row["id"], user, con=con)
            return dict(row)

    @staticmethod
    def _origin_ignored(con, user: str, provider: str, media_key: str) -> bool:
        return bool(con.execute(
            "SELECT 1 FROM ignored_origins WHERE user_id=? AND provider=? AND media_key=?",
            (user, provider, media_key),
        ).fetchone())

    @staticmethod
    def _recompute_discovery_locked(con, track_id: str) -> bool:
        track = con.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
        if not track:
            return False
        origin_first = con.execute("SELECT MIN(first_seen_at) FROM track_origins WHERE track_id=?", (track_id,)).fetchone()[0]
        origin_playlist = con.execute(
            "SELECT MIN(playlist_discovered_at) FROM track_origins WHERE track_id=? AND playlist_discovered_at IS NOT NULL",
            (track_id,),
        ).fetchone()[0]
        membership_playlist = con.execute(
            """SELECT MIN(m.added_at) FROM memberships m
               JOIN sources s ON s.id=m.source_id JOIN track_origins o ON o.id=m.origin_id
               WHERE o.track_id=? AND s.is_playlist=1 AND m.added_at IS NOT NULL""",
            (track_id,),
        ).fetchone()[0]
        first_seen = _earliest(track["first_seen_at"], origin_first) or utcnow()
        playlist_seen = _earliest(track["playlist_discovered_at"], origin_playlist, membership_playlist)
        discovered = playlist_seen or first_seen
        basis = "playlist_added" if playlist_seen else "first_seen"
        changed = (
            discovered != track["discovered_at"] or basis != track["discovery_basis"]
            or first_seen != track["first_seen_at"] or playlist_seen != track["playlist_discovered_at"]
        )
        if changed:
            con.execute(
                """UPDATE tracks SET first_seen_at=?,playlist_discovered_at=?,
                   discovered_at=?,discovery_basis=?,updated_at=? WHERE id=?""",
                (first_seen, playlist_seen, discovered, basis, utcnow(), track_id),
            )
        return changed

    def apply_snapshot(self, source, snapshot):
        """Commit a complete provider snapshot; one origin is downloaded at most once."""
        now = utcnow()
        stats = {"entries": len(snapshot.entries), "created": 0, "ignored": 0}
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            current = con.execute("SELECT status FROM sources WHERE id=? AND user_id=?", (source["id"], source["user_id"])).fetchone()
            if not current or current["status"] in SOURCE_INACTIVE:
                raise JobCancelled("Source was archived or purged while its scan was running")
            con.execute("DELETE FROM memberships WHERE source_id=?", (source["id"],))
            touched: set[str] = set()
            for entry in snapshot.entries:
                resolve_audio = source["provider"] == "spotify" and getattr(entry, "resolve_audio", False)
                if self._origin_ignored(con, source["user_id"], source["provider"], entry.key):
                    stats["ignored"] += 1
                    continue
                origin = con.execute(
                    """SELECT o.*,t.health,t.file_path,t.operation_state
                       FROM track_origins o JOIN tracks t ON t.id=o.track_id
                       WHERE o.user_id=? AND o.provider=? AND o.media_key=?""",
                    (source["user_id"], source["provider"], entry.key),
                ).fetchone()
                playlist_added = entry.added_at if entry.basis == "playlist_added" else None
                if origin is None:
                    track_id = str(uuid.uuid4())
                    origin_id = str(uuid.uuid4())
                    first_seen = (entry.added_at or now) if entry.basis == "first_seen" else now
                    discovered = playlist_added or first_seen
                    basis = "playlist_added" if playlist_added else "first_seen"
                    operation_state = "QUEUED" if entry.downloadable or resolve_audio else "IDLE"
                    operation_kind = "INGEST" if entry.downloadable else "SPOTIFY_RESOLVE" if resolve_audio else None
                    con.execute(
                        """INSERT INTO tracks(
                           id,user_id,title,first_seen_at,playlist_discovered_at,
                           discovered_at,discovery_basis,health,operation_state,
                           operation_kind,created_at,updated_at
                        ) VALUES (?,?,?,?,?,?,?,'UNAVAILABLE',?,?,?,?)""",
                        (track_id, source["user_id"], entry.title, first_seen, playlist_added,
                         discovered, basis, operation_state, operation_kind, now, now),
                    )
                    con.execute(
                        """INSERT INTO track_origins(
                           id,track_id,user_id,provider,media_key,url,title,channel,downloadable,
                           availability,first_seen_at,playlist_discovered_at,last_seen_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (origin_id, track_id, source["user_id"], source["provider"], entry.key,
                         entry.url, entry.title, entry.channel, int(entry.downloadable), "UNKNOWN", first_seen, playlist_added, now),
                    )
                    if entry.downloadable:
                        self.enqueue("track", track_id, source["user_id"], {"mode": "ingest", "origin_id": origin_id}, con=con)
                    elif resolve_audio:
                        self.enqueue("track", track_id, source["user_id"], {"mode": "spotify_resolve", "origin_id": origin_id}, con=con)
                    stats["created"] += 1
                else:
                    track_id = origin["track_id"]
                    origin_id = origin["id"]
                    first_seen = _earliest(origin["first_seen_at"], entry.added_at if entry.basis == "first_seen" else now)
                    origin_playlist = _earliest(origin["playlist_discovered_at"], playlist_added)
                    con.execute(
                        """UPDATE track_origins SET url=?,title=?,channel=COALESCE(NULLIF(?,''),channel),downloadable=?,is_discovery=1,
                           first_seen_at=?,playlist_discovered_at=?,last_seen_at=? WHERE id=?""",
                        (entry.url, entry.title, entry.channel, int(entry.downloadable), first_seen, origin_playlist, now, origin_id),
                    )
                    # Refresh must not steal approval, deferred or failed operations.
                    if entry.downloadable and origin["download_enabled"] and origin["health"] in {"UNAVAILABLE", "MISSING"} and origin["operation_state"] == "IDLE":
                        queued = self.enqueue("track", track_id, source["user_id"], {"mode": "ingest", "origin_id": origin_id}, con=con)
                        if queued:
                            con.execute(
                                """UPDATE tracks SET operation_state='QUEUED',operation_kind='INGEST',
                                   operation_error=NULL,updated_at=? WHERE id=?""", (now, track_id),
                            )
                    elif (resolve_audio and origin["operation_state"] == "IDLE" and not origin["file_path"]
                          and not con.execute("SELECT 1 FROM assets WHERE track_id=?", (track_id,)).fetchone()
                          and not con.execute("SELECT 1 FROM track_origins WHERE track_id=? AND id<>?", (track_id, origin_id)).fetchone()):
                        if self.enqueue("track", track_id, source["user_id"], {"mode": "spotify_resolve", "origin_id": origin_id}, con=con):
                            con.execute(
                                "UPDATE tracks SET operation_state='QUEUED',operation_kind='SPOTIFY_RESOLVE',operation_error=NULL,updated_at=? WHERE id=?",
                                (now, track_id),
                            )
                # Retain attribution even if a later playlist snapshot removes
                # this entry; only an explicit source purge may erase it.
                con.execute(
                    "INSERT OR IGNORE INTO source_origins(source_id,origin_id) VALUES (?,?)",
                    (source["id"], origin_id),
                )
                # An observed scan time is not evidence of a playlist addition.
                membership_added = playlist_added if source["is_playlist"] else entry.added_at
                con.execute("INSERT INTO memberships VALUES (?,?,?,?,?)", (source["id"], entry.entry_id, origin_id, membership_added, entry.position))
                touched.add(track_id)
            for track_id in touched:
                changed = self._recompute_discovery_locked(con, track_id)
                track = con.execute("SELECT file_path,operation_state FROM tracks WHERE id=?", (track_id,)).fetchone()
                if changed and track and track["file_path"] and track["operation_state"] == "IDLE":
                    if self.enqueue("track", track_id, source["user_id"], {"mode": "comment"}, con=con):
                        con.execute(
                            """UPDATE tracks SET operation_state='QUEUED',operation_kind='COMMENT',
                               operation_error=NULL,updated_at=? WHERE id=?""", (now, track_id),
                        )
            con.execute("UPDATE sources SET title=?,status='OK',error=NULL,synced_at=? WHERE id=?", (snapshot.title, now, source["id"]))
        return stats

    def origins_for_track(self, track_id: str, user: str | None = None):
        if user is None:
            return self.rows("SELECT * FROM track_origins WHERE track_id=? ORDER BY last_download_at DESC,id", (track_id,))
        return self.rows("SELECT * FROM track_origins WHERE track_id=? AND user_id=? ORDER BY last_download_at DESC,id", (track_id, user))

    def current_asset(self, track_id: str):
        return self.one("SELECT * FROM assets WHERE track_id=? AND state='CURRENT'", (track_id,))

    @staticmethod
    def _select_origin_locked(con, track_id: str, user: str, origin_id: str | None):
        if origin_id:
            origin = con.execute("SELECT * FROM track_origins WHERE id=? AND track_id=? AND user_id=?", (origin_id, track_id, user)).fetchone()
        else:
            track = con.execute("SELECT current_origin_id FROM tracks WHERE id=? AND user_id=?", (track_id, user)).fetchone()
            origin = None
            if track and track["current_origin_id"]:
                origin = con.execute("SELECT * FROM track_origins WHERE id=? AND track_id=? AND user_id=? AND downloadable=1 AND download_enabled=1", (track["current_origin_id"], track_id, user)).fetchone()
            if origin is None:
                origin = con.execute(
                    """SELECT * FROM track_origins WHERE track_id=? AND user_id=? AND downloadable=1 AND download_enabled=1
                       ORDER BY last_download_at IS NULL, last_download_at DESC, id LIMIT 1""", (track_id, user),
                ).fetchone()
        if not origin:
            raise ValueError("No matching download origin exists for this track")
        if not origin["download_enabled"]:
            raise ValueError("This video is disabled. Enable it or choose another video.")
        if not origin["downloadable"]:
            raise ValueError("The selected origin provides discovery metadata but no downloadable audio")
        return origin

    @staticmethod
    def approval_token(track):
        return hashlib.sha256(((track["pending_operation"] or "") + (track["choices"] or "")).encode()).hexdigest()

    def queue_track(self, track_id: str, user: str, payload: dict):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            track = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (track_id, user)).fetchone()
            if not track:
                raise LookupError("Track not found for this user")
            if con.execute("SELECT 1 FROM jobs WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')", (track_id,)).fetchone():
                raise ValueError("This track already has an active job")
            if (con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='album_changes'").fetchone()
                    and con.execute("""SELECT 1 FROM jobs j JOIN album_changes a ON a.id=j.target
                    WHERE j.kind='album' AND a.track_id=? AND j.state IN ('PENDING','RUNNING') LIMIT 1""", (track_id,)).fetchone()):
                raise ValueError("An album-only update is pending for this music")
            if track["operation_kind"] == "SPOTIFY_LINK" and track["operation_state"] in {"QUEUED", "RUNNING", "DEFERRED"}:
                raise ValueError("Wait for the Spotify link to finish updating this track")
            payload = dict(payload)
            mode = payload.get("mode", "retry")
            if (mode in {"retag", "refresh_suggestions"} and payload.get("revision") is not None
                    and payload["revision"] != correction_revision(track)):
                raise ValueError("This track changed; reopen the metadata review and try again")
            if mode in {"retag", "refresh_suggestions"} and track["operation_state"] == "NEEDS_APPROVAL":
                pending = json.loads(track["pending_operation"] or "{}")
                if (pending.get("action") == "replace_source"
                        or (pending.get("origin_id") and pending["origin_id"] != track["current_origin_id"])):
                    raise ValueError(
                        "Finish the pending alternative-audio review before editing current metadata or "
                        "refreshing suggestions; its candidate differs from the currently playing audio."
                    )
            if mode in {"restore_source", "select_recording"}:
                payload = prepare_correction(con, track, payload)
                mode = payload["mode"]
            if mode == "retry":
                spotify_origin = con.execute(
                    """SELECT o.* FROM track_origins o WHERE o.track_id=? AND o.provider='spotify'
                       AND o.downloadable=0 AND NOT EXISTS(SELECT 1 FROM track_origins other WHERE other.track_id=o.track_id AND other.id<>o.id)
                       AND NOT EXISTS(SELECT 1 FROM assets a WHERE a.track_id=o.track_id)""", (track_id,),
                ).fetchone()
                if track["operation_state"] not in {"FAILED", "STOPPED"} and not (
                    spotify_origin and track["operation_state"] == "IDLE" and not track["file_path"]
                ):
                    raise ValueError("Only a failed or stopped operation can be retried")
                previous = con.execute("SELECT payload FROM jobs WHERE kind='track' AND target=? AND state IN ('FAILED','CANCELLED') ORDER BY id DESC LIMIT 1", (track_id,)).fetchone()
                if previous and track["operation_state"] != "IDLE":
                    payload = json.loads(previous["payload"])
                elif spotify_origin:
                    payload = {"mode": "spotify_resolve", "origin_id": spotify_origin["id"]}
                else:
                    payload = {"mode": "ingest"}
                mode = payload.get("mode", "ingest")
                if mode == "merge_local":
                    source, target, origins, asset = self._local_merge_pair_locked(
                        con, track_id, payload["target_id"], user,
                    )
                    # Retry only the originally confirmed target and asset.
                    if asset["id"] != payload["asset_id"] or asset["sha256"] != payload["asset_sha256"]:
                        raise ValueError("Destination audio changed; reopen the local merge")
                action = payload.get("action") or payload.get("pending_action") or mode
                if mode in {"ingest", "redownload", "reprocess", "replace_source", "resume"} and action != "refresh_suggestions":
                    origin = con.execute("SELECT * FROM track_origins WHERE id=? AND track_id=?",
                                         (payload.get("origin_id"), track_id)).fetchone()
                    directory = STATE / "staging" / track_id
                    staged = directory / f"temp_{track_id}.opus"
                    receipt_file = directory / "download-complete.json"
                    staged_ok = False
                    if staged.is_file() and receipt_file.is_file() and origin:
                        try:
                            staged_ok = json.loads(receipt_file.read_text()).get("source_url") == origin["url"]
                        except (OSError, ValueError):
                            pass
                    if not origin or (not origin["download_enabled"] and not staged_ok):
                        replacement = self._select_origin_locked(con, track_id, user, None)
                        if replacement["id"] != payload.get("origin_id"):
                            # A user retry may choose another enabled association,
                            # but its bytes must receive a new review and operation.
                            payload = {"mode": "reprocess" if track["current_asset_id"] else "ingest",
                                       "origin_id": replacement["id"]}
                            mode = payload["mode"]
            elif mode == "approve":
                if track["operation_state"] != "NEEDS_APPROVAL":
                    raise ValueError("Track is not awaiting approval")
                if payload.get("approval_token") and payload["approval_token"] != self.approval_token(track):
                    raise ValueError("Approval candidates changed; refresh and review them again")
                pending = json.loads(track["pending_operation"] or "{}")
                choices = json.loads(track["choices"] or "[]")
                index = payload.get("index")
                if not isinstance(index, int) or index < 0 or index >= len(choices):
                    raise ValueError("Invalid metadata candidate")
                selected = choices[index]
                # An album button selects a particular release of this recording.
                # Keep that MBID with the accepted choice across provider deferrals.
                release_id = payload.get("release_id")
                overrides = dict(pending.get("overrides") or {})
                if release_id:
                    if not selected.get("mbid") or selected.get("asis") or selected.get("kind") == "source":
                        raise ValueError("An album can only be chosen for a MusicBrainz recording")
                    overrides["release_id"] = str(uuid.UUID(release_id))
                payload = {**pending, "mode": "resume", "selected": selected,
                           "overrides": overrides}
                mode = pending.get("action", "reprocess")
                con.execute("UPDATE tracks SET selected=? WHERE id=?", (json.dumps(selected), track_id))
            elif mode in {"redownload", "reprocess", "refresh_suggestions"}:
                if track["health"] not in {"AVAILABLE", "MISSING"}:
                    raise ValueError("This action requires an existing logical track")
                if mode == "refresh_suggestions":
                    if (STATE / "staging" / track_id / "apply-request.json").exists():
                        raise ValueError("Retry the previous metadata application before refreshing suggestions")
                    origin = con.execute("SELECT * FROM track_origins WHERE id=? AND track_id=?",
                                         (track["current_origin_id"], track_id)).fetchone()
                    if not origin:
                        origin = con.execute("SELECT * FROM track_origins WHERE track_id=? ORDER BY id LIMIT 1", (track_id,)).fetchone()
                    if not origin or not (track["file_path"] or track["temp_path"]):
                        raise ValueError("Existing audio is required to refresh suggestions")
                else:
                    origin = self._select_origin_locked(con, track_id, user, payload.get("origin_id"))
                payload["origin_id"] = origin["id"]
            elif mode == "language":
                if (track["health"] != "AVAILABLE" or track["operation_state"] != "IDLE"
                        or not track["file_path"] or not track["mbid"]
                        or track["metadata_edited"] or not track["current_asset_id"]):
                    raise ValueError("Language updates require idle, confirmed, unedited local music")
                path = Path(track["file_path"]).resolve()
                root = (LIBRARY / user).resolve()
                if path != root / "audio" / (track_id + ".opus") or not path.is_file():
                    raise ValueError("Language updates require the canonical, existing audio path")
            elif mode == "language_reverse":
                if (track["health"] != "AVAILABLE" or track["operation_state"] != "IDLE"
                        or track["metadata_edited"] or not track["current_asset_id"]
                        or not track["mbid"] or not track["file_path"]):
                    raise ValueError("Only idle, unedited, confirmed local music can be reversed")
                path = Path(track["file_path"])
                root = (LIBRARY / user).resolve()
                asset = con.execute("SELECT * FROM assets WHERE id=? AND state='CURRENT'",
                                    (track["current_asset_id"],)).fetchone()
                if (not asset or asset["path"] != str(path) or not path.is_file()
                        or path.is_symlink() or path != root / "audio" / (track_id + ".opus")
                        or asset["sha256"] != payload.get("expected_after")
                        or asset["id"] != payload.get("asset_id")
                        or track["mbid"] != payload.get("mbid")
                        or track["release_id"] != payload.get("release_id")):
                    raise ValueError("Track identity or audio asset changed since the accepted name update")
            elif mode in {"repair", "source_links"}:
                if track["health"] != "AVAILABLE" or not track["file_path"]:
                    raise ValueError("Tag/loudness repair requires an available audio file")
                if track["operation_state"] != "IDLE":
                    raise ValueError("Finish or retry the existing operation before repairing tags")
            elif mode in {"retag", "restore_source"}:
                if track["health"] != "AVAILABLE" or not track["file_path"]:
                    raise ValueError("Metadata editing requires an available audio file")
            elif mode not in {"delete", "delete_ignore", "delete_ignore_urls", "comment", "ingest", "resume", "replace_source"}:
                raise ValueError("Unsupported track action")
            # The album lock is a server-side guard, not only a disabled UI
            # button. Operations capable of rewriting the album or recording
            # identity need an explicit unlock first.
            if mode in {"retag","restore_source","select_recording","approve",
                        "ingest","resume","redownload","reprocess","replace_source",
                        "retry"} and con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='album_track_locks'"
            ).fetchone() and con.execute(
                "SELECT 1 FROM album_track_locks WHERE user_id=? AND track_id=?",
                (user,track_id),
            ).fetchone():
                raise ValueError("Album locked: unlock this recording before changing its metadata")
            if payload.get("mode") in {"ingest", "replace_source"}:
                # A retry with a retained candidate can finish review even when
                # future network use of its URL has been disabled.
                origin = con.execute("SELECT * FROM track_origins WHERE id=? AND track_id=? AND user_id=?",
                                     (payload.get("origin_id"), track_id, user)).fetchone()
                retained = False
                directory = STATE / "staging" / track_id
                if origin and (directory / f"temp_{track_id}.opus").is_file():
                    try:
                        retained = json.loads((directory / "download-complete.json").read_text()).get("source_url") == origin["url"]
                    except (OSError, ValueError):
                        pass
                if not retained:
                    origin = self._select_origin_locked(con, track_id, user, payload.get("origin_id"))
                payload["origin_id"] = origin["id"]
            if not self.enqueue("track", track_id, user, payload, con=con):
                raise ValueError("This track already has an active job")
            con.execute(
                """UPDATE tracks SET operation_state='QUEUED',operation_kind=?,operation_error=NULL,
                   pending_operation=CASE WHEN ? IN ('approve','artwork') THEN pending_operation ELSE NULL END,
                   updated_at=? WHERE id=?""",
                (mode.upper(), payload.get("mode"), utcnow(), track_id),
            )

    def repair_candidates(self, user: str):
        self.require_user(user)
        placeholders = ",".join("?" for _ in REPAIRABLE_ISSUES)
        return self.rows(
            f"""SELECT t.id FROM tracks t WHERE t.user_id=?
                AND t.health='AVAILABLE' AND t.operation_state='IDLE'
                AND EXISTS (SELECT 1 FROM integrity_issues i WHERE i.track_id=t.id
                  AND i.resolved_at IS NULL AND i.kind IN ({placeholders}))
                AND NOT EXISTS (SELECT 1 FROM integrity_issues i WHERE i.track_id=t.id
                  AND i.resolved_at IS NULL AND i.kind IN
                  ('HASH_MISMATCH','UNREADABLE_TAGS','PATH_OUTSIDE_LIBRARY'))
                ORDER BY t.id""", (user, *REPAIRABLE_ISSUES),
        )

    def queue_bulk(self, user: str, mode: str):
        """Global to one library user, never limited to the visible page."""
        self.require_user(user)
        if mode not in {"retry", "repair", "source_links", "best", "original"}:
            raise ValueError("Unsupported batch action")
        if mode == "source_links":
            tracks = self.rows("SELECT id FROM tracks WHERE user_id=? AND health='AVAILABLE' AND operation_state='IDLE'", (user,))
        elif mode == "repair":
            tracks = self.repair_candidates(user)
        else:
            state = "FAILED" if mode == "retry" else "NEEDS_APPROVAL"
            tracks = self.rows("SELECT id,choices,pending_operation FROM tracks WHERE user_id=? AND operation_state=? ORDER BY id", (user, state))
        queued = skipped = 0
        for track in tracks:
            payload = {"mode": mode}
            if mode in {"best", "original"}:
                choices = json.loads(track["choices"] or "[]")
                if not choices:
                    skipped += 1
                    continue
                payload = {"mode": "approve", "index": 0 if mode == "best" else len(choices) - 1,
                           "approval_token": self.approval_token(track)}
            try:
                self.queue_track(track["id"], user, payload)
                queued += 1
            except (ValueError, LookupError):
                skipped += 1
        return {"message": f"Queued {queued} tracks", "queued": queued, "skipped": skipped,
                "scope": "library_user", "user_id": user}

    def commit_repair(self, track_id, asset_id, fingerprint, beets_id, operation_id, action="repair",
                      matched_title=None):
        """Commit updated file provenance and a replay-safe completion receipt."""
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            track = con.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
            if not track or track["current_asset_id"] != asset_id:
                raise ValueError("Current asset changed during tag repair")
            con.execute(
                "UPDATE assets SET sha256=?,size_bytes=?,mtime_ns=? WHERE id=? AND state='CURRENT'",
                (fingerprint["sha256"], fingerprint["size_bytes"], fingerprint["mtime_ns"], asset_id),
            )
            con.execute(
                """UPDATE tracks SET beets_id=?,matched_title=COALESCE(?,matched_title),
                   health='AVAILABLE',operation_state='IDLE',operation_kind=NULL,
                   operation_error=NULL,pending_operation=NULL,choices='[]',
                   selected=NULL,temp_path=NULL,updated_at=? WHERE id=?""",
                (beets_id, matched_title, utcnow(), track_id),
            )
            resolved_kinds = REPAIRABLE_ISSUES if action == "repair" else ("DISCOVERY_COMMENT_MISMATCH", "SOURCE_COMMENT_MISMATCH")
            placeholders = ",".join("?" for _ in resolved_kinds)
            con.execute(
                f"UPDATE integrity_issues SET resolved_at=? WHERE track_id=? AND resolved_at IS NULL AND kind IN ({placeholders})",
                (utcnow(), track_id, *resolved_kinds),
            )
            self._record_receipt_locked(con, operation_id, track["user_id"], track_id, track_id,
                                        action, {"kind": "REPAIRED", "target_id": track_id}, finalized=True)

    def set_operation(self, track_id: str, state: str, kind: str | None = None,
                      error: str | None = None):
        values: dict[str, Any] = {"operation_state": state, "operation_error": redact(error) if error else None, "updated_at": utcnow()}
        if kind is not None:
            values["operation_kind"] = kind.upper()
        self.update("tracks", track_id, **values)

    def pause_for_approval(self, track_id: str, choices: list[dict], pending: dict,
                           temp_path: str):
        self.update(
            "tracks", track_id, choices=json.dumps(choices), selected=None,
            pending_operation=json.dumps(pending), temp_path=temp_path,
            operation_state="NEEDS_APPROVAL", operation_kind=pending.get("action", "reprocess").upper(),
            operation_error=None, updated_at=utcnow(),
        )

    def commit_temporary_audio(self, track_id, origin_id, result, asset, candidate_digest):
        """Activate unreviewed audio without completing its metadata operation."""
        now = utcnow()
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            track = con.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
            if not track or (track["current_asset_id"] and not track["temporary_candidate_sha256"]):
                raise ValueError("Temporary audio cannot replace approved audio")
            if not con.execute("SELECT 1 FROM track_origins WHERE id=? AND track_id=?", (origin_id, track_id)).fetchone():
                raise ValueError("Temporary audio origin no longer belongs to this track")
            current = con.execute("SELECT * FROM assets WHERE track_id=? AND state='CURRENT'", (track_id,)).fetchone()
            if current:
                # The deterministic temporary path is updated atomically, so
                # retries update one asset rather than accumulating fake history.
                asset_id = current["id"]
                con.execute(
                    """UPDATE assets SET path=?,sha256=?,size_bytes=?,mtime_ns=?,origin_id=?,source_url=?,
                       downloader_name=?,downloader_version=? WHERE id=?""",
                    (asset["path"], asset["sha256"], asset["size_bytes"], asset["mtime_ns"], origin_id, asset.get("source_url"),
                     asset.get("downloader_name"), asset.get("downloader_version"), asset_id),
                )
            else:
                asset_id = con.execute(
                    """INSERT INTO assets(track_id,origin_id,path,state,created_at,activated_at,sha256,
                       size_bytes,mtime_ns,downloader_name,downloader_version,source_url)
                       VALUES (?,?,?,'CURRENT',?,?,?,?,?,?,?,?)""",
                    (track_id, origin_id, asset["path"], now, now, asset["sha256"], asset["size_bytes"],
                     asset["mtime_ns"], asset.get("downloader_name"), asset.get("downloader_version"), asset.get("source_url")),
                ).lastrowid
            con.execute(
                """UPDATE tracks SET file_path=?,beets_id=?,current_asset_id=?,current_origin_id=?,
                   temporary_candidate_sha256=?,health='AVAILABLE',metadata_source='pending',updated_at=? WHERE id=?""",
                (asset["path"], result.get("beets_id"), asset_id, origin_id, candidate_digest, now, track_id),
            )

    def complete_operation(self, track_id: str, *, health: str | None = None):
        values: dict[str, Any] = {
            "operation_state": "IDLE", "operation_error": None, "operation_kind": None,
            "pending_operation": None, "choices": "[]", "selected": None,
            "temp_path": None, "updated_at": utcnow(),
        }
        if health:
            values["health"] = health
        self.update("tracks", track_id, **values)

    def fail_operation(self, track_id: str, kind: str, error: str):
        if self.one("SELECT id FROM tracks WHERE id=?", (track_id,)):
            self.update("tracks", track_id, operation_state="FAILED", operation_kind=kind.upper(),
                        operation_error=redact(error), updated_at=utcnow())

    def identity_plan(self, track_id: str, origin_id: str, selected: dict, action: str, *, replacement=False):
        with self.db() as con:
            track = con.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
            origin = con.execute("SELECT * FROM track_origins WHERE id=? AND track_id=?", (origin_id, track_id)).fetchone()
            if not track or not origin:
                raise LookupError("Track or origin disappeared while processing")
            mbid = selected.get("mbid") or selected.get("tags", {}).get("mb_trackid")
            ignored = None
            if mbid:
                ignored = con.execute("SELECT * FROM ignored_tracks WHERE user_id=? AND mbid=?", (track["user_id"], mbid)).fetchone()
            existing = None
            if mbid:
                existing = con.execute("SELECT * FROM tracks WHERE user_id=? AND mbid=? AND id<>?", (track["user_id"], mbid, track_id)).fetchone()
            related_audio_ids = {origin_id}
            if replacement:
                if track["current_origin_id"]:
                    related_audio_ids.add(track["current_origin_id"])
                elif not track["current_asset_id"]:
                    initial = con.execute(
                        """SELECT DISTINCT l.audio_origin_id FROM spotify_audio_links l
                           JOIN track_origins o ON o.id=l.spotify_origin_id WHERE o.track_id=?""", (track_id,),
                    ).fetchall()
                    if len(initial) == 1:
                        related_audio_ids.add(initial[0]["audio_origin_id"])
            marks = ",".join("?" for _ in related_audio_ids)
            linked = con.execute(
                f"""SELECT o.* FROM spotify_audio_links l JOIN track_origins o ON o.id=l.spotify_origin_id
                    WHERE l.audio_origin_id IN ({marks}) AND o.track_id=?""", (*related_audio_ids, track_id),
            ).fetchall()
            moving_first = _earliest(origin["first_seen_at"], *(o["first_seen_at"] for o in linked))
            moving_playlist = _earliest(origin["playlist_discovered_at"], *(o["playlist_discovered_at"] for o in linked))
            # One Spotify import and its selected audio are one identity group.
            # Only independent origins require an identity correction to split.
            count = con.execute("SELECT COUNT(*) FROM track_origins WHERE track_id=?", (track_id,)).fetchone()[0] - len(linked)
            route = "in_place"
            working = dict(track)
            if existing:
                route = "existing"
                working = dict(existing)
                first_seen = _earliest(existing["first_seen_at"], moving_first)
                playlist_seen = _earliest(existing["playlist_discovered_at"], moving_playlist)
                working.update({"first_seen_at": first_seen, "playlist_discovered_at": playlist_seen,
                                "discovered_at": playlist_seen or first_seen,
                                "discovery_basis": "playlist_added" if playlist_seen else "first_seen"})
            elif track["mbid"] and mbid != track["mbid"] and count > 1 and (
                mbid or selected.get("kind") == "source"
            ):
                route = "split"
                first_seen = moving_first
                playlist_seen = moving_playlist
                working = {
                    "id": str(uuid.uuid4()), "user_id": track["user_id"], "title": origin["title"],
                    "first_seen_at": first_seen, "playlist_discovered_at": playlist_seen,
                    "discovered_at": playlist_seen or first_seen,
                    "discovery_basis": "playlist_added" if playlist_seen else "first_seen",
                    "health": "UNAVAILABLE", "operation_state": "RUNNING", "operation_kind": action.upper(),
                    "operation_error": None, "file_path": None, "temp_path": track["temp_path"],
                    "choices": "[]", "selected": None, "pending_operation": None, "beets_id": None,
                    "matched_title": None, "mbid": None, "release_id": None, "current_origin_id": None,
                    "current_asset_id": None, "created_at": utcnow(), "updated_at": utcnow(),
                }
            return {"route": route, "source_track": dict(track), "working_track": working,
                    "origin": dict(origin), "associated_source_urls": [o["url"] for o in linked],
                    "associated_spotify_origins": [o["id"] for o in linked],
                    "selected_mbid": mbid, "ignored": dict(ignored) if ignored else None}

    @staticmethod
    def _insert_history_locked(con, plan: dict, result: dict, reason: str):
        previous = plan["source_track"]
        origin = plan["origin"]
        new_mbid = result.get("mbid")
        if not previous.get("mbid") or previous.get("mbid") == new_mbid:
            return
        con.execute(
            """INSERT INTO identity_history(
               user_id,track_id,origin_id,origin_provider,origin_media_key,origin_url,
               previous_mbid,previous_release_id,previous_title,new_mbid,new_release_id,
               new_title,changed_at,reason
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (previous["user_id"], plan["working_track"]["id"], origin["id"], origin["provider"],
             origin["media_key"], origin["url"], previous.get("mbid"), previous.get("release_id"),
             previous.get("matched_title") or previous.get("title"), new_mbid,
             result.get("release_id"), result.get("matched_title"), utcnow(), reason),
        )

    @staticmethod
    def _bind_spotify_origins_locked(con, plan):
        """An accepted manual replacement becomes the Spotify entry's audio.

        Queueing or failing a replacement never changes the existing relation.
        The retained resolution evidence records that this choice was manual.
        """
        for origin_id in plan.get("associated_spotify_origins", []):
            link = con.execute(
                """SELECT l.* FROM spotify_audio_links l JOIN track_origins o ON o.id=l.spotify_origin_id
                   WHERE o.id=? AND o.track_id=?""", (origin_id, plan["source_track"]["id"]),
            ).fetchone()
            if not link or link["audio_origin_id"] == plan["origin"]["id"]:
                continue
            metadata = json.loads(link["resolved_metadata"])
            metadata.update(previous_url=metadata.get("url"), url=plan["origin"]["url"], selected_by="user")
            con.execute("UPDATE spotify_audio_links SET audio_origin_id=?,resolved_metadata=?,resolved_at=? WHERE spotify_origin_id=?",
                        (plan["origin"]["id"], json.dumps(metadata), utcnow(), origin_id))

    @staticmethod
    def _transfer_spotify_origins_locked(con, source_id: str, target_id: str, audio_origin_id: str):
        """Keep Spotify discovery/playlists with the exact audio selected for it.

        Recording deduplication moves an audio origin, not an entire track. The
        explicit relation prevents its Spotify playlists being stranded on an
        empty placeholder, or following an unrelated origin on a merged track.
        """
        if source_id == target_id:
            return
        linked = con.execute(
            """SELECT o.id FROM spotify_audio_links l JOIN track_origins o ON o.id=l.spotify_origin_id
               WHERE l.audio_origin_id=? AND o.track_id=?""", (audio_origin_id, source_id),
        ).fetchall()
        for row in linked:
            con.execute("UPDATE track_origins SET track_id=? WHERE id=?", (target_id, row["id"]))
            transfer_origin(con, source_id, target_id, row["id"])

    @staticmethod
    def _detach_origin_assets_locked(con, source_id: str, target_id: str,
                                     origin_id: str, now: str):
        """Move provenance for an origin and invalidate a source asset based on it."""
        if source_id == target_id:
            return {"old_assets": [], "reingest_origin_id": None}
        source = con.execute("SELECT * FROM tracks WHERE id=?", (source_id,)).fetchone()
        if not source:
            return {"old_assets": [], "reingest_origin_id": None}
        moved = [dict(row) for row in con.execute("SELECT * FROM assets WHERE track_id=? AND origin_id=? ORDER BY id", (source_id, origin_id))]
        moved_ids = {asset["id"] for asset in moved}
        current_moved = source["current_origin_id"] == origin_id or source["current_asset_id"] in moved_ids
        if moved_ids:
            placeholders = ",".join("?" for _ in moved_ids)
            con.execute(f"UPDATE assets SET state='REPLACED',replaced_at=COALESCE(replaced_at,?) WHERE id IN ({placeholders}) AND state='CURRENT'", (now, *moved_ids))
            con.execute(f"UPDATE assets SET track_id=? WHERE id IN ({placeholders})", (target_id, *moved_ids))
        reingest_origin_id = None
        if current_moved:
            con.execute(
                """UPDATE tracks SET file_path=NULL,current_asset_id=NULL,current_origin_id=NULL,
                   health='UNAVAILABLE',beets_id=NULL,temporary_candidate_sha256=NULL,updated_at=? WHERE id=?""", (now, source_id),
            )
            remaining = con.execute(
                """SELECT id FROM track_origins WHERE track_id=? AND id<>? AND downloadable=1 AND download_enabled=1
                   ORDER BY last_download_at IS NULL,last_download_at DESC,id LIMIT 1""", (source_id, origin_id),
            ).fetchone()
            reingest_origin_id = remaining["id"] if remaining else None
        return {"old_assets": moved, "reingest_origin_id": reingest_origin_id}

    def commit_existing_identity(self, plan: dict, reason: str, operation_id: str):
        """Attach one origin to an already-available canonical recording."""
        source_id = plan["source_track"]["id"]
        target_id = plan["working_track"]["id"]
        origin_id = plan["origin"]["id"]
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            self._bind_spotify_origins_locked(con, plan)
            con.execute("UPDATE track_origins SET track_id=?,last_error=NULL WHERE id=?", (target_id, origin_id))
            transfer_origin(con, source_id, target_id, origin_id)
            self._transfer_spotify_origins_locked(con, source_id, target_id, origin_id)
            detached = self._detach_origin_assets_locked(con, source_id, target_id, origin_id, utcnow())
            self._recompute_discovery_locked(con, source_id)
            self._recompute_discovery_locked(con, target_id)
            result = {"mbid": plan["working_track"].get("mbid"), "release_id": plan["working_track"].get("release_id"), "matched_title": plan["working_track"].get("matched_title")}
            self._insert_history_locked(con, plan, result, reason)
            orphan = not con.execute("SELECT 1 FROM track_origins WHERE track_id=?", (source_id,)).fetchone()
            receipt = {"kind": "DEDUPLICATED", "source_id": source_id, "target_id": target_id,
                       "artwork_pending": True,
                       "source_orphan": bool(orphan), "old_assets": detached["old_assets"],
                       "reingest_origin_id": detached["reingest_origin_id"], "new_path": plan["working_track"].get("file_path")}
            self._record_receipt_locked(con, operation_id, plan["source_track"]["user_id"], source_id, target_id, reason, receipt)
        return receipt

    def commit_processed_identity(self, plan: dict, result: dict, asset: dict,
                                  reason: str, operation_id: str):
        source_id = plan["source_track"]["id"]
        target_id = plan["working_track"]["id"]
        origin_id = plan["origin"]["id"]
        now = utcnow()
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            self._bind_spotify_origins_locked(con, plan)
            if plan["route"] == "split":
                working = plan["working_track"]
                con.execute(
                    """INSERT INTO tracks(id,user_id,title,first_seen_at,playlist_discovered_at,
                       discovered_at,discovery_basis,health,operation_state,operation_kind,created_at,updated_at
                    ) VALUES (?,?,?,?,?,?,?,'UNAVAILABLE','RUNNING',?,?,?)""",
                    (working["id"], working["user_id"], working["title"], working["first_seen_at"],
                     working["playlist_discovered_at"], working["discovered_at"], working["discovery_basis"],
                     reason.upper(), working["created_at"], now),
                )
            detached = {"old_assets": [], "reingest_origin_id": None}
            if plan["route"] in {"split", "existing"}:
                con.execute("UPDATE track_origins SET track_id=? WHERE id=?", (target_id, origin_id))
                transfer_origin(con, source_id, target_id, origin_id)
                self._transfer_spotify_origins_locked(con, source_id, target_id, origin_id)
                detached = self._detach_origin_assets_locked(con, source_id, target_id, origin_id, now)
            self._recompute_discovery_locked(con, source_id)
            self._recompute_discovery_locked(con, target_id)
            old = con.execute("SELECT * FROM assets WHERE track_id=? AND state='CURRENT'", (target_id,)).fetchone()
            if old:
                con.execute("UPDATE assets SET state='REPLACED',replaced_at=? WHERE id=?", (now, old["id"]))
            cursor = con.execute(
                """INSERT INTO assets(track_id,origin_id,path,state,created_at,activated_at,sha256,
                   size_bytes,mtime_ns,downloader_name,downloader_version,source_url
                ) VALUES (?,?,?,'CURRENT',?,?,?,?,?,?,?,?)""",
                (target_id, origin_id, asset["path"], now, now, asset.get("sha256"), asset.get("size_bytes"),
                 asset.get("mtime_ns"), asset.get("downloader_name"), asset.get("downloader_version"), asset.get("source_url")),
            )
            asset_id = cursor.lastrowid
            con.execute(
                """UPDATE tracks SET title=?,file_path=?,beets_id=?,matched_title=?,mbid=?,release_id=?,
                   current_origin_id=?,current_asset_id=?,health='AVAILABLE',operation_state='IDLE',
                   operation_kind=NULL,operation_error=NULL,temp_path=NULL,choices='[]',selected=NULL,
                   pending_operation=NULL,temporary_candidate_sha256=NULL,updated_at=? WHERE id=?""",
                (plan["working_track"].get("title") or result.get("matched_title") or "Unknown", asset["path"],
                 result.get("beets_id"), result.get("matched_title"), result.get("mbid"), result.get("release_id"),
                 origin_id, asset_id, now, target_id),
            )
            if result.get("artwork"):
                Artwork.record(con, {"id": target_id, "user_id": plan["working_track"]["user_id"]}, result["artwork"])
            metadata_source = plan.get("metadata_source") or ("musicbrainz" if result.get("mbid") else "source" if reason == "restore_source" else plan["working_track"].get("metadata_source", "unknown"))
            con.execute("UPDATE tracks SET metadata_source=?,metadata_edited=?,metadata_reviewed_at=? WHERE id=?",
                        (metadata_source, int(plan.get("metadata_edited", False)), now, target_id))
            if reason not in {"retag", "restore_source"}:
                con.execute("UPDATE track_origins SET availability='AVAILABLE',last_download_at=?,last_error=NULL WHERE id=?", (now, origin_id))
            self._insert_history_locked(con, plan, result, reason)
            orphan = source_id != target_id and not con.execute("SELECT 1 FROM track_origins WHERE track_id=?", (source_id,)).fetchone()
            receipt = {"kind": "ACTIVATED", "source_id": source_id, "target_id": target_id,
                       "asset_id": asset_id, "old_assets": ([dict(old)] if old else []) + detached["old_assets"],
                       "source_orphan": bool(orphan), "reingest_origin_id": detached["reingest_origin_id"], "new_path": asset["path"]}
            self._record_receipt_locked(con, operation_id, plan["source_track"]["user_id"], source_id, target_id, reason, receipt)
        return receipt

    def create_tombstone(self, track_id: str, user: str, reason: str, *, con=None, include_recording=True):
        """Create recording/origin tombstones in the caller's transaction."""
        if con is None:
            with self.db() as connection:
                connection.execute("BEGIN IMMEDIATE")
                return self.create_tombstone(track_id, user, reason, con=connection, include_recording=include_recording)
        track = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (track_id, user)).fetchone()
        if not track:
            raise LookupError("Track not found for this user")
        origins = list(con.execute("SELECT * FROM track_origins WHERE track_id=?", (track_id,)))
        ignored = None
        if include_recording and track["mbid"]:
            ignored = con.execute("SELECT * FROM ignored_tracks WHERE user_id=? AND mbid=?", (user, track["mbid"])).fetchone()
        if include_recording and not ignored and origins:
            placeholders = ",".join("?" for _ in origins)
            ignored = con.execute(
                f"""SELECT it.* FROM ignored_tracks it JOIN ignored_origins io ON io.ignored_track_id=it.id
                    WHERE it.user_id=? AND io.provider || ':' || io.media_key IN ({placeholders}) LIMIT 1""",
                (user, *(f"{origin['provider']}:{origin['media_key']}" for origin in origins)),
            ).fetchone()
        # A URL-only tombstone must never acquire a recording MBID, even if
        # the deleted track had been misidentified as a legitimate recording.
        ignored_id = ignored["id"] if ignored else (track_id if include_recording else str(uuid.uuid4()))
        con.execute(
            """INSERT INTO ignored_tracks(id,user_id,mbid,title,created_at,reason) VALUES (?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET mbid=COALESCE(ignored_tracks.mbid,excluded.mbid),
               title=excluded.title,reason=excluded.reason""",
            (ignored_id, user, track["mbid"] if include_recording else None,
             track["matched_title"] or track["title"], utcnow(), reason),
        )
        for origin in origins:
            con.execute(
                """INSERT INTO ignored_origins(user_id,provider,media_key,url,title,ignored_track_id,created_at)
                   VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id,provider,media_key) DO UPDATE SET
                   ignored_track_id=excluded.ignored_track_id,url=excluded.url,title=excluded.title""",
                (user, origin["provider"], origin["media_key"], origin["url"], origin["title"], ignored_id, utcnow()),
            )
        return ignored_id

    def ignore_identified_origin(self, origin_id: str, mbid: str, title: str, operation_id: str):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            origin = con.execute("SELECT * FROM track_origins WHERE id=?", (origin_id,)).fetchone()
            if not origin:
                return None
            ignored = con.execute("SELECT * FROM ignored_tracks WHERE user_id=? AND mbid=?", (origin["user_id"], mbid)).fetchone()
            if not ignored:
                return None
            track_id = origin["track_id"]
            # Deleting this uncommitted track also removes its Spotify metadata
            # origin. Retain that URL in the block so a monitored Spotify list
            # cannot recreate the same rejected recording on the next scan.
            for associated in con.execute("SELECT * FROM track_origins WHERE track_id=?", (track_id,)).fetchall():
                con.execute(
                    """INSERT OR REPLACE INTO ignored_origins(user_id,provider,media_key,url,title,ignored_track_id,created_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (associated["user_id"], associated["provider"], associated["media_key"], associated["url"],
                     (title or origin["title"]) if associated["id"] == origin_id else associated["title"], ignored["id"], utcnow()),
                )
            receipt = {"kind": "IGNORED", "source_id": track_id, "target_id": None,
                       "source_orphan": False, "old_asset": None, "new_path": None}
            self._record_receipt_locked(con, operation_id, origin["user_id"], track_id, None, "INGEST", receipt, finalized=True)
            con.execute("DELETE FROM tracks WHERE id=?", (track_id,))
            return track_id

    def list_ignored(self, user: str):
        self.require_user(user)
        rows = self.rows("SELECT * FROM ignored_tracks WHERE user_id=? ORDER BY created_at DESC", (user,))
        grouped = {}
        for origin in self.rows("SELECT * FROM ignored_origins WHERE user_id=? ORDER BY provider,title", (user,)):
            grouped.setdefault(origin["ignored_track_id"], []).append(origin)
        for row in rows:
            row["origins"] = grouped.get(row["id"], [])
        return rows

    def allow_ignored_recording(self, ignored_id: str, user: str):
        """Allow an MBID again but retain every URL-specific ignore in its group.

        This repairs accidental global blocks without re-enabling an unwanted
        video at the next monitored playlist sync. User-scoped and atomic.
        """
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            entry = con.execute(
                "SELECT id,mbid FROM ignored_tracks WHERE id=? AND user_id=?",
                (ignored_id, user),
            ).fetchone()
            if not entry:
                raise LookupError("Ignored music entry not found for this user")
            if not entry["mbid"]:
                raise ValueError("This entry already ignores only source URLs")
            count = con.execute(
                "SELECT COUNT(*) FROM ignored_origins WHERE ignored_track_id=?",
                (ignored_id,),
            ).fetchone()[0]
            if count:
                con.execute(
                    "UPDATE ignored_tracks SET mbid=NULL,reason=? WHERE id=?",
                    ("Recording unblocked; linked source URLs remain ignored", ignored_id),
                )
            else:
                con.execute("DELETE FROM ignored_tracks WHERE id=?", (ignored_id,))
            return {"allowed_mbid": entry["mbid"], "urls_still_ignored": count}

    def restore_ignored_origin(self, ignored_id: str, user: str, provider: str, media_key: str):
        """Restore one video URL without changing other URL or MBID ignore rules."""
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            entry = con.execute(
                "SELECT id,mbid FROM ignored_tracks WHERE id=? AND user_id=?",
                (ignored_id, user),
            ).fetchone()
            if not entry:
                raise LookupError("Ignored music entry not found for this user")
            removed = con.execute(
                "DELETE FROM ignored_origins WHERE ignored_track_id=? AND user_id=? "
                "AND provider=? AND media_key=?",
                (ignored_id, user, provider, media_key),
            ).rowcount
            if not removed:
                raise LookupError("Ignored origin URL not found for this user")
            remaining = con.execute(
                "SELECT COUNT(*) FROM ignored_origins WHERE ignored_track_id=?",
                (ignored_id,),
            ).fetchone()[0]
            if not remaining and not entry["mbid"]:
                con.execute("DELETE FROM ignored_tracks WHERE id=?", (ignored_id,))
            return {"mbid_still_blocked": bool(entry["mbid"]), "urls_still_ignored": remaining}

    def ignored_recording(self, user: str, mbid: str | None):
        """Read the current MBID-only ignore status, independently of URLs."""
        if not mbid:
            return None
        return self.one(
            "SELECT id,mbid FROM ignored_tracks WHERE user_id=? AND mbid=?",
            (user, mbid),
        )

    def restore_ignored(self, ignored_id: str, user: str):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT id FROM ignored_tracks WHERE id=? AND user_id=?", (ignored_id, user)).fetchone()
            if not row:
                raise LookupError("Ignored music entry not found for this user")
            con.execute("DELETE FROM ignored_tracks WHERE id=?", (ignored_id,))

    def delete_track(self, track_id: str, user: str):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT id FROM tracks WHERE id=? AND user_id=?", (track_id, user)).fetchone()
            if not row:
                raise LookupError("Track not found for this user")
            con.execute("DELETE FROM tracks WHERE id=?", (track_id,))

    def delete_track_with_receipt(self, track_id: str, user: str, operation_id: str, action: str):
        """Commit deletion intent before touching files; retain cleanup metadata.

        A crash after commit cannot lose the paths needed to finish cleanup.
        Ignore rules and logical deletion belong to this same transaction.
        """
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute("SELECT user_id FROM operation_receipts WHERE operation_id=?", (operation_id,)).fetchone()
            if existing:
                if existing["user_id"] != user:
                    raise LookupError("Receipt not found for this user")
                return
            row = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (track_id, user)).fetchone()
            if not row:
                raise LookupError("Track not found for this user")
            paths = {asset[0] for asset in con.execute("SELECT path FROM assets WHERE track_id=?", (track_id,))}
            if row["file_path"]:
                paths.add(row["file_path"])
            from common import LIBRARY
            user_root = (LIBRARY / user).resolve()
            for path in paths:
                if not Path(path).resolve().is_relative_to(user_root):
                    raise ValueError("Refusing deletion outside this user's library")
            sources = [value[0] for value in con.execute(
                "SELECT DISTINCT m.source_id FROM memberships m JOIN track_origins o ON o.id=m.origin_id WHERE o.track_id=?", (track_id,),
            )]
            if action in {"delete_ignore", "delete_ignore_urls"}:
                if action == "delete_ignore_urls":
                    origin_count = con.execute(
                        "SELECT COUNT(*) FROM track_origins WHERE track_id=?", (track_id,),
                    ).fetchone()[0]
                    if origin_count != 1:
                        raise ValueError(
                            "Ignore URL only requires exactly one origin. "
                            "Use Technical details to manage a specific origin of a merged track."
                        )
                self.create_tombstone(
                    track_id, user,
                    "Deleted source URL(s) only" if action == "delete_ignore_urls"
                    else "Deleted and ignored from the web UI",
                    con=con, include_recording=action == "delete_ignore",
                )
            receipt = {"kind": "DELETED", "source_id": track_id, "target_id": None,
                       "track": dict(row), "paths": sorted(paths), "sources": sources}
            self._record_receipt_locked(con, operation_id, user, track_id, None, action, receipt)
            con.execute("DELETE FROM tracks WHERE id=?", (track_id,))

    def track_has_origins(self, track_id: str) -> bool:
        return bool(self.one("SELECT 1 AS ok FROM track_origins WHERE track_id=? LIMIT 1", (track_id,)))

    def manage_origin(self, track_id: str, origin_id: str, user: str, mode: str):
        """Separate or ignore ONE origin without touching the active audio.

        Playlists refer to origin IDs, so detaching preserves memberships; ignoring
        deletes only this origin's memberships and prevents monitored re-import.
        Never move/remove the provenance of the audio currently playing.
        """
        if mode not in {"detach", "ignore"}:
            raise ValueError("Unsupported origin operation")
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            track = con.execute(
                "SELECT * FROM tracks WHERE id=? AND user_id=?", (track_id, user)
            ).fetchone()
            origin = con.execute(
                "SELECT * FROM track_origins WHERE id=? AND track_id=? AND user_id=?",
                (origin_id, track_id, user),
            ).fetchone()
            if not track or not origin:
                raise LookupError("Origin not found on this track in the selected library")
            if (track["operation_state"] != "IDLE" or self._local_merge_reserved_locked(con, user, track_id)
                    or con.execute(
                        "SELECT 1 FROM jobs WHERE kind='track' AND target=? "
                        "AND state IN ('PENDING','RUNNING')", (track_id,),
                    ).fetchone()):
                raise ValueError("Finish the current track operation before changing its origins")
            count = con.execute(
                "SELECT COUNT(*) FROM track_origins WHERE track_id=?", (track_id,)
            ).fetchone()[0]
            if count < 2:
                raise ValueError("This is the only origin; use track deletion instead")
            if track["current_origin_id"] == origin_id or con.execute(
                "SELECT 1 FROM assets WHERE track_id=? AND state='CURRENT' AND origin_id=?",
                (track_id, origin_id),
            ).fetchone():
                raise ValueError(
                    "This origin supplies the current audio. Reprocess using the correct "
                    "other origin first, then remove or detach this one."
                )
            sources = [row[0] for row in con.execute(
                """SELECT DISTINCT source_id FROM memberships WHERE origin_id=? OR origin_id IN
                   (SELECT spotify_origin_id FROM spotify_audio_links WHERE audio_origin_id=?)""", (origin_id, origin_id)
            )]
            now = utcnow()
            new_id = None
            if mode == "detach":
                new_id = str(uuid.uuid4())
                playlist = origin["playlist_discovered_at"]
                first = origin["first_seen_at"]
                # A detached origin is an independent untagged recording, not a
                # second copy of the existing confirmed audio/identity.
                con.execute(
                    """INSERT INTO tracks(id,user_id,title,first_seen_at,
                       playlist_discovered_at,discovered_at,discovery_basis,health,
                       operation_state,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,'IDLE',?,?)""",
                    (new_id, user, origin["title"], first, playlist,
                     playlist or first, "playlist_added" if playlist else "first_seen",
                     "MISSING" if origin["downloadable"] else "UNAVAILABLE", now, now),
                )
                con.execute("UPDATE track_origins SET track_id=? WHERE id=?", (new_id, origin_id))
                transfer_origin(con, track_id, new_id, origin_id)
                self._transfer_spotify_origins_locked(con, track_id, new_id, origin_id)
                self._recompute_discovery_locked(con, new_id)
                if origin["provider"] == "spotify":
                    con.execute("DELETE FROM spotify_audio_links WHERE spotify_origin_id=?", (origin_id,))
                if track["mbid"]:
                    con.execute("INSERT OR IGNORE INTO origin_identity_rejections VALUES (?,?,?)",
                                (origin_id, track["mbid"], now))
                if origin["downloadable"]:
                    self.enqueue("track", new_id, user, {"mode": "ingest", "origin_id": origin_id}, con=con)
                    con.execute("UPDATE tracks SET operation_state='QUEUED',operation_kind='INGEST' WHERE id=?", (new_id,))
                # Historical replaced assets belong to the original recording,
                # never the new empty logical entry. Retain their source_url.
                con.execute(
                    "UPDATE assets SET origin_id=NULL WHERE track_id=? AND origin_id=?",
                    (track_id, origin_id),
                )
            else:
                # Tombstone ONLY this URL, not the merged recording MBID.
                # A fresh ignored_tracks group allows Maintenance > Restore.
                ignored_id = str(uuid.uuid4())
                con.execute(
                    "INSERT INTO ignored_tracks(id,user_id,mbid,title,created_at,reason) "
                    "VALUES (?,?,NULL,?,?,?)",
                    (ignored_id, user, origin["title"], now,
                     "Removed incorrect origin from merged recording"),
                )
                con.execute(
                    """INSERT INTO ignored_origins(user_id,provider,media_key,url,
                       title,ignored_track_id,created_at) VALUES (?,?,?,?,?,?,?)""",
                    (user, origin["provider"], origin["media_key"], origin["url"],
                     origin["title"], ignored_id, now),
                )
                con.execute("DELETE FROM track_origins WHERE id=?", (origin_id,))
            # The original track's discovery event might have come from the
            # removed video. Recalculate only from its remaining origins.
            first = con.execute(
                "SELECT MIN(first_seen_at) FROM track_origins WHERE track_id=?", (track_id,)
            ).fetchone()[0]
            playlist_origins = con.execute(
                "SELECT MIN(playlist_discovered_at) FROM track_origins WHERE track_id=?",
                (track_id,),
            ).fetchone()[0]
            playlist_members = con.execute(
                """SELECT MIN(m.added_at) FROM memberships m
                   JOIN sources s ON s.id=m.source_id
                   JOIN track_origins o ON o.id=m.origin_id
                   WHERE o.track_id=? AND s.is_playlist=1 AND m.added_at IS NOT NULL""",
                (track_id,),
            ).fetchone()[0]
            playlist = _earliest(playlist_origins, playlist_members)
            discovered = playlist or first
            changed = discovered != track["discovered_at"]
            con.execute(
                """UPDATE tracks SET first_seen_at=?,playlist_discovered_at=?,
                   discovered_at=?,discovery_basis=?,updated_at=? WHERE id=?""",
                (first, playlist, discovered,
                 "playlist_added" if playlist else "first_seen", now, track_id),
            )
            # Update the encoded file's discovery tag through the ordinary job
            # worker, which refreshes its stored fingerprint afterwards.
            comment_queued = False
            if track["health"] == "AVAILABLE" and track["current_asset_id"]:
                comment_queued = self.enqueue(
                    "track", track_id, user, {"mode": "comment"}, con=con,
                )
                if comment_queued:
                    con.execute(
                        "UPDATE tracks SET operation_state='QUEUED',operation_kind='COMMENT' WHERE id=?",
                        (track_id,),
                    )
            return {"mode": mode, "track_id": track_id, "origin_id": origin_id,
                    "new_track_id": new_id, "source_ids": sources,
                    "discovery_changed": changed, "comment_queued": comment_queued}

    def dashboard_tracks(self, user: str, page: int, limit: int, status: str = "ALL", query: str = ""):
        self.require_user(user)
        where, params = track_where(user, status, query)
        total = self.one(f"SELECT COUNT(*) AS n FROM tracks t WHERE {where}", params)["n"]
        rows = self.rows(
            f"""SELECT t.*,a.sha256,a.size_bytes,a.mtime_ns,a.downloader_name,a.downloader_version,
                       a.source_url AS asset_source_url,o.provider AS current_provider,o.url AS current_url,
                       CASE WHEN al.track_id IS NULL THEN 0 ELSE 1 END AS album_locked
                FROM tracks t LEFT JOIN assets a ON a.id=t.current_asset_id
                LEFT JOIN track_origins o ON o.id=t.current_origin_id
                LEFT JOIN album_track_locks al ON al.track_id=t.id AND al.user_id=t.user_id
                WHERE {where}
                ORDER BY t.updated_at DESC,t.id LIMIT ? OFFSET ?""", (*params, limit, (page - 1) * limit),
        )
        # Page-batched associations avoid four new database connections per row
        # on every poll. The API caps a page at 100 IDs.
        ids = [row["id"] for row in rows]
        origins, playlists, jobs, issues = {}, {}, {}, {}
        if ids:
            marks = ",".join("?" for _ in ids)
            for origin in self.rows(f"SELECT * FROM track_origins WHERE track_id IN ({marks}) ORDER BY last_download_at DESC,id", ids):
                origins.setdefault(origin["track_id"], []).append(origin)
            for playlist in self.rows(
                f"""SELECT o.track_id,s.id,s.title,MIN(m.added_at) AS added_at
                    FROM memberships m JOIN sources s ON s.id=m.source_id JOIN track_origins o ON o.id=m.origin_id
                    WHERE o.track_id IN ({marks}) AND s.is_playlist=1
                    GROUP BY o.track_id,s.id,s.title ORDER BY added_at""", ids,
            ):
                playlists.setdefault(playlist.pop("track_id"), []).append(playlist)
            for job in self.rows(f"SELECT target,not_before,defer_count,download_failures,cancel_requested,stage,payload FROM jobs WHERE kind='track' AND state IN ('PENDING','RUNNING') AND target IN ({marks})", ids):
                jobs[job["target"]] = job
            for issue in self.rows(f"SELECT track_id,COUNT(*) AS n FROM integrity_issues WHERE resolved_at IS NULL AND track_id IN ({marks}) GROUP BY track_id", ids):
                issues[issue["track_id"]] = issue["n"]
        for row in rows:
            row["approval_token"] = self.approval_token(row) if row["operation_state"] == "NEEDS_APPROVAL" else None
            row["choices"] = [{key: value for key, value in choice.items() if key != "tags"} for choice in json.loads(row.pop("choices") or "[]")]
            row.pop("selected", None)
            row.pop("pending_operation", None)
            row["origins"] = origins.get(row["id"], [])
            row["source_providers"] = sorted({o["provider"] for o in row["origins"] if o["is_discovery"]})
            job = jobs.get(row["id"], {})
            row["retry_at"] = job.get("not_before")
            row["defer_count"] = int(job.get("defer_count") or 0)
            row["download_failures"] = int(job.get("download_failures") or 0)
            row["job_stage"] = job.get("stage")
            row["cancellation_pending"] = bool(job.get("cancel_requested"))
            payload = json.loads(job.get("payload") or "{}")
            row["active_origin_id"] = payload.get("origin_id")
            row["job_origin_id"] = row["active_origin_id"]
            row["can_stop_download"] = bool(payload.get("origin_id") and job.get("stage") not in {"applying", "publishing"}
                                                and _downloads_from_origin(payload))
            row["needs_source"] = not row.get("current_asset_id") and not any(o["downloadable"] and o["download_enabled"] for o in row["origins"])
            row["can_merge_local"] = self._can_merge_local(row, row["origins"])
            row["playlists"] = playlists.get(row["id"], [])
            row["issue_count"] = issues.get(row["id"], 0)
        stats_rows = self.rows(
            """SELECT COUNT(*) AS total,SUM(health='AVAILABLE') AS available,
               SUM(operation_state='QUEUED') AS queued,SUM(operation_state='RUNNING') AS running,
               SUM(operation_state IN ('QUEUED','RUNNING')) AS working,
               SUM(operation_state='DEFERRED') AS deferred,SUM(operation_state='NEEDS_APPROVAL') AS approval,
               SUM(operation_state='FAILED') AS failed,SUM(operation_state='STOPPED') AS stopped,SUM(health='MISSING' OR operation_state IN ('FAILED','STOPPED')) AS attention
               FROM tracks WHERE user_id=?""", (user,),
        )[0]
        return {"tracks": rows, "total": total, "page": page, "limit": limit,
                "stats": {key: int(value or 0) for key, value in stats_rows.items()}, "stats_scope": "library_user"}

    def track_details(self, track_id: str, user: str):
        track = self.owned("tracks", track_id, user)
        track["origins"] = self.origins_for_track(track_id, user)
        track["source_providers"] = sorted({o["provider"] for o in track["origins"] if o["is_discovery"]})
        track["spotify_audio_links"] = self.rows(
            """SELECT l.* FROM spotify_audio_links l JOIN track_origins o ON o.id=l.spotify_origin_id
               WHERE o.track_id=? AND o.user_id=? ORDER BY l.spotify_origin_id""", (track_id, user),
        )
        track["assets"] = self.rows("SELECT * FROM assets WHERE track_id=? ORDER BY id DESC", (track_id,))
        track["identity_history"] = self.rows("SELECT * FROM identity_history WHERE user_id=? AND track_id=? ORDER BY id DESC", (user, track_id))
        track["integrity_issues"] = self.rows("SELECT * FROM integrity_issues WHERE user_id=? AND track_id=? AND resolved_at IS NULL ORDER BY severity DESC,id", (user, track_id))
        job = self.one(
            "SELECT * FROM jobs WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')",
            (track_id,),
        ) or {}
        payload = json.loads(job.get("payload") or "{}")
        track["active_origin_id"] = payload.get("origin_id")
        track["job_origin_id"] = track["active_origin_id"]
        track["job_stage"] = job.get("stage")
        track["cancellation_pending"] = bool(job.get("cancel_requested"))
        track["download_failures"] = int(job.get("download_failures") or 0)
        track["can_stop_download"] = bool(
            payload.get("origin_id") and job.get("stage") not in {"applying", "publishing"}
            and _downloads_from_origin(payload)
        )
        track["needs_source"] = not track.get("current_asset_id") and not any(
            origin["downloadable"] and origin["download_enabled"] for origin in track["origins"]
        )
        track["can_merge_local"] = self._can_merge_local(track, track["origins"])
        return track

    def replace_integrity_issues(self, user: str, issues: list[dict]):
        now = utcnow()
        keys = {issue["issue_key"] for issue in issues}
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            if keys:
                placeholders = ",".join("?" for _ in keys)
                con.execute(f"UPDATE integrity_issues SET resolved_at=? WHERE user_id=? AND resolved_at IS NULL AND issue_key NOT IN ({placeholders})", (now, user, *keys))
            else:
                con.execute("UPDATE integrity_issues SET resolved_at=? WHERE user_id=? AND resolved_at IS NULL", (now, user))
            for issue in issues:
                con.execute(
                    """INSERT INTO integrity_issues(user_id,issue_key,track_id,asset_id,kind,severity,message,
                       details,detected_at,resolved_at) VALUES (?,?,?,?,?,?,?,?,?,NULL)
                    ON CONFLICT(user_id,issue_key) DO UPDATE SET track_id=excluded.track_id,asset_id=excluded.asset_id,
                      kind=excluded.kind,severity=excluded.severity,message=excluded.message,
                      details=excluded.details,detected_at=excluded.detected_at,resolved_at=NULL""",
                    (user, issue["issue_key"], issue.get("track_id"), issue.get("asset_id"), issue["kind"],
                     issue["severity"], issue["message"], json.dumps(issue.get("details", {})), now),
                )

    def integrity_report(self, user: str, page: int = 1, limit: int = 50, kind: str = "ALL"):
        self.require_user(user)
        page, limit = max(1, page), min(100, max(1, limit))
        summary = self.one(
            """SELECT COUNT(*) AS total,COALESCE(SUM(severity='ERROR'),0) AS errors,
               COALESCE(SUM(severity='WARNING'),0) AS warnings
               FROM integrity_issues WHERE user_id=? AND resolved_at IS NULL""", (user,),
        )
        counts = self.rows("SELECT kind,COUNT(*) AS count FROM integrity_issues WHERE user_id=? AND resolved_at IS NULL GROUP BY kind ORDER BY kind", (user,))
        clauses, args = "i.user_id=? AND i.resolved_at IS NULL", [user]
        if kind != "ALL":
            clauses += " AND i.kind=?"
            args.append(kind)
        total = self.one(f"SELECT COUNT(*) AS n FROM integrity_issues i WHERE {clauses}", args)["n"]
        issues = self.rows(
            f"""SELECT i.*,t.title AS track_title,t.matched_title AS track_matched_title,t.health AS track_health
                FROM integrity_issues i LEFT JOIN tracks t ON t.id=i.track_id WHERE {clauses}
                ORDER BY CASE i.severity WHEN 'ERROR' THEN 0 WHEN 'WARNING' THEN 1 ELSE 2 END,i.id
                LIMIT ? OFFSET ?""", (*args, limit, (page - 1) * limit),
        )
        for issue in issues:
            issue["details"] = json.loads(issue["details"] or "{}")
            title = issue.pop("track_title")
            matched = issue.pop("track_matched_title")
            health = issue.pop("track_health")
            if issue["track_id"]:
                issue["track"] = {"id": issue["track_id"], "title": title, "matched_title": matched, "health": health}
        running = self.one("SELECT 1 FROM jobs WHERE kind='integrity' AND target=? AND state IN ('PENDING','RUNNING')", (user,))
        return {"issues": issues, "summary": summary, "running": bool(running),
                "last_run": self.setting(f"integrity_last:{user}"), "repairable_tracks": len(self.repair_candidates(user)),
                "page": page, "limit": limit, "total": total, "kinds": counts}

    def reserve_musicbrainz_background(self, interval: float = 20.0) -> float:
        """Limit total background MusicBrainz traffic while ingestion is active.

        Catalogue and Approval share this small allowance. Foreground Beets and
        interactive requests remain on the normal MusicBrainz host clock.
        A denied reservation does NOT move the deadline into the future:
        repeated polling cannot create an ever-growing queue.
        """
        now = time.time()
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            active = con.execute(
                """SELECT 1 FROM jobs WHERE kind='track' AND cancel_requested=0
                   AND (state='RUNNING' OR (state='PENDING' AND not_before<=?))
                   LIMIT 1""",
                (now + 60.0,),
            ).fetchone()
            if not active:
                return 0.0
            key = "musicbrainz.org:background-budget"
            row = con.execute("SELECT next_at FROM api_clock WHERE host=?", (key,)).fetchone()
            if row and row["next_at"] > now:
                return row["next_at"] - now
            con.execute(
                """INSERT INTO api_clock(host,next_at) VALUES (?,?)
                   ON CONFLICT(host) DO UPDATE SET next_at=excluded.next_at""",
                (key, now + interval),
            )
        return 0.0

    def reserve_api(self, host, interval):
        with self.db() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT next_at FROM api_clock WHERE host=?", (host,)).fetchone()
            now = time.time()
            at = max(now, row[0] if row else now)
            con.execute("INSERT INTO api_clock VALUES (?,?) ON CONFLICT(host) DO UPDATE SET next_at=excluded.next_at", (host, at + interval))
        return max(0, at - now)

    def defer_api(self, host, until):
        self.execute("INSERT INTO api_clock VALUES (?,?) ON CONFLICT(host) DO UPDATE SET next_at=MAX(next_at,excluded.next_at)", (host, until))
