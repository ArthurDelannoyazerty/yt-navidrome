"""Bounded read-only preparation for durable shared-cover repair jobs.

Only the ordinary serial file worker publishes music or edits the Beets DB.
The look-ahead window may download/cache artwork and read tags concurrently.
Pending jobs, not an in-memory batch, remain the authority across restarts.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

from artwork import Artwork, MAX_BYTES
from common import sha256_file
from http_policy import HttpPolicy

READERS = 4
WINDOW = 16
REPAIR = """COALESCE(json_extract(j.payload,'$.mode'),'')='artwork'
 AND COALESCE(json_extract(j.payload,'$.repair_shared'),0)=1"""


class CoverSession(requests.Session):
    """Use the shared host clocks without monkeypatching the web process."""
    def __init__(self, store, report=None):
        super().__init__()
        self.policy = HttpPolicy(store, report, due_slots=True)
        self.headers["User-Agent"] = os.getenv("HTTP_USER_AGENT", "Music-Ingestor/0.3")

    def send(self, request, **kwargs):
        return self.policy.send(requests.Session.send, self, request, **kwargs)


def _cover_url(url, release):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme not in {"https", "http"} or parsed.username or parsed.password
            or parsed.port not in {None, 443, 80} or parsed.fragment):
        raise ValueError("Unexpected Cover Art Archive redirect")
    if host == "coverartarchive.org":
        if not parsed.path.startswith("/release/" + release + "/"):
            raise ValueError("Cover request left its exact MusicBrainz release")
    elif host == "archive.org" or host.endswith(".archive.org"):
        if "mbid-" + release not in parsed.path.split("/"):
            raise ValueError("Cover redirect left its exact MusicBrainz release")
    else:
        raise ValueError("Cover Art Archive redirected to an untrusted host")
    # CAA sometimes advertises http archive.org URLs. Fetch via TLS instead.
    return urlunsplit(("https", host, parsed.path, parsed.query, ""))


def fetch_cover(session, release):
    """Use the documented direct front thumbnail endpoint, not an album scan."""
    def fetch(suffix):
        url = "https://coverartarchive.org/release/" + release + "/" + suffix
        for redirects in range(6):
            url = _cover_url(url, release)
            with session.get(url, timeout=(5, 20), stream=True, allow_redirects=False,
                             headers={"Accept": "image/jpeg,image/png,image/webp,*/*;q=0.1"}) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location")
                    if not location:
                        raise ValueError("Cover redirect lacks a location")
                    url = urljoin(url, location)
                    continue
                if response.status_code == 404:
                    return None, bool(redirects)
                response.raise_for_status()
                if response.status_code != 200 or int(response.headers.get("Content-Length", "0")) > MAX_BYTES:
                    raise ValueError("Release cover is unavailable or too large")
                data = bytearray()
                for chunk in response.iter_content(65536):
                    if len(data) + len(chunk) > MAX_BYTES:
                        raise ValueError("Release cover exceeds 8 MiB")
                    data.extend(chunk)
                return bytes(data), False
        raise ValueError("Too many Cover Art Archive redirects")

    data, thumbnail_missing = fetch("front-1200")
    # A missing release/front returns 404 immediately. Only retry with the
    # original if CAA actually pointed to a missing pre-sized thumbnail.
    if data is None and thumbnail_missing:
        data, _ = fetch("front")
    return data


def file_signature(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def track_identity(track, asset, preference):
    return (track["id"], track["user_id"], track["file_path"], track["current_asset_id"],
            track["mbid"], track["release_id"], asset["sha256"],
            tuple(preference[k] for k in ("mode", "candidate_id", "framing")) if preference else None)


def owned_path(track, asset):
    from common import LIBRARY
    if not asset or not track.get("file_path") or asset["id"] != track["current_asset_id"]:
        raise ValueError("Current audio changed; reopen its artwork")
    path = Path(asset["path"])
    root = (LIBRARY / track["user_id"]).resolve()
    if (str(path) != track["file_path"] or path.resolve() != path or
            not path.is_relative_to(root) or not path.is_file() or path.suffix.lower() != ".opus"):
        raise ValueError("Audio is missing or outside this library")
    return path


def prepare_job(store, job, *, fetch=None):
    """Read tags and select replacement bytes, without copying or saving audio."""
    payload = json.loads(job["payload"])
    track = store.owned("tracks", job["target"], job["user_id"])
    directory = store.path.parent / "staging" / ("artwork-" + track["id"] + "-" + payload["operation"])
    # Old and new publication manifests and finalized receipts take precedence.
    if (directory / "image-plan.json").exists() or store.operation_receipt(payload["operation"]):
        return None
    asset = store.current_asset(track["id"])
    if not asset or asset["id"] != payload["asset_id"]:
        raise ValueError("Current audio changed; reopen its artwork")
    path = owned_path(track, asset)
    service = Artwork(store)
    identity = track_identity(track, asset, service.preference(track))
    signature = file_signature(path)
    if not asset.get("sha256"):
        raise ValueError("Audio integrity fingerprint is missing; verify it first")
    # A no-op needs no full-file hash if the recorded stat is still current:
    # it never writes audio or replaces the integrity fingerprint. If the
    # stat differs, verify the existing hash before making any decision.
    if (signature[2], signature[3]) != (asset.get("size_bytes"), asset.get("mtime_ns")):
        if sha256_file(path) != asset["sha256"]:
            raise ValueError("Audio changed externally; verify it before changing artwork")
    with CoverSession(store, lambda level, message: store.event(level, message, user=track["user_id"],
                                                                  target=track["id"])) as session:
        fetcher = fetch or (lambda release: fetch_cover(session, release))
        if payload.get("album_art"):
            from album_covers import plan_cover
            result, image = plan_cover(service, track, path, payload, fetcher)
        else:
            result, image = service.plan(track, path, repair_shared=True, strict_provider=True,
                                         release_fetcher=fetcher, get=session.get)
    if file_signature(path) != signature:
        raise ValueError("Audio changed while preparing artwork; file retained")
    return {"identity": identity, "signature": signature, "artwork": result, "image": image}


class RepairPreparation:
    """A fixed-size window grouped by release; only completed plans can publish."""
    def __init__(self, store, *, readers=READERS, window=WINDOW, prepare=prepare_job):
        self.store = store
        self.readers = max(1, readers)
        self.window = max(self.readers, window)
        self.prepare = prepare
        self.tasks = {}

    def prime(self):
        # Interleave the first tracks of distinct release groups in the
        # preparation window. A 100-track OST must not occupy all four
        # network slots with readers waiting for the same release lock.
        rows = self.store.rows("""WITH eligible AS (
            SELECT j.*,COALESCE(NULLIF(t.release_id,''),t.id) AS release_group
            FROM jobs j JOIN tracks t ON t.id=j.target AND t.user_id=j.user_id
            WHERE j.kind='track' AND j.state='PENDING' AND j.cancel_requested=0
              AND j.not_before<=? AND """ + REPAIR + """
        ), ranked AS (
            SELECT *,ROW_NUMBER() OVER (PARTITION BY release_group ORDER BY id) AS group_position
            FROM eligible
        ) SELECT * FROM ranked
        ORDER BY CASE WHEN stage='applying' THEN 0 ELSE 1 END,group_position,release_group,id LIMIT ?""",
            (time.time(), self.window))
        wanted = {row["id"] for row in rows}
        # Discard stale plans (cancelled, deferred or displaced by higher priority
        # work). Running readers can finish their cache-only work safely.
        for key, task in list(self.tasks.items()):
            if key not in wanted and task.done():
                self.tasks.pop(key)
                if not task.cancelled():
                    task.exception()
        running = sum(not task.done() for task in self.tasks.values())
        for row in rows:
            if running >= self.readers or len(self.tasks) >= self.window:
                break
            if row["id"] not in self.tasks:
                self.tasks[row["id"]] = asyncio.create_task(
                    asyncio.to_thread(self.prepare, self.store, row))
                running += 1
        return [key for key, task in self.tasks.items() if key in wanted and task.done()]

    async def take(self, job):
        task = self.tasks.pop(job["id"], None)
        if task is None:
            # Direct worker invocations (including tests) still use the same
            # read-only preparation path, without requiring the scheduler.
            from audio_analysis_publish import finish_file_mutation
            return await finish_file_mutation(self.prepare, self.store, job)
        return task.result()

    def discard(self, job_id):
        task = self.tasks.pop(job_id, None)
        if task and task.done() and not task.cancelled():
            task.exception()

    async def close(self):
        # to_thread readers can write cache blobs. Wait for them before the
        # main lifespan releases the single-instance lock.
        if self.tasks:
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
            self.tasks.clear()
