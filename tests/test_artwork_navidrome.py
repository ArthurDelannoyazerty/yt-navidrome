"""Actual Navidrome scanner and pinned Beets after bulk embedded-cover repair."""
import asyncio
import os
import uuid

import pytest
from mutagen.oggopus import OggOpus

from artwork import embedded
from artwork_jobs import queue
from common import sha256_file
from pipeline import Pipeline
from test_artwork import picture, packets, token
from test_catalogue_album import add_audio_track
from test_navidrome_integration import NavidromeFixture

pytestmark = pytest.mark.skipif(not os.environ.get("NAVIDROME_BINARY"), reason="Real Navidrome binary required")


def test_bulk_embedded_covers_preserve_two_distinct_album_and_song_ids(db, environment, monkeypatch, tmp_path):
    entries = []
    images = {}
    for color in [(180, 20, 20), (20, 180, 20)]:
        tid, path, _ = add_audio_track(db, environment, str(uuid.uuid4()))
        release = str(uuid.uuid4())
        tags = OggOpus(path)
        tags["musicbrainz_albumid"] = [release]
        tags["album"] = ["Album " + release]
        tags["albumartist"] = ["Artist " + release]
        tags.save()
        stat = path.stat()
        track = db.owned("tracks", tid, "admin")
        db.update("tracks", tid, release_id=release)
        db.update("assets", track["current_asset_id"], sha256=sha256_file(path),
                  size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
        entries.append((tid, path, packets(path)))
        images[release] = picture(color=color)
    navidrome = NavidromeFixture(tmp_path / "navidrome", environment[1] / "admin")
    initial = navidrome.scan(full=True)
    assert len(initial) == 2 and len({row["album_id"] for row in initial.values()}) == 2
    monkeypatch.setattr("artwork_bulk.fetch_cover", lambda session, release: images[release])
    for tid, path, _ in entries:
        track = db.owned("tracks", tid, "admin")
        queue(db, tid, "admin", token(db, track), repair_shared=True)
    pipeline = Pipeline(db)
    for _ in entries:
        job = db.claim()
        asyncio.run(pipeline.process_track(job))
        db.finish_job(job["id"])
    current = navidrome.scan()
    assert len(current) == 2
    for tid, path, before in entries:
        name = "audio/" + tid + ".opus"
        assert current[name]["id"] == initial[name]["id"]
        assert current[name]["album_id"] == initial[name]["album_id"]
        assert not current[name]["missing"]
        assert packets(path) == before and embedded(path)
        assert db.current_asset(tid)["sha256"] == sha256_file(path)
        assert db.owned("tracks", tid, "admin")["beets_id"] is not None
    assert embedded(entries[0][1]) != embedded(entries[1][1])
    assert not list((environment[1] / "admin" / "audio").glob("cover.*"))
