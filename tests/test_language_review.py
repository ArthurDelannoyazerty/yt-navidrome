"""Durable review, full-library scope, queue ordering and restart regressions."""
import asyncio
import sqlite3
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from mutagen.oggopus import OggOpus

from language_review import LanguageReview, ScanChanged, file_version
from main import create_app
from test_catalogue_album import add_audio_track, setup_catalogue, ARTIST, RELEASE_A
from test_language_review_publish import pipeline_for, sync_fingerprint


def proposal(db, tids, *, kind='artist', before='Artist', after='Preferred artist'):
    field = kind.upper()
    tracks = [db.one('SELECT * FROM tracks WHERE id=?', (tid,)) for tid in tids]
    return {'user_id': tracks[0]['user_id'], 'kind': kind, 'before': before, 'after': after,
            'members': [{'track_id': track['id'], 'asset_id': track['current_asset_id'],
                         'mbid': track['mbid'], 'release_id': track['release_id'],
                         'fields': {field: {'before': [before], 'after': [after]}}}
                        for track in tracks]}


def saved(review, proposals):
    review.save_proposals('admin', proposals)
    return review.page('admin')['items']


def approve(review, row):
    return review.decide('admin', row['id'], row['revision'], 'approve')


def publish_one(review, pipeline):
    assert review.dispatch()
    job = review.store.claim()
    asyncio.run(pipeline.process_track(job))
    review.store.finish_job(job['id'])
    review.reconcile()
    return job


def test_schema_v11_upgrade_preserves_library_and_backs_up(db, environment):
    tid, _, _ = add_audio_track(db, environment)
    db.execute('DROP TABLE language_change_members')
    db.execute('DROP TABLE language_changes')
    db.execute('PRAGMA user_version=11')
    db.init()
    assert db.one('SELECT id FROM tracks WHERE id=?', (tid,))
    assert db.one('PRAGMA user_version')['user_version'] == 12
    backup = next((environment[0] / 'backups').glob('*schema-v11*'))
    with sqlite3.connect(backup) as con:
        assert con.execute('PRAGMA user_version').fetchone()[0] == 11
        assert con.execute('SELECT id FROM tracks WHERE id=?', (tid,)).fetchone()
    assert db.rows('SELECT * FROM language_changes') == []


