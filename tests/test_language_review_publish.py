"""Approved names publish independently and survive interrupted file commits."""
import asyncio
import json
import os
import threading
import uuid

import pytest
from mutagen.oggopus import OggOpus

import language_review_publish as publication
from audio_analysis_engine import audio_hash
from common import sha256_file, utcnow
from pipeline import Pipeline
from runtime import DeferredOperation
from test_catalogue_album import add_audio_track, RELEASE_B


def queue_member(db, tid, fields):
    """Seed the durable approved-member contract without catalogue discovery."""
    track = db.one('SELECT * FROM tracks WHERE id=?', (tid,))
    payload = {'mode': 'language_change', 'operation': uuid.uuid4().hex,
               'change_id': uuid.uuid4().hex, 'member_id': uuid.uuid4().hex,
               'fields': fields, 'asset_id': track['current_asset_id'],
               'mbid': track['mbid'], 'release_id': track['release_id']}
    assert db.enqueue('track', tid, track['user_id'], payload)
    job = db.one('''SELECT * FROM jobs WHERE target=? AND state='PENDING'
                    ORDER BY id DESC LIMIT 1''', (tid,))
    field, change = next(iter(fields.items()))
    kind = 'title' if field == 'TITLE' else 'album' if field == 'ALBUM' else 'artist'
    db.execute('''INSERT INTO language_changes(id,user_id,group_key,kind,before_name,
        after_name,status,revision,track_count,created_at,updated_at)
        VALUES(?,?,?,?,?,?,'processing',?,1,?,?)''',
        (payload['change_id'], track['user_id'], payload['change_id'], kind,
         ', '.join(change['before']), ', '.join(change['after']),
         uuid.uuid4().hex, utcnow(), utcnow()))
    db.execute('''INSERT INTO language_change_members(id,change_id,track_id,user_id,
        fields,asset_id,mbid,release_id,status,job_id,updated_at)
        VALUES(?,?,?,?,?,?,?,?,'processing',?,?)''',
        (payload['member_id'], payload['change_id'], tid, track['user_id'],
         json.dumps(fields), payload['asset_id'], payload['mbid'], payload['release_id'],
         job['id'], utcnow()))
    db.update('tracks', tid, operation_state='QUEUED', operation_kind='LANGUAGE_CHANGE')
    job = db.claim()
    assert job['target'] == tid
    return job, payload


def pipeline_for(db, monkeypatch):
    pipeline = Pipeline(db)
    calls = []

    async def refresh(job, track, directory, mode, **kwargs):
        assert mode == 'refresh'
        assert kwargs['path'] == track['file_path']
        tags = OggOpus(kwargs['path'])
        calls.append(mode)
        return {'beets_id': 17,
                'matched_title': tags.get('ARTIST', [''])[0] + ' - ' + tags['TITLE'][0]}

    monkeypatch.setattr(pipeline, 'bridge', refresh)
    return pipeline, calls


def member(db, payload):
    return db.one('SELECT * FROM language_change_members WHERE id=?', (payload['member_id'],))


def sync_fingerprint(db, tid, path):
    stat = path.stat()
    db.update('assets', db.current_asset(tid)['id'], sha256=sha256_file(path),
              size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)


