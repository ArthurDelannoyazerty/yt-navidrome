"""Durable, individually reviewed name changes and their per-track work."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS language_changes (
 id TEXT PRIMARY KEY,
 user_id TEXT NOT NULL REFERENCES users(name) ON DELETE CASCADE,
 group_key TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('artist','album','title')),
 before_name TEXT NOT NULL,
 after_name TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'waiting'
   CHECK(status IN ('waiting','approved','not_approved','processing','failed')),
 revision TEXT NOT NULL,
 current INTEGER NOT NULL DEFAULT 1 CHECK(current IN (0,1)),
 present INTEGER NOT NULL DEFAULT 1 CHECK(present IN (0,1)),
 track_count INTEGER NOT NULL DEFAULT 0,
 error TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS language_change_current
 ON language_changes(user_id,group_key) WHERE current=1;
CREATE INDEX IF NOT EXISTS language_change_page
 ON language_changes(user_id,status,present,created_at,id);
CREATE TABLE IF NOT EXISTS language_change_members (
 id TEXT PRIMARY KEY,
 change_id TEXT NOT NULL REFERENCES language_changes(id) ON DELETE CASCADE,
 track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
 user_id TEXT NOT NULL REFERENCES users(name) ON DELETE CASCADE,
 fields TEXT NOT NULL,
 asset_id INTEGER NOT NULL,
 mbid TEXT,
 release_id TEXT,
 status TEXT NOT NULL DEFAULT 'waiting'
   CHECK(status IN ('waiting','processing','applied','failed')),
 job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
 error TEXT,
 updated_at TEXT NOT NULL,
 UNIQUE(change_id,track_id)
);
CREATE INDEX IF NOT EXISTS language_member_dispatch
 ON language_change_members(status,change_id);
"""
