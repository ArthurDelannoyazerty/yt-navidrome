"""Automatic enrichment's durable queue, stale-write guards and user isolation."""
import asyncio
import json
import time
import threading

import pytest
from fastapi.testclient import TestClient
from mutagen.oggopus import OggOpus

from audio_analysis import AudioAnalysis, revision, validate_analysis
from common import sha256_file
from pipeline import Pipeline
from test_catalogue_album import add_audio_track, setup_catalogue, RECORDING_1, RECORDING_2, RELEASE_B


FEATURES = {'bpm':120.0,'bpm_confidence':3.0,'key':'C minor','key_confidence':0.8,
            'energy':0.7,'danceability':0.6,'instrumental':0.9,'moods':['happy'],
            'genres':['electronic'],'provenance':{'model':'fixture'}}


def manager(db,monkeypatch):
    catalogue,_ = setup_catalogue(db)
    value = AudioAnalysis(db,catalogue)
    calls = []

    async def command(mode,directory,**kwargs):
        calls.append(mode)
        return {'ok':True,'analysis':dict(FEATURES)}

    def metadata(track,**kwargs):
        return {'genres':['electronic','Video Game Soundtrack'],'contexts':['video-game'],
                'metadata_status':'complete','provenance':{'genres':[],'contexts':[]}}

    monkeypatch.setattr(value,'command',command)
    monkeypatch.setattr(value.metadata,'enrich',metadata)
    return value,calls


def run_analysis(value):
    value.seed()
    queued = value.candidate()
    assert queued
    asyncio.run(value.analyze_one(queued))
    return queued


def publish(value,monkeypatch,*,bridge=None):
    assert value.enqueue_publication()
    pipeline = Pipeline(value.store)
    async def refresh(*args,**kwargs):
        return {'beets_id':None}
    monkeypatch.setattr(pipeline,'bridge',bridge or refresh)
    job = value.store.claim()
    assert json.loads(job['payload'])['mode'] == 'audio_analysis'
    asyncio.run(pipeline.process_track(job))
    value.store.finish_job(job['id'])
    return pipeline,job


def test_backfill_skips_unapproved_missing_busy_and_is_idempotent(db,environment,monkeypatch):
    value,_ = manager(db,monkeypatch)
    approved,_,_ = add_audio_track(db,environment,RECORDING_1)
    temporary,_,_ = add_audio_track(db,environment,RECORDING_2)
    db.update('tracks',temporary,temporary_candidate_sha256='candidate',operation_state='NEEDS_APPROVAL')
    guest,_,_ = add_audio_track(db,environment,RECORDING_2,user='guest')
    db.update('tracks',guest,health='MISSING')
    value.seed()
    value.seed()
    assert [r['track_id'] for r in db.rows('SELECT * FROM audio_analysis_tracks')] == [approved]
    assert value.page('admin')['counts']['eligible'] == 1
    assert value.page('guest')['total'] == 0


def test_packet_cache_survives_retag_and_album_reassignment(db,environment,monkeypatch):
    value,calls = manager(db,monkeypatch)
    tid,path,_ = add_audio_track(db,environment)
    run_analysis(value)
    initial = db.one('SELECT * FROM audio_analysis_tracks WHERE track_id=?',(tid,))
    assert initial['state'] == 'analyzed'
    audio = OggOpus(path)
    audio['album'] = ['New album']
    audio['title'] = ['Same audio, newer metadata']
    audio.save()
    db.update('assets',db.current_asset(tid)['id'],sha256=sha256_file(path))
    db.update('tracks',tid,release_id=RELEASE_B)
    run_analysis(value)
    assert calls == ['analyze']
    assert db.one('SELECT audio_hash FROM audio_analysis_tracks WHERE track_id=?',(tid,))['audio_hash'] == initial['audio_hash']


def test_identity_change_during_inference_cannot_publish_stale_result(db,environment,monkeypatch):
    value,_ = manager(db,monkeypatch)
    tid,path,before = add_audio_track(db,environment)
    async def changing(mode,*args,**kwargs):
        db.update('tracks',tid,release_id=RELEASE_B)
        return {'ok':True,'analysis':FEATURES}
    monkeypatch.setattr(value,'command',changing)
    run_analysis(value)
    assert not value.enqueue_publication()
    assert sha256_file(path) == before
    assert db.one('SELECT state FROM audio_analysis_tracks WHERE track_id=?',(tid,))['state'] == 'queued'


