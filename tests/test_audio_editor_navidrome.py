"""Real Navidrome scanner and Beets synchronization for an actual audio cut."""
import asyncio
import json
import os
import sqlite3

import pytest
from mutagen.oggopus import OggOpus

from audio_editor import get_track, queue, revision
from common import sha256_file
from pipeline import Pipeline
from test_artwork import packets
from test_audio_editor import editable_audio
from test_navidrome_integration import NavidromeFixture

pytestmark=pytest.mark.skipif(not os.environ.get("NAVIDROME_BINARY"),reason="Real Navidrome binary required")


def test_real_cut_keeps_navidrome_identity_and_updates_duration(db,environment,editable_audio,tmp_path):
    tid,path=editable_audio
    nav=NavidromeFixture(tmp_path/"navidrome",environment[1]/"admin")
    name="audio/"+tid+".opus"
    initial=nav.scan(full=True)
    before=packets(path)
    original_picture=OggOpus(path)["metadata_block_picture"]
    pipeline=Pipeline(db)
    track=get_track(db,tid,"admin")
    queue(db,tid,"admin",revision(track),start_ms=1000,end_ms=2000)
    job=db.claim()
    asyncio.run(pipeline.process_track(job))
    db.finish_job(job["id"])
    current=nav.scan()
    assert set(initial)==set(current)=={name}
    for key in ("id","album_id","mbz_recording_id","mbz_album_id"):
        assert current[name][key]==initial[name][key]
    assert not current[name]["missing"]
    with sqlite3.connect(nav.database) as con:
        duration=con.execute("SELECT duration FROM media_file WHERE id=?",(current[name]["id"],)).fetchone()[0]
    assert duration==pytest.approx(4,abs=.1)
    assert packets(path)!=before and OggOpus(path)["metadata_block_picture"]==original_picture
    assert db.current_asset(tid)["sha256"]==sha256_file(path)
    assert db.owned("tracks",tid,"admin")["beets_id"] is not None
    assert OggOpus(path).get("ingestor_loudness_policy")
    queue(db,tid,"admin",revision(get_track(db,tid,"admin")),undo=True)
    job=db.claim();asyncio.run(pipeline.process_track(job));db.finish_job(job["id"])
    restored=nav.scan()
    assert restored[name]["id"]==initial[name]["id"] and restored[name]["album_id"]==initial[name]["album_id"]
    assert not restored[name]["missing"] and packets(path)==before
    with sqlite3.connect(nav.database) as con:
        duration=con.execute("SELECT duration FROM media_file WHERE id=?",(restored[name]["id"],)).fetchone()[0]
    assert duration==pytest.approx(5,abs=.1)
