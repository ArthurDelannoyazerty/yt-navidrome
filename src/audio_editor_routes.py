"""Catalogue audio editor: read one selected waveform and queue local edits."""
from __future__ import annotations

import array
import base64
import math
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from fastapi import Query, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from audio_editor import context, duration_ms, editor_directory, queue, reviewed_track, signature
from library_query import track_search_clause

MAX_BINS = 30000
WAVE_RATE = 4000
PREVIEW_TTL = 3600
PREVIEW_MAX_BYTES = 512 * 1024 * 1024
WAVE_LOCK = threading.BoundedSemaphore(2)
PREVIEW_LOCK = threading.Lock()


class Selection(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class Cut(Selection):
    start_ms: int = Field(ge=0, strict=True)
    end_ms: int = Field(gt=0, strict=True)


def waveform(path, duration):
    # Bounded, compact min/max envelope at approximately 10 ms resolution.
    # Decode only on explicit editor opening; never analyze a whole library.
    # The envelope is for navigation, not the sample-exact cut itself.
    frames = max(40, math.ceil(duration * WAVE_RATE / 1000 / MAX_BINS))
    with tempfile.TemporaryFile() as raw:
        run = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
            "-map", "0:a:0", "-ac", "2", "-ar", str(WAVE_RATE),
            "-f", "s16le", "-"], stdout=raw, stderr=subprocess.PIPE, timeout=240)
        if run.returncode:
            raise ValueError("Could not decode the selected track's waveform")
        raw.seek(0)
        peaks = bytearray()
        for _ in range(MAX_BINS + 2):
            data = raw.read(frames * 4)
            if not data:
                break
            values = array.array("h")
            values.frombytes(data)
            if sys.byteorder != "little":
                values.byteswap()
            peaks.extend(((min(values) + 32768) // 256, (max(values) + 32768) // 256))
        if not peaks or raw.read(1):
            raise ValueError("Waveform duration exceeded its bounded representation")
    return {"period_ms": frames * 1000 / WAVE_RATE,
            "peaks": base64.b64encode(peaks).decode("ascii")}


def preview_file(store, track, path):
    """Short-lived, seekable, cover-free packet-copy preview outside the library."""
    directory = editor_directory(store, "previews", track["user_id"], track["id"])
    # The fingerprint is from the verified DB asset, not a request path.
    if not re.fullmatch(r"[a-f0-9]{64}", track["asset_sha"]):
        raise ValueError("Invalid audio fingerprint")
    result = directory / (track["asset_sha"] + ".opus")
    before = signature(path)
    with PREVIEW_LOCK:
        directory.mkdir(parents=True, exist_ok=True)
        now = time.time()
        files = []
        for item in directory.parent.glob("*/*.opus"):
            if item.is_symlink() or item.parent.is_symlink() or not item.is_file():
                continue
            try:
                stat = item.stat()
                if item != result and now - stat.st_mtime > PREVIEW_TTL:
                    item.unlink()
                else:
                    files.append((stat.st_mtime, stat.st_size, item))
            except FileNotFoundError:
                pass
        total = sum(size for _, size, _ in files)
        # Keep recently served previews; never delete the requested file.
        for modified, size, item in sorted(files):
            if total <= PREVIEW_MAX_BYTES:
                break
            if item != result and now - modified > 60:
                item.unlink(missing_ok=True)
                total -= size
        if result.is_symlink():
            raise ValueError("Invalid audio preview path")
        if not result.is_file():
            fd, tmp = tempfile.mkstemp(prefix=".preview-", suffix=".tmp", dir=directory)
            os.close(fd)
            try:
                run = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(path),
                    "-map", "0:a:0", "-map_metadata", "-1", "-map_metadata:s:a:0", "-1",
                    "-map_chapters", "-1", "-c:a", "copy", "-f", "opus", tmp],
                    capture_output=True, timeout=180)
                if run.returncode or signature(path) != before:
                    raise ValueError("Could not prepare preview; reopen the audio editor")
                os.replace(tmp, result)
            finally:
                Path(tmp).unlink(missing_ok=True)
        if signature(path) != before:
            raise ValueError("Audio changed while preparing preview")
        os.utime(result, None)
    return result


def install_audio_editor_routes(app, store):
    @app.get("/api/audio-editor/tracks")
    def tracks(user_id: str, q: str = Query("", max_length=200),
               page: int = Query(1, ge=1, le=100000)):
        store.require_user(user_id)
        where = "t.user_id=? AND t.health='AVAILABLE' AND a.state='CURRENT' AND t.file_path=a.path"
        args = [user_id]
        if q.strip():
            predicate, values = track_search_clause(q)
            where += " AND " + predicate
            args.extend(values)
        base = " FROM tracks t JOIN assets a ON a.id=t.current_asset_id WHERE " + where
        count = store.one("SELECT COUNT(*) AS n" + base, args)["n"]
        pages = max(1, math.ceil(count / 50))
        page = min(page, pages)
        rows = store.rows("SELECT t.id,COALESCE(t.matched_title,t.title) AS title,t.operation_state"
                          + base + " ORDER BY title COLLATE NOCASE,t.id LIMIT 50 OFFSET ?", [*args, (page-1)*50])
        return {"items": rows, "page": page, "pages": pages, "total": count}

    @app.get("/api/audio-editor/tracks/{track_id}")
    def detail(track_id: str, user_id: str):
        return JSONResponse(context(store, track_id, user_id), headers={"Cache-Control": "no-store"})

    @app.get("/api/audio-editor/tracks/{track_id}/waveform")
    def get_waveform(track_id: str, user_id: str, revision: str):
        track, path = reviewed_track(store, track_id, user_id, revision)
        if not WAVE_LOCK.acquire(blocking=False):
            raise HTTPException(503, "Waveform readers are busy; retry in a moment")
        try:
            before = signature(path)
            length = duration_ms(path)
            result = waveform(path, length)
            if signature(path) != before:
                raise ValueError("Audio changed during waveform generation; reopen the editor")
            reviewed_track(store, track_id, user_id, revision)
            return JSONResponse({"duration_ms": length, **result}, headers={"Cache-Control": "no-store"})
        finally:
            WAVE_LOCK.release()

    @app.get("/api/audio-editor/tracks/{track_id}/preview")
    def preview(track_id: str, user_id: str, revision: str):
        track, path = reviewed_track(store, track_id, user_id, revision)
        cached = preview_file(store, track, path)
        reviewed_track(store, track_id, user_id, revision)
        return FileResponse(cached, media_type="audio/ogg",
                            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/api/audio-editor/tracks/{track_id}/cut")
    def cut(track_id: str, data: Cut):
        return queue(store, track_id, data.user_id, data.revision,
                     start_ms=data.start_ms, end_ms=data.end_ms)

    @app.post("/api/audio-editor/tracks/{track_id}/undo")
    def undo(track_id: str, data: Selection):
        return queue(store, track_id, data.user_id, data.revision, undo=True)