def test_publication_changes_only_managed_tags_and_keeps_audio(db,environment,monkeypatch):
    value,calls = manager(db,monkeypatch)
    tid,path,_ = add_audio_track(db,environment)
    tags = OggOpus(path)
    tags['rating'] = ['4']
    tags['comment'] = ['Discovery date retained']
    tags['r128_track_gain'] = ['-42']
    tags.save()
    db.update('assets',db.current_asset(tid)['id'],sha256=sha256_file(path))
    before_packets = asyncio.run(value.audio_hash(path))
    run_analysis(value)
    publish(value,monkeypatch)
    tags = OggOpus(path)
    assert tags['bpm'] == ['120']
    assert tags['initialkey'] == ['Cm']
    assert tags['rating'] == ['4']
    assert tags['comment'] == ['Discovery date retained']
    assert tags['r128_track_gain'] == ['-42']
    assert tags['album'] == ['Old album']
    assert asyncio.run(value.audio_hash(path)) == before_packets
    row = db.one('SELECT * FROM audio_analysis_tracks WHERE track_id=?',(tid,))
    assert row['state'] == 'complete'
    assert row['source_sha'] == db.current_asset(tid)['sha256'] == sha256_file(path)
    value.seed()
    assert value.candidate() is None
    assert calls == ['analyze']


def test_user_jobs_take_priority_over_tag_publication(db,environment,monkeypatch):
    value,_ = manager(db,monkeypatch)
    add_audio_track(db,environment)
    run_analysis(value)
    assert value.enqueue_publication()
    assert not value.enqueue_publication()
    db.enqueue('integrity','admin','admin')
    assert db.claim()['kind'] == 'integrity'


def test_busy_pipeline_does_not_reserve_tracks_for_background_publication(db,environment,monkeypatch):
    value,_ = manager(db,monkeypatch)
    tid,_,_ = add_audio_track(db,environment)
    run_analysis(value)
    db.enqueue('integrity','admin','admin')
    assert not value.enqueue_publication()
    assert db.one('SELECT operation_state FROM tracks WHERE id=?',(tid,))['operation_state'] == 'IDLE'


def test_cancelled_publication_stays_blocked_without_resuming_stopped_track(db,environment,monkeypatch):
    value,_ = manager(db,monkeypatch)
    tid,_,_ = add_audio_track(db,environment)
    run_analysis(value)
    assert value.enqueue_publication()
    db.execute("UPDATE jobs SET state='CANCELLED',cancel_requested=1 WHERE target=?",(tid,))
    db.update('tracks',tid,operation_state='STOPPED')
    value.seed()
    assert db.one('SELECT state FROM audio_analysis_tracks WHERE track_id=?',(tid,))['state'] == 'blocked'
    assert value.candidate() is None
    assert db.one('SELECT operation_state FROM tracks WHERE id=?',(tid,))['operation_state'] == 'STOPPED'


def test_external_edits_between_analysis_and_publication_are_not_overwritten(db,environment,monkeypatch):
    value,_ = manager(db,monkeypatch)
    tid,path,_ = add_audio_track(db,environment)
    run_analysis(value)
    tags = OggOpus(path)
    tags['title'] = ['External edit']
    tags.save()
    edited = sha256_file(path)
    publish(value,monkeypatch)
    assert sha256_file(path) == edited
    assert db.one('SELECT operation_state FROM tracks WHERE id=?',(tid,))['operation_state'] == 'IDLE'
    assert db.one('SELECT state FROM audio_analysis_tracks WHERE track_id=?',(tid,))['state'] == 'failed'


def test_interrupted_publication_finishes_without_reanalysis(db,environment,monkeypatch):
    from runtime import DeferredOperation
    value,calls = manager(db,monkeypatch)
    tid,path,_ = add_audio_track(db,environment)
    run_analysis(value)
    assert value.enqueue_publication()
    pipeline = Pipeline(db)
    job = db.claim()
    async def interrupted(*args,**kwargs):
        raise RuntimeError('Interrupted Beets synchronization')
    monkeypatch.setattr(pipeline,'bridge',interrupted)
    with pytest.raises(DeferredOperation):
        asyncio.run(pipeline.process_track(job))
    published = sha256_file(path)
    assert db.current_asset(tid)['sha256'] == published
    async def recovered(*args,**kwargs):
        return {'beets_id':None}
    monkeypatch.setattr(pipeline,'bridge',recovered)
    asyncio.run(pipeline.process_track(job))
    db.finish_job(job['id'])
    assert sha256_file(path) == published
    assert calls == ['analyze']
    assert db.one('SELECT state FROM audio_analysis_tracks WHERE track_id=?',(tid,))['state'] == 'complete'


