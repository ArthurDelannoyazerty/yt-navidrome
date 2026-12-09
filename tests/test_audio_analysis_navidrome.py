"""Real Navidrome scan and Beets synchronization after automatic enrichment."""
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from mutagen.oggopus import OggOpus

from common import atomic_json, sha256_file
from pipeline import Pipeline
from test_audio_analysis import manager, run_analysis
from test_catalogue_album import add_audio_track
from test_navidrome_integration import NavidromeFixture, OFFLINE_BRIDGE

pytestmark = pytest.mark.skipif(not os.environ.get('NAVIDROME_BINARY'),reason='Real Navidrome binary required')
ROOT = Path(__file__).resolve().parents[1]


def test_automatic_tags_keep_navidrome_id_and_import_custom_scores(db,environment,monkeypatch,tmp_path):
    value,_ = manager(db,monkeypatch)
    tid,path,before = add_audio_track(db,environment)
    navidrome = NavidromeFixture(tmp_path/'navidrome',environment[1]/'admin')
    with navidrome.config.open('a') as handle:
        handle.write('\n'+(ROOT/'docs/audio-analysis-navidrome.toml').read_text())
    initial = navidrome.scan(full=True)
    entry_path = 'audio/'+tid+'.opus'
    original_id = initial[entry_path]['id']
    packets = asyncio.run(value.audio_hash(path))
    run_analysis(value)
    assert value.enqueue_publication()
    pipeline = Pipeline(db)

    async def offline_bridge(job,directory,name,request,timeout=1800):
        request_path,result_path = directory/'request.json',directory/'result.json'
        atomic_json(request_path,request)
        result = subprocess.run([sys.executable,'-c',OFFLINE_BRIDGE,str(request_path),str(result_path)],
            env={**os.environ,'PYTHONPATH':str(ROOT/'src')},capture_output=True,text=True,timeout=60)
        assert result.returncode == 0,result.stdout+result.stderr
        return json.loads(result_path.read_text())

    monkeypatch.setattr(pipeline,'bridge_request',offline_bridge)
    job = db.claim()
    asyncio.run(pipeline.process_track(job))
    db.finish_job(job['id'])
    current = navidrome.scan()
    assert len(current) == 1 and current[entry_path]['id'] == original_id
    assert not current[entry_path]['missing']
    assert asyncio.run(value.audio_hash(path)) == packets
    assert sha256_file(path) != before
    assert db.current_asset(tid)['sha256'] == sha256_file(path)
    assert db.one('SELECT beets_id FROM tracks WHERE id=?',(tid,))['beets_id'] is not None
    with sqlite3.connect(navidrome.database) as con:
        con.row_factory = sqlite3.Row
        row = con.execute('SELECT bpm,tags FROM media_file WHERE id=?',(original_id,)).fetchone()
    assert row['bpm'] == 120
    tags = {name:[item['value'] for item in values] for name,values in json.loads(row['tags']).items()}
    assert tags['key'] == ['Cm']
    assert 'Video Game Soundtrack' in tags['genre']
    assert tags['mood'] == ['happy']
    assert float(tags['energy'][0]) == pytest.approx(0.7)
    assert float(tags['danceability'][0]) == pytest.approx(0.6)
    assert float(tags['instrumentalness'][0]) == pytest.approx(0.9)
    assert tags['soundtrackcontext'] == ['video-game']
    assert OggOpus(path)['musicbrainz_trackid']
