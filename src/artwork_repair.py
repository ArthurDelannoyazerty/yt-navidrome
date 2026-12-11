"""Explicit maintenance for legacy shared album artwork.

Do not infer that every shared digest is wrong or delete unregistered folder
art. Work uses the existing per-track queue and publication journal.
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3

from artwork_jobs import queue, revision
from common import atomic_copy, sha256_file

SIDECARS = {"cover.jpg", "cover.jpeg", "cover.png", "cover.webp"}


def quarantine_shared(store, user):
    """Move only exact flat-directory Beets artpaths to a content-hash backup."""
    from common import LIBRARY
    dbpath = store.path.parent / "beets" / user / "library.db"
    folder = LIBRARY.resolve() / user / "audio"
    if not dbpath.is_file() or not folder.is_dir() or folder.resolve() != folder:
        return [], []
    try:
        with sqlite3.connect(dbpath.resolve().as_uri() + "?mode=ro", uri=True) as con:
            artpaths = con.execute("SELECT DISTINCT artpath FROM albums WHERE artpath IS NOT NULL").fetchall()
    except sqlite3.Error as exc:
        return [], ["Could not inspect legacy Beets artwork paths: " + str(exc)]
    moved, warnings = [], []
    for (value,) in artpaths:
        if not value:
            continue
        try:
            path = Path(os.fsdecode(value))
            if (path.parent != folder or path.name.lower() not in SIDECARS
                    or path.is_symlink() or not path.is_file() or path.resolve() != path):
                continue
            before = sha256_file(path)
            destination = store.path.parent / "artwork" / "legacy-shared" / user / (before + "-" + path.name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.is_symlink():
                raise ValueError("Backup is a symlink")
            if not destination.exists():
                atomic_copy(path, destination)
            if sha256_file(destination) != before or sha256_file(path) != before:
                raise ValueError("Shared cover changed during backup; original retained")
            path.unlink()
            moved.append(str(destination))
            store.event("INFO", "Backed up legacy shared artwork to " + str(destination), user=user)
        except (OSError, ValueError, TypeError) as exc:
            warnings.append("Shared cover not moved: " + str(exc))
    return moved, warnings


def repair_library(store, user):
    store.require_user(user)
    moved, warnings = quarantine_shared(store, user)
    # Include historical installations without artwork provenance, but do not
    # touch already verified/source images or a manually pinned cover.
    rows = store.rows("""WITH collisions AS (
        SELECT digest FROM artwork_candidates WHERE user_id=?
        AND source_type IN ('coverart','embedded') GROUP BY digest
        HAVING COUNT(DISTINCT NULLIF(release_id,''))>1 AND SUM(source_type='coverart')>0
    )
    SELECT t.id,t.operation_state FROM tracks t
    LEFT JOIN artwork_preferences p ON p.track_id=t.id AND p.user_id=t.user_id
    LEFT JOIN artwork_candidates c ON c.id=p.candidate_id AND c.track_id=t.id AND c.user_id=t.user_id
    WHERE t.user_id=? AND t.health='AVAILABLE' AND t.current_asset_id IS NOT NULL
      AND COALESCE(p.mode,'auto')='auto'
      AND ((COALESCE(t.release_id,'')<>'' AND COALESCE(c.source_type,'') IN ('','coverart','embedded'))
           OR c.source_type='coverart'
           OR (c.source_type='embedded' AND c.digest IN (SELECT digest FROM collisions)))
    ORDER BY t.id""", (user, user))
    queued = skipped = 0
    for row in rows:
        if row["operation_state"] != "IDLE":
            skipped += 1
            continue
        try:
            with store.db() as con:
                track = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (row["id"], user)).fetchone()
                if not track or track["operation_state"] != "IDLE":
                    skipped += 1
                    continue
                token = revision(con, track)
            queue(store, row["id"], user, token, repair_shared=True)
            queued += 1
        except (LookupError, ValueError, OSError):
            skipped += 1
    pinned = store.one("SELECT COUNT(*) AS n FROM artwork_preferences WHERE user_id=? AND mode='manual'", (user,))["n"]
    for warning in warnings:
        store.event("WARNING", warning, user=user)
    message = (f"Queued {queued} legacy cover revalidations; {skipped} busy or unavailable; "
               f"{pinned} pinned covers protected; {len(moved)} shared cover files backed up.")
    if warnings:
        message += f" {len(warnings)} backup warnings; see Activity."
    return {"queued": queued, "skipped": skipped, "pinned": pinned,
            "backups": moved, "warnings": warnings, "message": message}