@pytest.mark.parametrize(('field', 'before', 'after'), [
    ('ARTIST', 'Artist', 'Translated artist'),
    ('TITLE', 'Track', 'Translated title'),
    ('ALBUM', 'Old album', 'Translated album'),
])
def test_approval_changes_only_its_fields_and_keeps_identity(
        db, environment, monkeypatch, field, before, after):
    tid, path, _ = add_audio_track(db, environment)
    tags = OggOpus(path)
    extras = {'ALBUMARTIST': ['Original artist'], 'BPM': ['120'], 'INITIALKEY': ['Cm'],
              'GENRE': ['Video Game Soundtrack'], 'ENERGY': ['0.71'], 'RATING': ['5'],
              'R128_TRACK_GAIN': ['-42'], 'COMMENT': ['Discovery Date: retained'],
              'INGESTOR_LANGUAGE_POLICY': ['older-partial-policy']}
    for key, values in extras.items():
        tags[key] = values
    tags.save()
    os.utime(path, (1_700_000_000, 1_700_000_000))
    sync_fingerprint(db, tid, path)
    before_tags = {key: list(value) for key, value in OggOpus(path).items()}
    packets, original_mtime = audio_hash(path), path.stat().st_mtime_ns
    fields = {field: {'before': [before], 'after': [after]},
              'ORIGINAL' + field: {'before': [], 'after': [before]}}
    job, payload = queue_member(db, tid, fields)
    pipeline, calls = pipeline_for(db, monkeypatch)
    asyncio.run(publication.process(pipeline, job))
    db.finish_job(job['id'])
    after_tags = {key: list(value) for key, value in OggOpus(path).items()}
    expected = {**before_tags, field.lower(): [after], ('ORIGINAL' + field).lower(): [before]}
    assert after_tags == expected
    assert path.stat().st_mtime_ns > original_mtime
    assert audio_hash(path) == packets
    assert db.current_asset(tid)['path'] == str(path)
    assert db.current_asset(tid)['sha256'] == sha256_file(path)
    assert db.one('SELECT beets_id,operation_state FROM tracks WHERE id=?', (tid,)) == {
        'beets_id': 17, 'operation_state': 'IDLE'}
    assert member(db, payload)['status'] == 'applied'
    assert calls == ['refresh']
    receipt = db.operation_receipt(payload['operation'])
    assert receipt['finalized_at'] and receipt['result']['member_id'] == payload['member_id']


def test_multiple_approved_changes_use_latest_file_without_replaying_old_fields(
        db, environment, monkeypatch):
    tid, path, old_sha = add_audio_track(db, environment)
    first, _ = queue_member(db, tid, {'TITLE': {'before': ['Track'], 'after': ['Translated title']}})
    pipeline, calls = pipeline_for(db, monkeypatch)
    asyncio.run(publication.process(pipeline, first))
    db.finish_job(first['id'])
    second, payload = queue_member(db, tid, {'ARTIST': {'before': ['Artist'], 'after': ['Translated artist']}})
    # This stale scan fingerprint is deliberately irrelevant to a different
    # approved field; the current asset fingerprint remains authoritative.
    payload['asset_sha256'] = old_sha
    second['payload'] = json.dumps(payload)
    audio = OggOpus(path)
    audio['BPM'] = ['135']
    audio.save()
    sync_fingerprint(db, tid, path)
    asyncio.run(publication.process(pipeline, second))
    assert OggOpus(path)['TITLE'] == ['Translated title']
    assert OggOpus(path)['ARTIST'] == ['Translated artist']
    assert OggOpus(path)['BPM'] == ['135']
    assert calls == ['refresh', 'refresh']


def test_multivalue_artist_tags_preserve_other_names(db, environment, monkeypatch):
    tid, path, _ = add_audio_track(db, environment)
    audio = OggOpus(path)
    audio['ARTISTS'] = ['Artist', 'Second artist']
    audio['ALBUMARTISTS'] = ['Second artist', 'Artist']
    audio.save()
    sync_fingerprint(db, tid, path)
    fields = {'ARTISTS': {'before': ['Artist', 'Second artist'],
                          'after': ['Translated artist', 'Second artist']},
              'ALBUMARTISTS': {'before': ['Second artist', 'Artist'],
                              'after': ['Second artist', 'Translated artist']}}
    job, _ = queue_member(db, tid, fields)
    pipeline, _ = pipeline_for(db, monkeypatch)
    asyncio.run(publication.process(pipeline, job))
    audio = OggOpus(path)
    assert audio['ARTISTS'] == ['Translated artist', 'Second artist']
    assert audio['ALBUMARTISTS'] == ['Second artist', 'Translated artist']
    assert audio['ARTIST'] == ['Artist']
    assert audio['ALBUM'] == ['Old album']