def test_pagination_status_counts_search_and_user_scope(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    proposals = [proposal(db, [tid], after=f'Preferred {index:03}') for index in range(107)]
    rows = saved(review, proposals)
    assert len(rows) == 50
    first = review.page('admin', page_size=25)
    assert first['total'] == 107 and first['pages'] == 5
    assert first['counts']['waiting'] == 107
    last = review.page('admin', page=99, page_size=25)
    assert last['page'] == 5 and len(last['items']) == 7
    assert not {r['id'] for r in first['items']} & {r['id'] for r in last['items']}
    rejected = first['items'][0]
    review.decide('admin', rejected['id'], rejected['revision'], 'reject')
    assert review.page('admin')['counts']['not_approved'] == 1
    assert review.page('admin', status='not_approved')['items'][0]['id'] == rejected['id']
    assert review.page('admin', q='Preferred 106')['total'] == 1
    assert review.page('admin', q='%')['total'] == 0  # Literal, not SQL wildcard.
    assert review.page('guest')['total'] == 0
    assert review.page('admin', status='to_select')['total'] == 106
    with pytest.raises(LookupError):
        review.decide('guest', rejected['id'], rejected['revision'], 'approve')


def test_rejection_survives_refresh_and_can_be_reconsidered(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    p = proposal(db, [tid])
    row = saved(review, [p])[0]
    review.decide('admin', row['id'], row['revision'], 'reject')
    review.save_proposals('admin', [p])
    persisted = LanguageReview(db, catalogue).page('admin', status='not_approved')['items'][0]
    assert persisted['id'] == row['id'] and persisted['revision'] == row['revision']
    assert approve(review, persisted)['status'] == 'processing'
    assert approve(review, persisted)['status'] == 'processing'  # Double click is idempotent.
    assert not db.rows('SELECT * FROM jobs')  # Approval does not reserve the library.


def test_changed_membership_requires_new_revision_and_never_mutates_processing_scope(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tids = [add_audio_track(db, environment, str(uuid.uuid4()))[0] for _ in range(3)]
    old = saved(review, [proposal(db, tids[:1])])[0]
    new = saved(review, [proposal(db, tids[:2])])[0]
    assert new['id'] == old['id'] and new['revision'] != old['revision']
    with pytest.raises(ValueError, match='refreshed'):
        approve(review, old)
    approve(review, new)
    review.save_proposals('admin', [proposal(db, tids)])
    active = review.page('admin', status='processing')['items'][0]
    assert active['revision'] == new['revision'] and active['track_count'] == 2
    assert len(db.rows('SELECT * FROM language_change_members')) == 2


def test_vanished_waiting_is_hidden_but_rejection_history_retained(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    rows = saved(review, [proposal(db, [tid]), proposal(db, [tid], kind='title', before='Track', after='Song')])
    review.decide('admin', rows[0]['id'], rows[0]['revision'], 'reject')
    review.save_proposals('admin', [])
    assert review.page('admin')['total'] == 0
    history = review.page('admin', status='not_approved')['items'][0]
    assert history['present'] == 0
    with pytest.raises(ValueError, match='no longer available'):
        approve(review, history)


def test_shared_change_serializes_members_and_approved_history_survives_refresh(db, environment, monkeypatch):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tracks = [add_audio_track(db, environment, str(uuid.uuid4())) for _ in range(3)]
    row = saved(review, [proposal(db, [track[0] for track in tracks[:2]])])[0]
    pipeline, calls = pipeline_for(db, monkeypatch)
    approve(review, row)
    assert review.dispatch()
    assert not review.dispatch()
    assert len(db.rows("SELECT * FROM jobs WHERE state='PENDING'")) == 1
    job = db.claim()
    asyncio.run(pipeline.process_track(job))
    db.finish_job(job['id'])
    review.reconcile()
    assert review.page('admin', status='processing')['total'] == 1
    publish_one(review, pipeline)
    assert len(calls) == 2 and review.page('admin', status='approved')['total'] == 1
    for tid, path, _ in tracks[:2]:
        assert OggOpus(path)['artist'] == ['Preferred artist']
        assert OggOpus(path)['title'] == ['Track'] and OggOpus(path)['album'] == ['Old album']
    review.save_proposals('admin', [])
    assert review.page('admin', status='approved')['items'][0]['id'] == row['id']
    new = saved(review, [proposal(db, [tracks[2][0]])])[0]
    assert new['id'] != row['id'] and new['track_count'] == 1
    assert review.page('admin', status='approved')['total'] == 1


def test_busy_tracks_wait_without_reserving_and_unrelated_failure_is_preserved(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    row = saved(review, [proposal(db, [tid])])[0]
    approve(review, row)
    db.update('tracks', tid, operation_state='QUEUED', operation_kind='AUDIO_ANALYSIS')
    assert not review.dispatch()
    assert review.page('admin', status='processing')['total'] == 1
    db.update('tracks', tid, operation_state='FAILED', operation_kind='REPAIR')
    assert not review.dispatch()
    failed = review.page('admin', status='failed')['items'][0]
    review.decide('admin', failed['id'], failed['revision'], 'retry')
    assert not review.dispatch()
    assert db.one('SELECT operation_kind FROM tracks WHERE id=?', (tid,))['operation_kind'] == 'REPAIR'
    assert review.page('admin', status='failed')['total'] == 1


def test_failed_job_refresh_retains_ownership_and_retry_only_failed_members(db, environment, monkeypatch):
    import language_review_publish
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tids = [add_audio_track(db, environment, str(uuid.uuid4()))[0] for _ in range(2)]
    row = saved(review, [proposal(db, tids)])[0]
    approve(review, row)
    pipeline, _ = pipeline_for(db, monkeypatch)
    first = publish_one(review, pipeline)
    assert review.dispatch()
    failed_job = db.claim()
    original = language_review_publish.write_fields
    def broken(*args):
        raise ValueError('Simulated disk failure')
    monkeypatch.setattr(language_review_publish, 'write_fields', broken)
    with pytest.raises(ValueError, match='disk failure'):
        asyncio.run(pipeline.process_track(failed_job))
    db.fail_job(failed_job, 'language_change', 'Simulated disk failure')
    review.reconcile()
    failed = review.page('admin', status='failed')['items'][0]
    before_member = db.one("SELECT * FROM language_change_members WHERE status='failed'")
    review.save_proposals('admin', [proposal(db, [failed_job['target']])])
    after_member = db.one("SELECT * FROM language_change_members WHERE status='failed'")
    assert (after_member['id'], after_member['job_id']) == (before_member['id'], failed_job['id'])
    failed = review.page('admin', status='failed')['items'][0]
    review.decide('admin', failed['id'], failed['revision'], 'retry')
    assert db.one('SELECT operation_state FROM tracks WHERE id=?', (failed_job['target'],))['operation_state'] == 'IDLE'
    monkeypatch.setattr(language_review_publish, 'write_fields', original)
    retried = publish_one(review, pipeline)
    assert retried['target'] == failed_job['target'] != first['target']
    assert review.page('admin', status='approved')['total'] == 1
    assert len(db.rows('SELECT * FROM jobs')) == 3


def test_cancelled_job_becomes_failed_without_undoing_user_stop(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    approve(review, saved(review, [proposal(db, [tid])])[0])
    assert review.dispatch()
    job = db.one('SELECT * FROM jobs')
    db.finish_cancelled_job(job['id'])
    review.reconcile()
    failed = review.page('admin', status='failed')['items'][0]
    assert 'cancelled' in failed['error']
    review.decide('admin', failed['id'], failed['revision'], 'retry')
    assert not review.dispatch()
    assert db.one('SELECT operation_state FROM tracks WHERE id=?', (tid,))['operation_state'] == 'STOPPED'


def test_obsolete_failed_proposal_keeps_history_without_offering_endless_retry(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, path, _ = add_audio_track(db, environment)
    row = saved(review, [proposal(db, [tid])])[0]
    approve(review, row)
    path.unlink()
    assert not review.dispatch()
    assert review.page('admin', status='failed')['items'][0]['present'] == 1
    review.save_proposals('admin', [])
    history = review.page('admin', status='failed')['items'][0]
    assert history['present'] == 0
    with pytest.raises(ValueError, match='no longer available'):
        review.decide('admin', history['id'], history['revision'], 'retry')


def test_deferred_publication_does_not_block_independent_approved_names(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tids = [add_audio_track(db, environment, str(uuid.uuid4()))[0] for _ in range(2)]
    row = saved(review, [proposal(db, tids)])[0]
    approve(review, row)
    assert review.dispatch()
    first = db.one('SELECT * FROM jobs')
    db.execute('UPDATE jobs SET not_before=? WHERE id=?', (time.time() + 600, first['id']))
    db.update('tracks', first['target'], operation_state='DEFERRED')
    assert review.dispatch()
    second = db.claim()
    assert second['target'] != first['target']
    assert not review.dispatch()


def test_retry_cannot_detach_a_failed_member_from_its_still_running_job(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    row = saved(review, [proposal(db, [tid])])[0]
    approve(review, row)
    assert review.dispatch()
    job = db.claim()
    db.execute("UPDATE language_change_members SET status='failed',error='Write failed'")
    review.reconcile()
    assert review.page('admin', status='processing')['total'] == 1
    assert review.page('admin', status='failed')['total'] == 0
    with pytest.raises(ValueError):
        review.decide('admin', row['id'], row['revision'], 'retry')
    assert db.one('SELECT job_id FROM language_change_members')['job_id'] == job['id']
    db.fail_job(job, 'language_change', 'Write failed')
    review.reconcile()
    failed = review.page('admin', status='failed')['items'][0]
    review.decide('admin', failed['id'], failed['revision'], 'retry')
    assert db.one('SELECT operation_state FROM tracks WHERE id=?', (tid,))['operation_state'] == 'IDLE'
    assert review.dispatch()


def populate_names(catalogue, recording, *, joined=False):
    credits = [{'name': '作曲家', 'joinphrase': ' & ' if joined else '',
                'artist': {'id': ARTIST, 'name': '作曲家'}}]
    with catalogue.db() as con:
        catalogue.ingest(con, 'artist', {'id': ARTIST, 'name': '作曲家',
            'aliases': [{'name': 'Composer', 'locale': 'en', 'primary': True}]})
        if joined:
            other = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
            catalogue.ingest(con, 'artist', {'id': other, 'name': '歌手',
                'aliases': [{'name': 'Singer', 'locale': 'en', 'primary': True}]})
            credits.append({'name': '歌手', 'artist': {'id': other, 'name': '歌手'}})
        catalogue.ingest(con, 'recording', {'id': recording, 'title': '夢', 'artist-credit': credits,
            'aliases': [{'name': 'Dream', 'locale': 'en', 'primary': True}]})
        catalogue.ingest(con, 'release', {'id': RELEASE_A, 'title': '作品', 'artist-credit': credits,
            'aliases': [{'name': 'Collection', 'locale': 'en', 'primary': True}]})


def tag_names(db, tid, path, *, joined=False):
    audio = OggOpus(path)
    audio['TITLE'], audio['ALBUM'] = ['夢'], ['作品']
    audio['ARTIST'] = ['作曲家 & 歌手' if joined else '作曲家']
    audio.save()
    sync_fingerprint(db, tid, path)


def test_discovery_reads_all_approved_scopes_including_source_and_manual_metadata(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tracks = [add_audio_track(db, environment, str(uuid.uuid4()), user=user)
              for user in ('admin', 'admin', 'guest')]
    known, source, guest = tracks
    for tid, path, _ in tracks:
        tag_names(db, tid, path)
    recording = db.one('SELECT mbid FROM tracks WHERE id=?', (known[0],))['mbid']
    populate_names(catalogue, recording)
    db.update('tracks', source[0], mbid=None, metadata_source='source')
    db.update('tracks', known[0], metadata_edited=1, operation_state='QUEUED', operation_kind='AUDIO_ANALYSIS')
    review.scan('admin')
    rows = review.page('admin')['items']
    assert {row['kind']: row['track_count'] for row in rows} == {'artist': 2, 'album': 2, 'title': 1}
    assert review.scan_state('admin')['total'] == 2
    assert not db.rows('SELECT * FROM jobs')
    assert review.page('guest')['total'] == 0


def test_joined_artist_approvals_compose_only_proven_prior_changes(db, environment, monkeypatch):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, path, _ = add_audio_track(db, environment)
    tag_names(db, tid, path, joined=True)
    recording = db.one('SELECT mbid FROM tracks WHERE id=?', (tid,))['mbid']
    populate_names(catalogue, recording, joined=True)
    review.scan('admin')
    artists = [row for row in review.page('admin')['items'] if row['kind'] == 'artist']
    assert len(artists) == 2
    for row in artists:
        approve(review, row)
    pipeline, _ = pipeline_for(db, monkeypatch)
    publish_one(review, pipeline)
    publish_one(review, pipeline)
    assert review.page('admin', status='approved')['total'] == 2
    assert OggOpus(path)['ARTIST'] == ['Composer & Singer']
    assert OggOpus(path)['TITLE'] == ['夢'] and OggOpus(path)['ALBUM'] == ['作品']


def test_external_name_change_is_not_silently_rebased(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, path, _ = add_audio_track(db, environment)
    approve(review, saved(review, [proposal(db, [tid])])[0])
    audio = OggOpus(path)
    audio['ARTIST'] = ['Manual name']
    audio.save()
    sync_fingerprint(db, tid, path)
    assert not review.dispatch()
    assert review.page('admin', status='failed')['total'] == 1
    assert OggOpus(path)['ARTIST'] == ['Manual name']


def test_stale_scan_cannot_resurrect_just_approved_change(db, environment, monkeypatch):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, path, _ = add_audio_track(db, environment)
    p = proposal(db, [tid])
    row = saved(review, [p])[0]
    track, asset = db.one('SELECT * FROM tracks WHERE id=?', (tid,)), db.current_asset(tid)
    proofs = {tid: (asset['id'], asset['sha256'], track['mbid'], track['release_id'], str(path), file_version(path))}
    approve(review, row)
    pipeline, _ = pipeline_for(db, monkeypatch)
    publish_one(review, pipeline)
    with pytest.raises(ScanChanged):
        review.save_proposals('admin', [p], snapshots=proofs)
    assert review.page('admin')['total'] == 0
    assert review.page('admin', status='approved')['total'] == 1


def test_corrupt_file_does_not_block_scan_or_leave_processing_forever(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, path, _ = add_audio_track(db, environment)
    row = saved(review, [proposal(db, [tid])])[0]
    approve(review, row)
    path.write_bytes(b'Not an Opus file')
    review.scan('admin')
    assert review.scan_state('admin')['state'] == 'complete'
    assert review.scan_state('admin')['skipped'] == 1
    assert not review.dispatch()
    assert review.page('admin', status='failed')['total'] == 1


def test_restart_recovers_interrupted_discovery_without_losing_decisions(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    row = saved(review, [proposal(db, [tid])])[0]
    review.decide('admin', row['id'], row['revision'], 'reject')
    review._progress('admin', state='running', processed=1, total=100)
    restarted = LanguageReview(db, catalogue)
    restarted.recover()
    assert restarted.scan_state('admin')['state'] == 'failed'
    assert restarted.page('admin', status='not_approved')['items'][0]['id'] == row['id']


def test_user_jobs_precede_language_then_audio_enrichment(db, environment):
    tids = [add_audio_track(db, environment, str(uuid.uuid4()))[0] for _ in range(3)]
    for tid, mode in zip(tids, ('audio_analysis', 'language_change', 'repair')):
        assert db.enqueue('track', tid, 'admin', {'mode': mode})
    assert db.claim()['target'] == tids[2]
    assert db.claim()['target'] == tids[1]
    assert db.claim()['target'] == tids[0]


def test_api_is_paginated_read_only_until_refresh_and_scoped_decision(db, environment, monkeypatch):
    app = create_app(db, start_workers=False)
    with TestClient(app) as client:
        review = app.state.language_review
        tid, _, _ = add_audio_track(db, environment)
        row = saved(review, [proposal(db, [tid])])[0]
        def unexpected(*args):
            raise AssertionError('GET must not discover or write files')
        monkeypatch.setattr(review, 'scan', unexpected)
        response = client.get('/api/catalogue/language-changes', params={'user_id': 'admin'})
        assert response.status_code == 200 and response.json()['items'][0]['id'] == row['id']
        assert response.json()['scan']['state'] == 'idle'
        assert client.get('/api/catalogue/language-changes?user_id=admin&page_size=10000').status_code == 422
        assert client.get('/api/catalogue/language-changes?user_id=admin&status=unknown').status_code == 400
        endpoint = f"/api/catalogue/language-changes/{row['id']}/decision"
        assert client.post(endpoint, json={'user_id': 'guest', 'revision': row['revision'], 'action': 'approve'}).status_code == 404
        assert client.post(endpoint, json={'user_id': 'admin', 'revision': row['revision'], 'action': 'reject'}).json()['status'] == 'not_approved'
        assert client.post(endpoint, json={'user_id': 'admin', 'revision': row['revision'], 'action': 'approve'}).json()['status'] == 'processing'
        assert not db.rows('SELECT * FROM jobs')


def test_background_refresh_coalesces_and_shutdown_joins_its_thread(db, monkeypatch):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    def scan(user_id):
        calls.append(user_id)
        entered.set()
        assert release.wait(5)
        finished.set()
    monkeypatch.setattr(review, 'scan', scan)
    async def scenario():
        try:
            assert (await review.start_refresh('admin'))['state'] == 'running'
            assert await asyncio.to_thread(entered.wait, 2)
            assert (await review.start_refresh('admin'))['state'] == 'running'
            assert calls == ['admin']
            closing = asyncio.create_task(review.close())
            await asyncio.sleep(0)
            assert not closing.done() and not finished.is_set()
            release.set()
            await asyncio.wait_for(closing, timeout=2)
            assert finished.is_set() and not review.scans
        finally:
            release.set()
    asyncio.run(scenario())

def test_language_page_includes_one_owned_representative_and_exact_title_track(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, path, _ = add_audio_track(db, environment)
    other, other_path, _ = add_audio_track(db, environment, str(uuid.uuid4()))
    guest, _, _ = add_audio_track(db, environment, str(uuid.uuid4()), user='guest')
    for track_id, audio_path, name in [(tid, path, 'First artist'), (other, other_path, 'Second artist')]:
        tags = OggOpus(audio_path)
        tags['artist'] = [name]
        tags.save()
        db.execute("UPDATE assets SET source_url=? WHERE track_id=?",
                   ('https://www.youtube.com/watch?v=' + track_id, track_id))
    shared = proposal(db, [tid, other])
    title = proposal(db, [other], kind='title', before='Track', after='English title')
    rows = saved(review, [shared, title])
    by_kind = {row['kind']: row for row in rows}
    assert by_kind['artist']['track_count'] == 2
    exact = by_kind['title']['track']
    assert exact['title'] == 'Track' and exact['artist'] == 'Second artist'
    assert exact['source_url'] == 'https://www.youtube.com/watch?v=' + other
    assert exact['musicbrainz_url'] == 'https://musicbrainz.org/recording/' + db.owned('tracks', other, 'admin')['mbid']
    assert exact['thumbnail_url'].startswith('/api/tracks/' + other + '/artwork/current/image?')
    assert 'thumbnail=true' in exact['thumbnail_url'] and 'user_id=admin' in exact['thumbnail_url']
    representative = by_kind['artist']['track']
    assert representative['artist'] in ('First artist', 'Second artist')
    assert (guest not in representative['thumbnail_url']
            and guest not in representative['source_url'])
    assert review.page('guest')['items'] == []
    # Missing optional context must not hide a historical/failed decision.
    db.execute("UPDATE tracks SET mbid=? WHERE id=?", (str(uuid.uuid4()), other))
    row = review.page('admin', q='English title')['items'][0]
    assert row['track'] is None


def test_language_page_context_missing_file_and_unsafe_source(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, path, _ = add_audio_track(db, environment)
    db.execute("UPDATE assets SET source_url=? WHERE track_id=?", ('javascript:alert(1)', tid))
    row = saved(review, [proposal(db, [tid])])[0]
    assert row['track']['source_url'] is None
    path.unlink()
    context = review.page('admin')['items'][0]['track']
    assert context['thumbnail_url'] is None and context['artist'] == ''
    assert context['title'] == 'Track'

def test_language_context_uses_current_origin_before_other_linked_origins(db, environment):
    catalogue, _ = setup_catalogue(db)
    review = LanguageReview(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    now = '2026-01-01T00:00:00Z'
    with db.db() as con:
        for origin, key, downloaded in [('chosen', 'abcdefghijk', now), ('other', 'abcdefghij2', '2026-02-01T00:00:00Z')]:
            con.execute("""INSERT INTO track_origins
                (id,track_id,user_id,provider,media_key,url,title,first_seen_at,last_seen_at,last_download_at)
                VALUES (?,?,'admin','youtube',?,?,'Track',?,?,?)""",
                (origin, tid, key, 'https://www.youtube.com/watch?v=' + key, now, now, downloaded))
        con.execute("UPDATE tracks SET current_origin_id=? WHERE id=?", ('chosen', tid))
        con.execute("UPDATE assets SET source_url=? WHERE track_id=?", ('javascript:alert(1)', tid))
    row = saved(review, [proposal(db, [tid])])[0]
    assert row['track']['source_url'] == 'https://www.youtube.com/watch?v=abcdefghijk'
    db.execute("UPDATE tracks SET current_origin_id=NULL WHERE id=?", (tid,))
    assert review.page('admin')['items'][0]['track']['source_url'] == 'https://www.youtube.com/watch?v=abcdefghij2'
