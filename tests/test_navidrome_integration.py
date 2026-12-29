"""Opt-in regression against an actual Navidrome executable, without live music.

Run with NAVIDROME_BINARY=/absolute/path/to/navidrome pytest -q
tests/test_navidrome_integration.py. The executable is supplied by the caller;
this test never downloads software or opens an existing Navidrome database.
Only remote metadata responses are fixtures: publication, approval, beets,
album application/undo, Opus files, and Navidrome scans are real.
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid

import pytest


pytestmark = pytest.mark.skipif(
    not os.environ.get("NAVIDROME_BINARY"),
    reason="Set NAVIDROME_BINARY to run the real Navidrome continuity test",
)

ROOT = Path(__file__).resolve().parents[1]


class NavidromeFixture:
    def __init__(self, root, music):
        supplied = os.environ["NAVIDROME_BINARY"]
        binary = shutil.which(supplied) or supplied
        self.binary = str(Path(binary).resolve())
        assert Path(self.binary).is_file(), "NAVIDROME_BINARY must be an executable file"
        self.root = root
        self.data = root / "data"
        self.data.mkdir(parents=True)
        music.mkdir(parents=True, exist_ok=True)
        self.database = self.data / "navidrome.db"
        self.config = root / "navidrome.toml"
        self.config.write_text(
            'EnableExternalServices = false\n'
            'EnableInsightsCollector = false\n'
            'EnableScheduledDBAnalyze = false\n'
            'UILoginBackgroundURL = "data:,"\n'
            'Plugins.Enabled = false\n'
            'Agents = ""\n'
            'AutoImportPlaylists = false\n'
            'Scanner.Enabled = false\n'
            'Scanner.ScanOnStartup = false\n'
            'Scanner.WatcherWait = "0"\n'
            'Scanner.PurgeMissing = "never"\n',
            encoding="utf-8",
        )
        # A caller's server settings/credentials must never affect the fixture.
        # ExternalServices=false also disables the login-background downloader;
        # disabling Insights alone would still fetch navidrome.org/images/index.yml.
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("ND_")}
        self.args = [self.binary, "--configfile", str(self.config),
                     "--datafolder", str(self.data),
                     "--musicfolder", str(music),
                     "--cachefolder", str(root / "cache"),
                     "--loglevel", "error", "--nobanner"]
        self.version = subprocess.check_output(
            [self.binary, "--version"], env=self.env, text=True, timeout=10,
        ).strip()
        self._initialize()

    def _initialize(self):
        # The scan command expects schema migrations to have run. Start a
        # temporary loopback-only server to initialize this empty fixture DB.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        log_path = self.root / "bootstrap.log"
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [*self.args, "--address", "127.0.0.1", "--port", str(port)],
                env=self.env, cwd=self.root, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    assert process.poll() is None, log_path.read_text()
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.2)
                    try:
                        connection.request("GET", "/ping")
                        response = connection.getresponse()
                        response.read()
                        if response.status == 200:
                            break
                    except (OSError, http.client.HTTPException):
                        pass
                    finally:
                        connection.close()
                    time.sleep(0.05)
                else:
                    pytest.fail("Navidrome fixture did not start: " + log_path.read_text())
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    def scan(self, *, full=False):
        result = subprocess.run(
            [*self.args, "scan", *(["--full"] if full else [])],
            env=self.env, cwd=self.root, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'level=error' not in result.stderr, result.stderr
        with sqlite3.connect(f"file:{self.database}?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT id,pid,path,title,album,album_id,mbz_recording_id,"
                "mbz_album_id,mbz_release_track_id,missing FROM media_file"
            ).fetchall()
        return {row["path"]: dict(row) for row in rows}


# Beets plugin registration and HttpPolicy installation are process-wide. Use
# the production subprocess boundary, replacing only external provider lookups.
OFFLINE_BRIDGE = r'''
import json, sys
from pathlib import Path
from unittest.mock import patch
import beets_bridge

request = json.loads(Path(sys.argv[1]).read_text())
unexpected = []

def no_network(*args, **kwargs):
    unexpected.append("network request")
    raise AssertionError("The Navidrome integration fixture attempted provider traffic")

class FixtureBridge(beets_bridge.Bridge):
    def __init__(self, user, *, local_only=False):
        super().__init__(user, local_only=local_only)
        if local_only:
            return  # Local refreshes do not load provider plugins.
        self.plugins["lyrics"].add_item_lyrics = lambda *a, **k: None
        self.plugins["fetchart"].art_for_album = lambda *a, **k: None

    def canonical_names(self, *args, **kwargs):
        return None

beets_bridge.Bridge = FixtureBridge
with patch("requests.sessions.Session.send", no_network), \
     patch("artwork.Artwork.apply", return_value={}), \
     patch("artwork.Artwork.capture", return_value=None):
    result = beets_bridge.main(request)
assert not unexpected, unexpected
Path(sys.argv[2]).write_text(json.dumps(result))
'''


def test_approval_album_assignment_and_undo_preserve_navidrome_track_ids(
    db, track, environment, monkeypatch, tmp_path, record_testsuite_property,
):
    from mutagen.oggopus import OggOpus
    import album_management
    from album_management import AlbumManager
    from catalogue import Catalogue
    from common import atomic_json
    from pipeline import Pipeline
    from providers import Entry, Snapshot

    monkeypatch.setenv("YT_API_KEY", "")
    monkeypatch.setattr(album_management, "LIBRARY", environment[1])
    navidrome = NavidromeFixture(tmp_path / "navidrome", environment[1] / "admin")
    record_testsuite_property("navidrome_version", navidrome.version)

    # Two provisional downloads let the other recording act as an untouched
    # control after each approval, catching ID churn and accidental extra rows.
    source = db.one("SELECT * FROM sources")
    db.apply_snapshot(source, Snapshot("Continuity fixture", [
        Entry("abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk",
              "Source Artist - First Song", None, "entry-1", 0),
        Entry("bcdefghijkl", "https://www.youtube.com/watch?v=bcdefghijkl",
              "Source Artist - Second Song", None, "entry-2", 1),
    ]))
    db.execute("UPDATE jobs SET state='DONE'")
    tracks = db.rows("SELECT * FROM tracks ORDER BY id")
    assert len(tracks) == 2
    recordings = {row["id"]: str(uuid.uuid5(uuid.NAMESPACE_URL, row["id"])) for row in tracks}
    worker = Pipeline(db)
    downloads = []

    async def download(url, track_id, directory, report):
        downloads.append(track_id)
        candidate = directory / ("temp_" + track_id + ".opus")
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "sine=frequency=440:duration=2", "-c:a", "libopus", str(candidate),
        ], check=True, capture_output=True, timeout=20)
        raw = OggOpus(candidate)
        raw["title"] = ["Source song " + track_id]
        raw["artist"] = ["Source Artist"]
        raw.save()
        receipt = {"source_url": url, "downloader_name": "fixture", "downloader_version": "1"}
        atomic_json(directory / "download-complete.json", receipt)
        return candidate, receipt

    async def bridge_request(job, directory, name, request, timeout=1800):
        if name == "identify":
            tid = request["track"]["id"]
            return {"automatic": True, "recommendation": "strong", "choices": [{
                "mbid": recordings[tid], "title": "Approved song " + tid,
                "artist": "Confirmed Artist", "similarity": 99,
                "tags": {"title": "Approved song " + tid, "artist": "Confirmed Artist",
                         "mb_trackid": recordings[tid]},
            }]}
        request_path, result_path = directory / f"{name}-request.json", directory / f"{name}-result.json"
        atomic_json(request_path, request)
        child_env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        result = subprocess.run(
            [sys.executable, "-c", OFFLINE_BRIDGE, str(request_path), str(result_path)],
            env=child_env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result_path.read_text())

    monkeypatch.setattr(worker.downloader, "download", download)
    monkeypatch.setattr(worker, "bridge_request", bridge_request)

    def run_job():
        job = db.claim()
        assert job is not None
        if job["kind"] == "track":
            asyncio.run(worker.process_track(job))
        else:
            assert job["kind"] == "album"
            asyncio.run(album_management.process(worker, job))
        db.finish_job(job["id"])

    for row in tracks:
        db.queue_track(row["id"], "admin", {"mode": "ingest"})
        run_job()
        assert db.owned("tracks", row["id"], "admin")["operation_state"] == "NEEDS_APPROVAL"

    initial = navidrome.scan(full=True)
    paths = {"audio/" + row["id"] + ".opus" for row in tracks}
    assert set(initial) == paths
    assert {row["album"] for row in initial.values()} == {"Waiting for approval"}
    original_ids = {path: row["id"] for path, row in initial.items()}

    def assert_continuity(*, full=False):
        observed = navidrome.scan(full=full)
        assert {path: row["id"] for path, row in observed.items()} == original_ids
        assert not any(row["missing"] for row in observed.values())
        assert {path.relative_to(environment[1] / "admin").as_posix()
                for path in (environment[1] / "admin" / "audio").glob("*.opus")} == paths
        return observed

    for row in tracks:
        db.queue_track(row["id"], "admin", {"mode": "approve", "index": 0})
        run_job()
        observed = assert_continuity()
        path = "audio/" + row["id"] + ".opus"
        assert observed[path]["mbz_recording_id"] == recordings[row["id"]]
        assert observed[path]["pid"] != initial[path]["pid"], "PID must be distinct from stable row ID"

    # A subsequent manual title correction uses the same approval publication
    # path and must also preserve every other registered recording's ID.
    db.queue_track(tracks[0]["id"], "admin", {
        "mode": "retag", "overrides": {"title": "Corrected title"},
    })
    run_job()
    assert_continuity(full=True)
    assert len(downloads) == 2, "Approval and retagging must reuse the downloaded audio"

    catalogue = Catalogue(db)
    catalogue.init()
    albums = AlbumManager(db, catalogue)
    albums.init()
    worker.album_manager = albums
    releases = [str(uuid.uuid4()), str(uuid.uuid4())]
    with catalogue.db() as con:
        for release_id, title in zip(releases, ["Chapter one", "Selected edition"]):
            catalogue.ingest(con, "release", {
                "id": release_id, "title": title, "status": "Official", "date": "2020-01-01",
                "artist-credit": [{"artist": {"id": str(uuid.uuid4()), "name": "Confirmed Artist"}}],
                "release-group": {"id": str(uuid.uuid4()), "title": title},
            })
            catalogue._store_release_tracks(con, {"id": release_id, "media": [{
                "position": 1, "tracks": [{
                    "id": str(uuid.uuid4()), "position": position, "title": row["title"],
                    "recording": {"id": recordings[row["id"]], "title": row["title"]},
                } for position, row in enumerate(tracks, 1)],
            }]})

    previous_album_ids = {path: row["album_id"] for path, row in assert_continuity().items()}
    for release_id in releases:
        preview = albums.preview("admin", release_id, track_ids=[row["id"] for row in tracks])
        assert preview["can_apply"] == len(tracks)
        queued = albums.apply("admin", preview["preview_token"])
        for _ in tracks:
            run_job()
            assert_continuity()
        assigned = assert_continuity(full=True)
        assert {row["mbz_album_id"] for row in assigned.values()} == {release_id}
        assert all(row["album_id"] != previous_album_ids[path] for path, row in assigned.items())
        previous_album_ids = {path: row["album_id"] for path, row in assigned.items()}

    changes = db.rows("SELECT id FROM album_changes WHERE group_id=?", (queued["group_id"],))
    for change in changes:
        albums.undo("admin", change["id"])
        run_job()
        # Undo restores byte-identical tags with a fresh publication mtime,
        # so an ordinary quick scan must notice the old album immediately.
        restored = assert_continuity()
        path = "audio/" + db.one("SELECT track_id FROM album_changes WHERE id=?", (change["id"],))["track_id"] + ".opus"
        assert restored[path]["mbz_album_id"] == releases[0]
    assert {row["mbz_album_id"] for row in restored.values()} == {releases[0]}
    assert len(downloads) == 2