@pytest.mark.parametrize('external', [True, False])
def test_changed_expected_name_never_overwrites_current_file(db, environment, monkeypatch, external):
    tid, path, _ = add_audio_track(db, environment)
    job, payload = queue_member(db, tid, {'TITLE': {'before': ['Track'], 'after': ['Translated title']}})
    audio = OggOpus(path)
    audio['TITLE'] = ['Newer title']
    audio.save()
    if not external:
        sync_fingerprint(db, tid, path)
    actual = sha256_file(path)
    pipeline, calls = pipeline_for(db, monkeypatch)
    with pytest.raises(ValueError, match='changed'):
        asyncio.run(publication.process(pipeline, job))
    assert sha256_file(path) == actual
    assert member(db, payload)['status'] == 'failed'
    assert calls == []


@pytest.mark.parametrize('identity_field', ['asset_id', 'mbid', 'release_id'])
def test_changed_review_identity_is_rejected(db, environment, monkeypatch, identity_field):
    tid, path, before = add_audio_track(db, environment)
    job, payload = queue_member(db, tid, {'TITLE': {'before': ['Track'], 'after': ['Translated title']}})
    changed = {'asset_id': payload['asset_id'] + 100, 'mbid': None, 'release_id': RELEASE_B}[identity_field]
    # Simulate the queued review becoming obsolete. Both its job and member
    # still agree, but neither matches the current track's approved identity.
    payload[identity_field] = changed
    db.execute(f'UPDATE language_change_members SET {identity_field}=? WHERE id=?',
               (changed, payload['member_id']))
    job['payload'] = json.dumps(payload)
    pipeline, calls = pipeline_for(db, monkeypatch)
    with pytest.raises(ValueError, match='recording or selected album changed'):
        asyncio.run(publication.process(pipeline, job))
    assert sha256_file(path) == before
    assert member(db, payload)['status'] == 'failed'
    assert calls == []


@pytest.mark.parametrize('change', [
    {'MUSICBRAINZ_TRACKID': {'before': [], 'after': ['different-recording']}},
    {'TITLE': {'before': ['Track'], 'after': []}},
    {'TITLE': {'before': 'Track', 'after': ['Translated title']}},
])
def test_invalid_or_non_name_fields_are_rejected(change):
    with pytest.raises(ValueError):
        publication.validate_fields(change)


def test_foreign_or_superseded_member_cannot_publish(db, environment, monkeypatch):
    tid, path, before = add_audio_track(db, environment)
    job, payload = queue_member(db, tid, {'TITLE': {'before': ['Track'], 'after': ['Translated title']}})
    pipeline, calls = pipeline_for(db, monkeypatch)
    foreign = {**job, 'user_id': 'guest'}
    with pytest.raises(ValueError, match='no longer belongs'):
        asyncio.run(publication.process(pipeline, foreign))
    db.execute("""INSERT INTO jobs(user_id,kind,target,payload,state,created_at)
        VALUES('admin','integrity','admin','{}','DONE',?)""", (utcnow(),))
    other_job = db.one("SELECT id FROM jobs WHERE kind='integrity'")['id']
    db.execute('UPDATE language_change_members SET job_id=? WHERE id=?',
               (other_job, payload['member_id']))
    with pytest.raises(ValueError, match='no longer belongs'):
        asyncio.run(publication.process(pipeline, job))
    assert sha256_file(path) == before
    assert calls == []


def test_error_after_rename_replays_journal_without_retagging(db, environment, monkeypatch):
    tid, path, before = add_audio_track(db, environment)
    job, payload = queue_member(db, tid, {'TITLE': {'before': ['Track'], 'after': ['Translated title']}})
    pipeline, calls = pipeline_for(db, monkeypatch)
    original = publication.atomic_copy

    def renamed_then_error(source, destination):
        original(source, destination)
        raise OSError('directory fsync failed after rename')

    monkeypatch.setattr(publication, 'atomic_copy', renamed_then_error)
    with pytest.raises(DeferredOperation):
        asyncio.run(publication.process(pipeline, job))
    published = sha256_file(path)
    assert published != before
    assert db.current_asset(tid)['sha256'] == before
    assert member(db, payload)['status'] == 'processing'
    asyncio.run(publication.process(pipeline, job))
    assert sha256_file(path) == published
    assert db.current_asset(tid)['sha256'] == published
    assert member(db, payload)['status'] == 'applied'
    assert calls == ['refresh']