def test_error_after_atomic_rename_resumes_the_publication_journal(db,environment,monkeypatch):
    import audio_analysis_publish
    from runtime import DeferredOperation
    value,calls = manager(db,monkeypatch)
    tid,path,before = add_audio_track(db,environment)
    run_analysis(value)
    assert value.enqueue_publication()
    pipeline,job = Pipeline(db),db.claim()
    original = audio_analysis_publish.atomic_copy
    def renamed_then_error(source,destination):
        original(source,destination)
        raise OSError('directory fsync failed after rename')
    monkeypatch.setattr(audio_analysis_publish,'atomic_copy',renamed_then_error)
    with pytest.raises(DeferredOperation):
        asyncio.run(pipeline.process_track(job))
    assert sha256_file(path) != before
    assert db.one('SELECT state FROM audio_analysis_tracks WHERE track_id=?',(tid,))['state'] == 'publishing'
    async def refreshed(*args,**kwargs):
        return {'beets_id':None}
    monkeypatch.setattr(pipeline,'bridge',refreshed)
    asyncio.run(pipeline.process_track(job))
    assert db.current_asset(tid)['sha256'] == sha256_file(path)
    assert db.one('SELECT state FROM audio_analysis_tracks WHERE track_id=?',(tid,))['state'] == 'complete'
    assert calls == ['analyze']


def test_pre_rename_failure_releases_track_and_other_publications(db,environment,monkeypatch):
    import audio_analysis_publish
    value,_ = manager(db,monkeypatch)
    tid,path,before = add_audio_track(db,environment)
    run_analysis(value)
    def unwritable(*args):
        raise PermissionError('Library is read-only')
    monkeypatch.setattr(audio_analysis_publish,'atomic_copy',unwritable)
    publish(value,monkeypatch)
    assert sha256_file(path) == before
    assert db.one('SELECT operation_state FROM tracks WHERE id=?',(tid,))['operation_state'] == 'IDLE'
    assert db.one('SELECT state FROM audio_analysis_tracks WHERE track_id=?',(tid,))['state'] == 'failed'


def test_shutdown_joins_file_writer_before_releasing_instance(db,environment,monkeypatch):
    import audio_analysis_publish
    value,_ = manager(db,monkeypatch)
    tid,path,_ = add_audio_track(db,environment)
    run_analysis(value)
    assert value.enqueue_publication()
    pipeline,job = Pipeline(db),db.claim()
    entered,release = threading.Event(),threading.Event()
    original = audio_analysis_publish.atomic_copy
    def delayed(source,destination):
        entered.set()
        assert release.wait(10)
        original(source,destination)
    monkeypatch.setattr(audio_analysis_publish,'atomic_copy',delayed)
    async def cancel_during_copy():
        task = asyncio.create_task(pipeline.process_track(job))
        try:
            assert await asyncio.to_thread(entered.wait,10)
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done(), 'The instance must stay locked while its file writer is alive'
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(cancel_during_copy())
    async def refreshed(*args,**kwargs):
        return {'beets_id':None}
    monkeypatch.setattr(pipeline,'bridge',refreshed)
    asyncio.run(pipeline.process_track(job))
    assert db.current_asset(tid)['sha256'] == sha256_file(path)


def test_unwritable_work_directory_does_not_leave_analysis_running(db,environment,monkeypatch):
    from pathlib import Path
    value,_ = manager(db,monkeypatch)
    tid,_,_ = add_audio_track(db,environment)
    original = Path.mkdir
    def disk_full(path,*args,**kwargs):
        if path.parent == value.root/'work':
            raise OSError('state disk full')
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'mkdir',disk_full)
    run_analysis(value)
    row = db.one('SELECT state,error FROM audio_analysis_tracks WHERE track_id=?',(tid,))
    assert row['state'] == 'blocked' and 'disk full' in row['error']


def test_metadata_outage_retains_local_features_and_retries_from_audio_cache(db,environment,monkeypatch):
    value,calls = manager(db,monkeypatch)
    tid,path,_ = add_audio_track(db,environment)
    def outage(*args,**kwargs):
        raise RuntimeError('MusicBrainz unavailable')
    monkeypatch.setattr(value.metadata,'enrich',outage)
    run_analysis(value)
    publish(value,monkeypatch)
    row = db.one('SELECT * FROM audio_analysis_tracks WHERE track_id=?',(tid,))
    assert row['metadata_pending'] == 1
    assert json.loads(row['result'])['bpm'] == 120
    db.execute('UPDATE audio_analysis_tracks SET retry_at=0 WHERE track_id=?',(tid,))
    run_analysis(value)
    assert calls == ['analyze']


def test_failed_audio_is_bounded_and_does_not_change_track_health(db,environment,monkeypatch):
    value,_ = manager(db,monkeypatch)
    tid,path,_ = add_audio_track(db,environment)
    path.write_bytes(b'changed externally')
    for _ in range(3):
        run_analysis(value)
        db.execute('UPDATE audio_analysis_tracks SET retry_at=0 WHERE track_id=?',(tid,))
    assert value.candidate() is None
    assert db.one('SELECT state FROM audio_analysis_tracks WHERE track_id=?',(tid,))['state'] == 'failed'
    assert db.one('SELECT operation_state,health FROM tracks WHERE id=?',(tid,)) == {'operation_state':'IDLE','health':'AVAILABLE'}
    assert value.retry('admin',tid)['queued'] == 1


