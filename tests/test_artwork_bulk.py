"""Bulk preparation and no-op publication regressions, entirely offline."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time
import uuid

import pytest
import requests

from artwork import Artwork, RELEASE_COVER, embedded
from artwork_bulk import RepairPreparation, fetch_cover, prepare_job
from artwork_jobs import queue
from common import sha256_file
from pipeline import Pipeline
from test_artwork import audio, picture, token
from test_catalogue_album import add_audio_track


def set_release(db, track, release):
    db.update("tracks", track["id"], release_id=release)
    return db.owned("tracks", track["id"], track["user_id"])


def update_asset(db, track, path):
    stat = path.stat()
    db.update("assets", track["current_asset_id"], sha256=sha256_file(path),
              size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)


@pytest.mark.parametrize("available", [True, False])
def test_bulk_no_op_does_not_copy_hash_save_or_refresh(db, audio, monkeypatch, available):
    track, _, path = audio
    track = set_release(db, track, str(uuid.uuid4()))
    service = Artwork(db)
    if available:
        cover = service.release_candidate(track, lambda _: picture())
    else:
        cover = service.cache(track, picture(), "coverart", "Legacy", release=track["release_id"])
    applied = service.apply(track, path, selection=cover["id"])
    with db.db() as con:
        service.record(con, track, {**applied, "mode": "auto"})
    update_asset(db, track, path)
    before, fingerprint, preference = path.read_bytes(), db.current_asset(track["id"]), service.preference(track)
    stat = path.stat()
    def forbidden(*args, **kwargs):
        pytest.fail("No-op repair must not copy, hash, save or initialize Beets")
    monkeypatch.setattr("artwork_jobs.stage_repair", forbidden)
    monkeypatch.setattr("artwork_jobs.atomic_copy", forbidden)
    monkeypatch.setattr("artwork_jobs.sha256_file", forbidden)
    monkeypatch.setattr("artwork_bulk.sha256_file", forbidden)
    monkeypatch.setattr("artwork_bulk.fetch_cover", forbidden if available else lambda *a: None)
    pipeline = Pipeline(db)
    monkeypatch.setattr(pipeline, "bridge", forbidden)
    queue(db, track["id"], track["user_id"], token(db, track), repair_shared=True)
    job = db.claim()
    asyncio.run(pipeline.process_track(job))
    db.finish_job(job["id"])
    assert path.read_bytes() == before and path.stat().st_mtime_ns == stat.st_mtime_ns
    assert path.stat().st_ino == stat.st_ino
    assert db.current_asset(track["id"]) == fingerprint
    assert service.preference(track) == preference
    result = db.operation_receipt(json.loads(job["payload"])["operation"])["result"]
    assert result["artwork_status"] == ("unchanged" if available else "unresolved")
    assert not list((db.path.parent / "staging").glob("artwork-*"))
    assert not db.rows("SELECT * FROM events WHERE message LIKE 'Per-track artwork updated%'")


def test_same_release_coalesces_downloads_but_distinct_releases_overlap(db, environment):
    service = Artwork(db)
    releases = [str(uuid.uuid4()), str(uuid.uuid4())]
    tracks = []
    for release in releases * 2:
        tid, _, _ = add_audio_track(db, environment, str(uuid.uuid4()))
        tracks.append(set_release(db, db.owned("tracks", tid, "admin"), release))
    entered = threading.Barrier(2)
    lock = threading.Lock()
    calls = []
    def fetch(release):
        with lock:
            calls.append(release)
        entered.wait(timeout=10)
        return picture(color=(180, 20, 20) if release == releases[0] else (20, 180, 20))
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda track: service.release_candidate(track, fetch), tracks))
    assert sorted(calls) == sorted(releases)
    assert results[0]["digest"] == results[2]["digest"] != results[1]["digest"] == results[3]["digest"]
    assert len({c["id"] for c in results}) == 4


def test_preparation_window_groups_releases_and_does_not_block_user_jobs(db, environment):
    releases = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]
    tracks = []
    for release in [releases[0]] * 5 + [releases[1]]:
        tid, _, _ = add_audio_track(db, environment, str(uuid.uuid4()))
        track = set_release(db, db.owned("tracks", tid, "admin"), release)
        queue(db, tid, "admin", token(db, track), repair_shared=True)
        tracks.append(track)
    user_tid, _, _ = add_audio_track(db, environment, str(uuid.uuid4()))
    assert db.enqueue("track", user_tid, "admin", {"mode": "comment"})
    assert db.claim(ready_artwork=[])["target"] == user_tid
    assert db.claim(ready_artwork=[]) is None
    gate = threading.Event()
    entered = []
    lock = threading.Lock()
    def prepare(store, job):
        release = store.owned("tracks", job["target"], "admin")["release_id"]
        with lock:
            entered.append(release)
        assert gate.wait(10)
        return job["target"]
    async def check():
        prep = RepairPreparation(db, readers=2, window=4, prepare=prepare)
        try:
            assert prep.prime() == []
            for _ in range(200):
                if len(entered) == 2:
                    break
                await asyncio.sleep(.01)
            assert sorted(entered) == releases
            assert db.claim(ready_artwork=prep.prime()) is None
            gate.set()
            await asyncio.gather(*prep.tasks.values())
            job = db.claim(ready_artwork=prep.prime())
            assert job["target"] in {t["id"] for t in tracks}
            assert await prep.take(job) == job["target"]
            assert len(prep.tasks) <= 4
        finally:
            gate.set()
            await prep.close()
    asyncio.run(check())


def test_prepared_plan_cannot_overwrite_changed_file(db, audio, monkeypatch):
    track, _, path = audio
    track = set_release(db, track, str(uuid.uuid4()))
    queue(db, track["id"], "admin", token(db, track), repair_shared=True)
    job = db.claim()
    prepared = prepare_job(db, job, fetch=lambda _: picture())
    assert prepared["image"]
    path.write_bytes(b"external edit")
    class Prepared:
        async def take(self, _):
            return prepared
    pipeline = Pipeline(db)
    pipeline.artwork_preparation = Prepared()
    with pytest.raises(ValueError, match="changed while repair was prepared"):
        asyncio.run(pipeline.process_track(job))
    assert path.read_bytes() == b"external edit"


def test_release_front_endpoint_is_bounded_and_exact():
    release = "11111111-1111-4111-8111-111111111111"
    image = picture()
    class Session:
        def __init__(self, replies):
            self.replies = iter(replies)
            self.urls = []
        def get(self, url, **kwargs):
            assert kwargs["allow_redirects"] is False and kwargs["stream"]
            self.urls.append(url)
            status, body, location = next(self.replies)
            response = requests.Response()
            response.status_code = status
            response._content = body
            response._content_consumed = True
            response.url = url
            if location:
                response.headers["Location"] = location
            return response
    archive = "http://archive.org/download/mbid-" + release + "/cover.jpg"
    session = Session([(307, b"", archive), (200, image, None)])
    assert fetch_cover(session, release) == image
    assert session.urls == ["https://coverartarchive.org/release/" + release + "/front-1200",
                            archive.replace("http:", "https:")]
    missing = Session([(404, b"", None)])
    assert fetch_cover(missing, release) is None and len(missing.urls) == 1
    bad = Session([(307, b"", "https://example.com/cover.jpg")])
    with pytest.raises(ValueError, match="untrusted"):
        fetch_cover(bad, release)
    wrong = Session([(307, b"", "https://archive.org/download/mbid-other/cover.jpg")])
    with pytest.raises(ValueError, match="exact MusicBrainz release"):
        fetch_cover(wrong, release)
    fallback = Session([(307, b"", archive), (404, b"", None),
                        (307, b"", archive), (200, image, None)])
    assert fetch_cover(fallback, release) == image and fallback.urls[2].endswith("/front")
