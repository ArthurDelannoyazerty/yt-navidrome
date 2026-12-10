"""Name approvals retain real Navidrome song IDs through quick rescans."""
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from mutagen.oggopus import OggOpus

from audio_analysis_engine import audio_hash
from common import atomic_json, sha256_file
from pipeline import Pipeline
from test_catalogue_album import add_audio_track
from test_language_review_publish import queue_member
from test_navidrome_integration import NavidromeFixture, OFFLINE_BRIDGE


pytestmark = pytest.mark.skipif(not os.environ.get('NAVIDROME_BINARY'),
                              reason='Real Navidrome binary required')
ROOT = Path(__file__).resolve().parents[1]


def test_each_field_approval_preserves_navidrome_id_and_syncs_beets(
        db, environment, monkeypatch, tmp_path):
    tid, path, _ = add_audio_track(db, environment)
    navidrome = NavidromeFixture(tmp_path / 'navidrome', environment[1] / 'admin')
    entry_path = 'audio/' + tid + '.opus'
    initial = navidrome.scan(full=True)[entry_path]
    packets = audio_hash(path)
    pipeline = Pipeline(db)

    async def offline_bridge(job, directory, name, request, timeout=1800):
        assert name == request['mode'] == 'refresh'
        request_path, result_path = directory / 'request.json', directory / 'result.json'
        atomic_json(request_path, request)
        result = subprocess.run(
            [sys.executable, '-c', OFFLINE_BRIDGE, str(request_path), str(result_path)],
            env={**os.environ, 'PYTHONPATH': str(ROOT / 'src')},
            capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result_path.read_text())

    monkeypatch.setattr(pipeline, 'bridge_request', offline_bridge)
    expected_title, expected_album = 'Track', 'Old album'
    for field, before, after in (
            ('ARTIST', 'Artist', 'Translated artist'),
            ('ALBUM', 'Old album', 'Translated album'),
            ('TITLE', 'Track', 'Translated title')):
        job, payload = queue_member(db, tid, {field: {'before': [before], 'after': [after]}})
        asyncio.run(pipeline.process_track(job))
        db.finish_job(job['id'])
        if field == 'TITLE':
            expected_title = after
        if field == 'ALBUM':
            expected_album = after
        scanned = navidrome.scan()
        assert len(scanned) == 1
        current = scanned[entry_path]
        assert current['id'] == initial['id']
        # Navidrome's metadata-derived move-recognition PID may change;
        # the persistent song row ID used by ratings and playlists must not.
        assert current['mbz_recording_id'] == initial['mbz_recording_id']
        assert current['mbz_album_id'] == initial['mbz_album_id']
        assert current['title'] == expected_title
        assert current['album'] == expected_album
        assert not current['missing']
        assert OggOpus(path)[field] == [after]
        assert audio_hash(path) == packets
        assert db.current_asset(tid)['sha256'] == sha256_file(path)
        assert db.operation_receipt(payload['operation'])['finalized_at']

    beets_id = db.one('SELECT beets_id FROM tracks WHERE id=?', (tid,))['beets_id']
    assert beets_id is not None
    with sqlite3.connect(environment[0] / 'beets' / 'admin' / 'library.db') as con:
        values = con.execute('SELECT title,artist,album FROM items WHERE id=?', (beets_id,)).fetchone()
    assert values == ('Translated title', 'Translated artist', 'Translated album')
    with sqlite3.connect(navidrome.database) as con:
        artist = con.execute('SELECT artist FROM media_file WHERE id=?', (initial['id'],)).fetchone()[0]
    assert artist == 'Translated artist'