def test_monitoring_is_bounded_read_only_and_user_scoped(db,environment,monkeypatch):
    from main import create_app
    value,_ = manager(db,monkeypatch)
    a,_,_ = add_audio_track(db,environment,RECORDING_1)
    b,_,_ = add_audio_track(db,environment,RECORDING_2)
    guest,_,_ = add_audio_track(db,environment,RECORDING_2,user='guest')
    db.update('tracks',b,matched_title='Find only this song')
    value.seed()
    app = create_app(db,start_workers=False)
    with TestClient(app) as client:
        result = client.get('/api/audio-analysis',params={'user_id':'admin','page_size':1}).json()
        assert result['total'] == 2 and result['pages'] == 2 and len(result['items']) == 1
        result = client.get('/api/audio-analysis',params={'user_id':'admin','page_size':1,'q':'Find only'}).json()
        assert result['total'] == 1 and result['items'][0]['track_id'] == b
        assert result['counts']['eligible'] == 2
        assert client.get('/api/audio-analysis?user_id=admin&page_size=201').status_code == 422
        assert client.post('/api/audio-analysis/retry',json={'user_id':'admin','track_id':guest}).status_code == 404
        assert not db.rows("SELECT 1 FROM jobs WHERE json_extract(payload,'$.mode')='audio_analysis'")
        for route in ('cache','language','audio-analysis'):
            assert client.get('/libraries/admin/catalogue/'+route).status_code == 200


@pytest.mark.parametrize('bad',[{'energy':float('nan')},{'danceability':2},{'bpm':0},
                                {'instrumental':True},{'moods':['x']*65}])
def test_invalid_features_cannot_reach_file_tags(bad):
    with pytest.raises(ValueError):
        validate_analysis({**FEATURES,**bad})


def test_schema_upgrade_preserves_existing_music(db,environment):
    from store import Store, SCHEMA_VERSION
    tid,_,_ = add_audio_track(db,environment)
    db.execute('DROP TABLE audio_analysis_tracks')
    db.execute('DROP TABLE audio_analysis_cache')
    db.execute('PRAGMA user_version=10')
    reopened = Store(db.path)
    reopened.init()
    assert reopened.one('PRAGMA user_version')['user_version'] == SCHEMA_VERSION
    assert reopened.one('SELECT id FROM tracks WHERE id=?',(tid,))
    assert reopened.one('SELECT COUNT(*) AS n FROM audio_analysis_tracks')['n'] == 0


def test_analysis_prepares_managed_runtime_only_when_requested(db, monkeypatch):
    monkeypatch.delenv("AUDIO_ANALYSIS_PYTHON", raising=False)
    value, calls = manager(db, monkeypatch)
    assert value.runtime is not None and not value.runtime.folder.exists()
    installs = []

    async def ensure(verify, report):
        installs.append(value.runtime.python)
        await verify(value.runtime.python)
        return value.runtime.python

    monkeypatch.setattr(value.runtime, "ensure", ensure)
    assert asyncio.run(value.prepare())
    assert asyncio.run(value.prepare())
    assert installs == [value.runtime.python]
    assert calls == ["probe", "prepare"]


def test_prepare_backoff_caps_and_retry_api_resets_it(db, monkeypatch):
    from types import SimpleNamespace
    import audio_analysis
    from main import create_app

    monkeypatch.delenv("AUDIO_ANALYSIS_PYTHON", raising=False)
    app = create_app(db, start_workers=False)
    analysis = app.state.audio_analysis
    now = 0
    attempts = []

    async def fail(verify, report):
        attempts.append(now)
        raise OSError("no space left")

    monkeypatch.setattr(analysis.runtime, "ensure", fail)
    monkeypatch.setattr(audio_analysis, "time", SimpleNamespace(time=lambda: now))
    with TestClient(app) as client:
        for count, delay in enumerate((300, 600, 1800, 3600, 3600), start=1):
            now = analysis.prepare_after
            assert not asyncio.run(analysis.prepare())
            assert analysis.prepare_after == now + delay
            now += delay - 1
            assert not asyncio.run(analysis.prepare())
            assert len(attempts) == count
        assert client.post("/api/audio-analysis/retry", json={"user_id": "admin"}).status_code == 200
        assert analysis.wake.is_set()
        assert not asyncio.run(analysis.prepare())
        assert len(attempts) == 6 and analysis.prepare_after == now + 300


def test_analysis_explicit_interpreter_bypasses_managed_install(db, monkeypatch):
    import sys
    monkeypatch.setenv("AUDIO_ANALYSIS_PYTHON", sys.executable)
    value, calls = manager(db, monkeypatch)
    assert value.runtime is None and value.python == sys.executable
    assert asyncio.run(value.prepare())
    assert calls == ["prepare"]
