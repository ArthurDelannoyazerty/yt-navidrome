"""One event stream per library. SQLite jobs survive web restarts and disconnects."""
from __future__ import annotations

import asyncio
import json
import threading
from collections import defaultdict

SCHEMA = """
CREATE TABLE IF NOT EXISTS album_steps(
 user_id TEXT NOT NULL, group_id TEXT NOT NULL, track_id TEXT NOT NULL,
 change_id TEXT, job_id INTEGER NOT NULL, album TEXT NOT NULL, anchor TEXT,
 PRIMARY KEY(user_id, group_id, track_id),
 FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS album_step_job ON album_steps(job_id);
CREATE INDEX IF NOT EXISTS album_step_change ON album_steps(change_id);
"""


def progress(store, user):
    # Include every active batch, even when newer batches have finished.
    # Return only a small recent history. No file or catalogue reads.
    rows = store.rows("""
        WITH chosen AS (
          SELECT s.group_id FROM jobs j JOIN album_steps s ON s.job_id=j.id
          WHERE s.user_id=? AND j.state IN ('PENDING','RUNNING')
          UNION SELECT group_id FROM (
            SELECT group_id FROM album_steps WHERE user_id=?
            GROUP BY group_id ORDER BY max(rowid) DESC LIMIT 6))
        SELECT s.*,j.state,j.error,j.kind,j.not_before,
               json_extract(r.result,'$.artwork_status') AS art_status
        FROM chosen JOIN album_steps s ON s.group_id=chosen.group_id AND s.user_id=?
        JOIN jobs j ON j.id=s.job_id AND j.user_id=s.user_id
        LEFT JOIN operation_receipts r ON j.kind='track' AND r.user_id=s.user_id
           AND r.operation_id=json_extract(j.payload,'$.operation')
        ORDER BY s.rowid DESC""", (user, user, user))
    groups = {}
    for row in rows:
        group = groups.setdefault(row["group_id"], {
            "id": row["group_id"], "title": row["album"], "anchor": row["anchor"],
            "total": 0, "done": 0, "tagged": 0, "failed": 0, "missing": 0,
            "running": False, "pending": [], "tracks": [], "covers": 0, "errors": []})
        if len(group["tracks"]) < 500:
            group["tracks"].append(row["track_id"])
        group["total"] += 1
        cover = row["kind"] == "track"
        if cover or row["state"] == "DONE":
            group["tagged"] += 1
        if row["state"] in ("PENDING", "RUNNING"):
            if len(group["pending"]) < 500:
                group["pending"].append(row["track_id"])
            group["running"] |= row["state"] == "RUNNING"
            group["covers"] += int(cover)
        elif row["state"] == "DONE":
            group["done"] += 1
            group["missing"] += int(row["art_status"] == "unresolved")
        else:
            group["failed"] += 1
            if len(group["errors"]) < 3:
                group["errors"].append({"track": row["track_id"], "change": None if cover else row["change_id"],
                                        "message": row["error"] or row["state"]})
    for group in groups.values():
        if not group["pending"] or group["total"] > 500:
            group.pop("tracks")
        if group["total"] > 500:
            # A library-wide artwork run has no individual family selections.
            group["pending"] = group["pending"][:1]
    return list(groups.values())


class AlbumEvents:
    def __init__(self, clusters):
        self.clusters = clusters
        self.listeners = defaultdict(set)
        self.lock = threading.Lock()
        self.wake = asyncio.Event()
        self.worker_loop = None

    async def idle(self, seconds):
        self.worker_loop = asyncio.get_running_loop()
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        self.wake.clear()

    def finished(self, job):
        # Keep a reusable snapshot while the album is being written. Refresh
        # on the last tag and on the last cover, never once per track.
        more = self.clusters.store.one("""
          SELECT 1 FROM album_steps current JOIN album_steps other
           ON other.user_id=current.user_id AND other.group_id=current.group_id
          JOIN jobs j ON j.id=other.job_id
          WHERE (current.job_id=? OR current.change_id=?) AND j.kind=? AND j.state IN ('PENDING','RUNNING') LIMIT 1
        """, (job["id"], job["target"] if job["kind"] == "album" else None, job["kind"]))
        self.signal(job["user_id"], invalidate=not more)

    def signal(self, user, *, invalidate=False, wake=False):
        if wake and self.worker_loop and not self.worker_loop.is_closed():
            self.worker_loop.call_soon_threadsafe(self.wake.set)
        if invalidate:
            self.clusters.invalidate(user)
        with self.lock:
            for loop, event in self.listeners.get(user, ()):
                if not loop.is_closed():
                    loop.call_soon_threadsafe(event.set)

    async def stream(self, user):
        event = asyncio.Event()
        client = (asyncio.get_running_loop(), event)
        with self.lock:
            self.listeners[user].add(client)
        try:
            yield "retry: 5000\n\n"
            event.set()
            while True:
                try:
                    await asyncio.wait_for(event.wait(), 25)
                except asyncio.TimeoutError:
                    yield ": keep alive\n\n"
                    continue
                event.clear()
                groups = await asyncio.to_thread(progress, self.clusters.store, user)
                yield "data: " + json.dumps(groups, separators=(",", ":")) + "\n\n"
                await asyncio.sleep(.2)  # coalesce a burst, no idle polling
        finally:
            with self.lock:
                self.listeners[user].discard(client)
                if not self.listeners[user]:
                    del self.listeners[user]