def test_pre_rename_failure_fails_member_without_overwriting(db, environment, monkeypatch):
    tid, path, before = add_audio_track(db, environment)
    job, payload = queue_member(db, tid, {'TITLE': {'before': ['Track'], 'after': ['Translated title']}})
    pipeline, calls = pipeline_for(db, monkeypatch)

    def unwritable(*args):
        raise PermissionError('Library is read-only')

    monkeypatch.setattr(publication, 'atomic_copy', unwritable)
    with pytest.raises(PermissionError):
        asyncio.run(publication.process(pipeline, job))
    assert sha256_file(path) == before
    assert member(db, payload)['status'] == 'failed'
    assert calls == []
    assert not list((db.path.parent / 'language-review' / 'publications').glob('*/publication.json'))


def test_interrupted_beets_refresh_keeps_integrity_and_replays(db, environment, monkeypatch):
    tid, path, _ = add_audio_track(db, environment)
    job, payload = queue_member(db, tid, {'ALBUM': {'before': ['Old album'], 'after': ['Translated album']}})
    pipeline, calls = pipeline_for(db, monkeypatch)
    original = pipeline.bridge

    async def interrupted(*args, **kwargs):
        raise RuntimeError('Interrupted Beets synchronization')

    monkeypatch.setattr(pipeline, 'bridge', interrupted)
    with pytest.raises(DeferredOperation):
        asyncio.run(publication.process(pipeline, job))
    published = sha256_file(path)
    assert db.current_asset(tid)['sha256'] == published
    assert member(db, payload)['status'] == 'processing'
    monkeypatch.setattr(pipeline, 'bridge', original)
    asyncio.run(publication.process(pipeline, job))
    assert sha256_file(path) == published
    assert member(db, payload)['status'] == 'applied'
    assert calls == ['refresh']


def test_finalized_receipt_reconciles_member_without_rewriting_later_tags(db, environment, monkeypatch):
    tid, path, _ = add_audio_track(db, environment)
    job, payload = queue_member(db, tid, {'TITLE': {'before': ['Track'], 'after': ['Translated title']}})
    pipeline, calls = pipeline_for(db, monkeypatch)
    asyncio.run(publication.process(pipeline, job))
    db.execute("UPDATE language_change_members SET status='processing' WHERE id=?", (payload['member_id'],))
    audio = OggOpus(path)
    audio['TITLE'] = ['A later approved title']
    audio.save()
    sync_fingerprint(db, tid, path)
    actual = sha256_file(path)
    asyncio.run(publication.process(pipeline, job))
    assert sha256_file(path) == actual
    assert calls == ['refresh']
    assert member(db, payload)['status'] == 'applied'


def test_shutdown_joins_publisher_before_releasing_instance(db, environment, monkeypatch):
    tid, path, _ = add_audio_track(db, environment)
    job, payload = queue_member(db, tid, {'TITLE': {'before': ['Track'], 'after': ['Translated title']}})
    pipeline, calls = pipeline_for(db, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = publication.atomic_copy

    def delayed(source, destination):
        entered.set()
        assert release.wait(10)
        original(source, destination)

    monkeypatch.setattr(publication, 'atomic_copy', delayed)

    async def cancel_during_copy():
        task = asyncio.create_task(publication.process(pipeline, job))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done(), 'The instance must stay locked until its file writer stops'
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_during_copy())
    assert member(db, payload)['status'] == 'processing'
    asyncio.run(publication.process(pipeline, job))
    assert db.current_asset(tid)['sha256'] == sha256_file(path)
    assert member(db, payload)['status'] == 'applied'
    assert calls == ['refresh']
