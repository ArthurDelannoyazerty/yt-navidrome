"""Publish one approved name change without touching other metadata fields.

Each member travels through the ordinary serial track worker. A before/after
journal makes the file replacement and the SQLite/Beets updates replayable;
the approved field values, rather than an old whole-file snapshot, are the
authority for what may change.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid

from mutagen.oggopus import OggOpus

from audio_analysis import TRACK_SELECT, safe_path
from audio_analysis_publish import finish_file_mutation
from common import atomic_copy, atomic_json, sha256_file, utcnow
from runtime import DeferredOperation
from store import redact


NAME_FIELDS = frozenset({
    'TITLE', 'ARTIST', 'ARTISTS', 'ALBUM', 'ALBUMARTIST', 'ALBUMARTISTS',
    'ORIGINALTITLE', 'ORIGINALARTIST', 'ORIGINALALBUM', 'ORIGINALALBUMARTIST',
})


def validate_fields(fields):
    """Only exact, bounded name-tag diffs can cross this worker boundary."""
    if not isinstance(fields, dict) or not fields or set(fields) - NAME_FIELDS:
        raise ValueError('The approved change contains unsupported name fields')
    for field, change in fields.items():
        if not isinstance(change, dict) or set(change) != {'before', 'after'}:
            raise ValueError('The approved name change has an invalid field diff')
        for side in ('before', 'after'):
            values = change[side]
            if (not isinstance(values, list) or len(values) > 128
                    or any(not isinstance(value, str) or len(value) > 8192
                           or '\x00' in value for value in values)):
                raise ValueError('The approved name change has invalid tag values')
        if not change['after'] or any(not value.strip() for value in change['after']):
            raise ValueError('The approved name change would remove a name')
    return fields


def identity(track):
    # Display names and the whole-file SHA intentionally do not belong here:
    # an earlier approved change to a different field may update both.
    return [track['id'], track['user_id'], track['current_asset_id'],
            track['file_path'], track['mbid'], track['release_id']]


def write_fields(path, fields):
    """Validate every old value before writing any of the approved fields."""
    audio = OggOpus(path)
    for field, change in fields.items():
        existing = list(audio.get(field, []))
        if existing not in (change['before'], change['after']):
            raise ValueError(f'{field} changed since review; the current name was retained')
    changed = False
    for field, change in fields.items():
        if list(audio.get(field, [])) != change['after']:
            audio[field] = change['after']
            changed = True
    if changed:
        audio.save()
        # copy2 preserves mtimes; give Navidrome's quick scanner a new one.
        os.utime(path, None)
        with path.open('rb') as handle:
            os.fsync(handle.fileno())
    return changed


def member_for_job(store, job, payload):
    member = store.one('SELECT * FROM language_change_members WHERE id=?',
                       (payload['member_id'],))
    if (not member or member['change_id'] != payload['change_id']
            or member['track_id'] != job['target'] or member['user_id'] != job['user_id']
            or member['job_id'] != job['id']):
        raise ValueError('This language change no longer belongs to the queued track job')
    if (json.loads(member['fields']) != payload['fields']
            or any(member[name] != payload[name] for name in ('asset_id', 'mbid', 'release_id'))):
        raise ValueError('The reviewed name change was replaced; stale work was not published')
    return member


def mark_member(store, job, payload, status, error=None):
    store.execute('''UPDATE language_change_members SET status=?,error=?,updated_at=?
        WHERE id=? AND change_id=? AND track_id=? AND user_id=? AND job_id=?''',
        (status, error, utcnow(), payload['member_id'], payload['change_id'],
         job['target'], job['user_id'], job['id']))


def finish_member(con, store, job, payload, *, refreshed=None):
    now = utcnow()
    con.execute('''UPDATE language_change_members SET status='applied',error=NULL,updated_at=?
        WHERE id=? AND change_id=? AND track_id=? AND user_id=? AND job_id=?''',
        (now, payload['member_id'], payload['change_id'], job['target'],
         job['user_id'], job['id']))
    if refreshed is not None:
        con.execute('''UPDATE tracks SET beets_id=COALESCE(?,beets_id),
            matched_title=COALESCE(?,matched_title),operation_state='IDLE',
            operation_kind=NULL,operation_error=NULL,updated_at=? WHERE id=? AND user_id=?''',
            (refreshed.get('beets_id'), refreshed.get('matched_title'), now,
             job['target'], job['user_id']))
        store._record_receipt_locked(con, payload['operation'], job['user_id'],
            job['target'], job['target'], 'language_change',
            {'kind': 'LANGUAGE_CHANGE', 'target_id': job['target'],
             'change_id': payload['change_id'], 'member_id': payload['member_id']},
            finalized=True)
    else:
        con.execute('''UPDATE tracks SET operation_state='IDLE',operation_kind=NULL,
            operation_error=NULL,updated_at=? WHERE id=? AND user_id=?
            AND operation_kind='LANGUAGE_CHANGE'
            AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND state='RUNNING')''',
            (now, job['target'], job['user_id'], job['id']))


async def process(pipeline, job):
    store = pipeline.store
    payload = json.loads(job['payload'])
    fields = validate_fields(payload['fields'])
    operation = payload['operation']
    parsed = uuid.UUID(operation)
    if operation not in {str(parsed), parsed.hex}:
        raise ValueError('Invalid language publication operation ID')
    member = member_for_job(store, job, payload)
    directory = store.path.parent / 'language-review' / 'publications' / operation
    manifest_path = directory / 'publication.json'
    receipt = store.operation_receipt(operation)
    if receipt and receipt['finalized_at']:
        if (receipt['user_id'] != job['user_id'] or receipt['target_track_id'] != job['target']
                or receipt['action'] != 'LANGUAGE_CHANGE'
                or receipt['result'].get('member_id') != payload['member_id']
                or receipt['result'].get('change_id') != payload['change_id']):
            raise ValueError('The publication receipt belongs to a different change')
        with store.db() as con:
            con.execute('BEGIN IMMEDIATE')
            finish_member(con, store, job, payload)
        shutil.rmtree(directory, ignore_errors=True)
        return

    publication_started = False
    try:
        if member['status'] != 'processing':
            raise ValueError('The queued language change is no longer approved for processing')
        track = store.one(TRACK_SELECT + ' WHERE t.id=? AND t.user_id=?',
                          (job['target'], job['user_id']))
        if (not track or track['health'] != 'AVAILABLE' or track['asset_state'] != 'CURRENT'
                or track['current_asset_id'] != payload['asset_id']
                or track['mbid'] != payload['mbid'] or track['release_id'] != payload['release_id']):
            raise ValueError('The recording or selected album changed; stale names were not published')
        path = safe_path(track)
        if not manifest_path.exists():
            directory.mkdir(parents=True, exist_ok=True)
            staged = directory / 'tags.opus'
            await finish_file_mutation(shutil.copy2, path, staged)
            before = await asyncio.to_thread(sha256_file, staged)
            if before != track['asset_sha']:
                raise ValueError('Audio changed outside the importer; the current file was retained')
            changed = await finish_file_mutation(write_fields, staged, fields)
            manifest = {'identity': identity(track), 'before': before,
                        'after': await asyncio.to_thread(sha256_file, staged),
                        'changed': changed, 'fields': fields,
                        'change_id': payload['change_id'], 'member_id': payload['member_id']}
            atomic_json(manifest_path, manifest)
        else:
            manifest = json.loads(manifest_path.read_text())
            if (manifest['identity'] != identity(track) or manifest['fields'] != fields
                    or manifest['change_id'] != payload['change_id']
                    or manifest['member_id'] != payload['member_id']):
                raise ValueError('The recording or approved name change no longer matches its journal')
            if track['asset_sha'] not in {manifest['before'], manifest['after']}:
                raise ValueError('The current asset changed during name publication')
        safe_path(track)
        current = await asyncio.to_thread(sha256_file, path)
        if current not in {manifest['before'], manifest['after']}:
            raise ValueError('Audio changed during name publication; the current file was retained')
        pipeline.checkpoint(job, 'publishing')
        if current != manifest['after']:
            staged = directory / 'tags.opus'
            if not staged.is_file() or await asyncio.to_thread(sha256_file, staged) != manifest['after']:
                raise ValueError('The staged name changes are missing or changed')
            # atomic_copy can fail after os.replace while syncing the directory.
            publication_started = True
            await finish_file_mutation(atomic_copy, staged, path)
        publication_started = True
        stat = path.stat()
        with store.db() as con:
            con.execute('BEGIN IMMEDIATE')
            latest = con.execute(TRACK_SELECT + ' WHERE t.id=? AND t.user_id=?',
                                 (job['target'], job['user_id'])).fetchone()
            if not latest or identity(dict(latest)) != manifest['identity']:
                raise ValueError('Current audio identity changed before name commit')
            con.execute('''UPDATE assets SET sha256=?,size_bytes=?,mtime_ns=?
                WHERE id=? AND state='CURRENT' ''',
                (manifest['after'], stat.st_size, stat.st_mtime_ns, track['current_asset_id']))
        # Refresh reads tags into Beets; it does not fetch metadata or retag audio.
        refreshed = await pipeline.bridge(job, dict(latest), directory, 'refresh', path=str(path))
        if not isinstance(refreshed, dict):
            raise ValueError('Beets returned no name synchronization result')
        if await asyncio.to_thread(sha256_file, path) != manifest['after']:
            raise ValueError('Audio changed while synchronizing name metadata')
        with store.db() as con:
            con.execute('BEGIN IMMEDIATE')
            latest = con.execute(TRACK_SELECT + ' WHERE t.id=? AND t.user_id=?',
                                 (job['target'], job['user_id'])).fetchone()
            if not latest or identity(dict(latest)) != manifest['identity']:
                raise ValueError('Current audio identity changed before name completion')
            finish_member(con, store, job, payload, refreshed=refreshed)
        shutil.rmtree(directory, ignore_errors=True)
    except asyncio.CancelledError:
        raise  # The journal resumes after shutdown; mutation threads were joined.
    except Exception as exc:
        if publication_started:
            try:
                actual = await asyncio.to_thread(sha256_file, path)
                if actual == manifest['before'] and actual != manifest['after']:
                    publication_started = False
            except OSError:
                pass
        error = redact(exc)[-2000:]
        if publication_started:
            mark_member(store, job, payload, 'processing', error)
            raise DeferredOperation('Finishing approved name synchronization: ' + error) from exc
        mark_member(store, job, payload, 'failed', error)
        shutil.rmtree(directory, ignore_errors=True)
        raise
