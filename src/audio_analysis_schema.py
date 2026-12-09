"""Durable automatic enrichment; deliberately separate from personal ratings."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS audio_analysis_tracks (
 track_id TEXT PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
 user_id TEXT NOT NULL REFERENCES users(name),
 revision TEXT NOT NULL,
 source_sha TEXT NOT NULL,
 engine_version TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued'
   CHECK(state IN ('queued','running','analyzed','publishing','complete','failed','blocked')),
 audio_hash TEXT,
 result TEXT NOT NULL DEFAULT '{}',
 attempts INTEGER NOT NULL DEFAULT 0,
 retry_at REAL NOT NULL DEFAULT 0,
 metadata_pending INTEGER NOT NULL DEFAULT 0,
 metadata_version TEXT NOT NULL DEFAULT '',
 metadata_checked_at REAL NOT NULL DEFAULT 0,
 error TEXT,
 updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audio_analysis_due
 ON audio_analysis_tracks(state,retry_at,updated_at);
CREATE INDEX IF NOT EXISTS audio_analysis_user
 ON audio_analysis_tracks(user_id,state);
CREATE TABLE IF NOT EXISTS audio_analysis_cache (
 audio_hash TEXT NOT NULL,
 engine_version TEXT NOT NULL,
 result TEXT NOT NULL,
 created_at TEXT NOT NULL,
 PRIMARY KEY(audio_hash,engine_version)
);
"""
