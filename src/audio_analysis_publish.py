"""Recoverable tag-only publication through the ordinary serial file worker."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

from mutagen.oggopus import OggOpus

from audio_analysis import TRACK_SELECT, revision, safe_path
from common import atomic_copy, atomic_json, sha256_file, utcnow
from runtime import DeferredOperation


def identity(track):
    return [track['id'],track['user_id'],track['current_asset_id'],track['file_path'],
            track['mbid'],track['release_id'],track['metadata_source'],
            track['matched_title'] or track['title']]


def write_tags(path, result, audio_hash, engine_version):
    from audio_analysis_metadata import MANAGED_TAGS, make_tags
    audio = OggOpus(path)
    tags = make_tags(result)
    tags.update({'INGESTOR_AUDIO_ANALYSIS':[engine_version],
                 'INGESTOR_AUDIO_SHA256':[audio_hash]})
    changed = False
    for name in set(MANAGED_TAGS) | set(tags):
        desired = tags.get(name)
        existing = audio.get(name)
        if desired is None:
            if existing is not None:
                del audio[name]
                changed = True
        elif list(existing or []) != desired:
            audio[name] = desired
            changed = True
    if changed:
        audio.save()
        # A quick Navidrome scan must see tag changes even after copy2().
        os.utime(path, None)
    return changed


def release_track(store, track_id):
    store.execute("""UPDATE tracks SET operation_state='IDLE',operation_kind=NULL,
        operation_error=NULL,updated_at=? WHERE id=? AND operation_kind='AUDIO_ANALYSIS'""",
        (utcnow(),track_id))


async def finish_file_mutation(function,*args):
    """Keep the instance lock until a filesystem writer has actually stopped.

Cancelling to_thread alone leaves its thread running, potentially overwriting
a later edit after a replacement process has recovered the publication.
"""
    task = asyncio.create_task(asyncio.to_thread(function,*args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            pass  # the durable before/after journal handles a partial write
        raise


async def process(pipeline, job):
    store = pipeline.store
    payload = json.loads(job['payload'])
    operation = payload['operation']
    directory = store.path.parent / 'audio-analysis' / 'publications' / operation
    manifest_path = directory / 'publication.json'
    receipt = store.operation_receipt(operation)
    if receipt and receipt['finalized_at']:
        release_track(store, job['target'])
        shutil.rmtree(directory, ignore_errors=True)
        return
    entry = store.one('SELECT * FROM audio_analysis_tracks WHERE track_id=? AND user_id=?',
                      (job['target'],job['user_id']))
    track = store.one(TRACK_SELECT+' WHERE t.id=? AND t.user_id=?',(job['target'],job['user_id']))
    if not track or not entry:
        release_track(store,job['target'])
        return
    publication_started = False
    try:
        path = safe_path(track)
        if not manifest_path.exists():
            if (track['health'] != 'AVAILABLE' or track['asset_state'] != 'CURRENT'
                    or revision(track) != payload['analysis_revision']
                    or entry['revision'] != payload['analysis_revision']):
                # Another operation won the race before this job was enqueued.
                store.execute("UPDATE audio_analysis_tracks SET state='queued' WHERE track_id=?",(track['id'],))
                release_track(store,track['id'])
                return
            directory.mkdir(parents=True,exist_ok=True)
            staged = directory / 'tags.opus'
            await finish_file_mutation(shutil.copy2,path,staged)
            before = await asyncio.to_thread(sha256_file,staged)
            if before != track['asset_sha']:
                raise ValueError('Audio changed outside the importer; analysis did not overwrite it')
            result = json.loads(entry['result'])
            changed = await finish_file_mutation(write_tags,staged,result,entry['audio_hash'],entry['engine_version'])
            manifest = {'identity':identity(track),'before':before,
                        'after':await asyncio.to_thread(sha256_file,staged),'changed':changed,
                        'result':result,'audio_hash':entry['audio_hash'],'engine_version':entry['engine_version']}
            atomic_json(manifest_path,manifest)
        else:
            manifest = json.loads(manifest_path.read_text())
            if manifest['identity'] != identity(track):
                raise ValueError('The recording or selected album changed; stale analysis was not published')
        current = await asyncio.to_thread(sha256_file,path)
        if current not in {manifest['before'],manifest['after']}:
            raise ValueError('Audio changed during analysis publication; the current file was retained')
        pipeline.checkpoint(job,'publishing')
        if current != manifest['after']:
            staged = directory / 'tags.opus'
            if not staged.is_file() or await asyncio.to_thread(sha256_file,staged) != manifest['after']:
                raise ValueError('The staged analysis tags are missing or changed')
            # atomic_copy may raise during directory fsync *after* os.replace.
            # Once entered, always resume from the before/after journal; never
            # release a file with new bytes and the old integrity fingerprint.
            publication_started = True
            await finish_file_mutation(atomic_copy,staged,path)
        publication_started = True
        stat = path.stat()
        # Journal + before/after digests make the filesystem/SQLite boundary
        # replayable after process termination. Update integrity before Beets.
        with store.db() as con:
            con.execute('BEGIN IMMEDIATE')
            latest = con.execute(TRACK_SELECT+' WHERE t.id=?',(track['id'],)).fetchone()
            if not latest or identity(dict(latest)) != manifest['identity']:
                raise ValueError('Current audio identity changed before analysis commit')
            con.execute('UPDATE assets SET sha256=?,size_bytes=?,mtime_ns=? WHERE id=? AND state=\'CURRENT\'',
                        (manifest['after'],stat.st_size,stat.st_mtime_ns,track['current_asset_id']))
            new_track = {**dict(latest),'asset_sha':manifest['after']}
            con.execute('UPDATE audio_analysis_tracks SET revision=?,source_sha=?,updated_at=? WHERE track_id=?',
                        (revision(new_track),manifest['after'],utcnow(),track['id']))
        # Read-only with respect to the audio file, keeping Beets' derived fields
        # in sync so later album/metadata operations start with current tags.
        refreshed = await pipeline.bridge(job,track,directory,'refresh',path=str(path))
        if await asyncio.to_thread(sha256_file,path) != manifest['after']:
            raise ValueError('Audio changed while synchronizing analysis metadata')
        with store.db() as con:
            con.execute('BEGIN IMMEDIATE')
            con.execute("""UPDATE audio_analysis_tracks SET state='complete',error=NULL,updated_at=?
                WHERE track_id=?""",(utcnow(),track['id']))
            con.execute("""UPDATE tracks SET beets_id=COALESCE(?,beets_id),operation_state='IDLE',
                operation_kind=NULL,operation_error=NULL,updated_at=? WHERE id=?""",
                (refreshed.get('beets_id'),utcnow(),track['id']))
            store._record_receipt_locked(con,operation,track['user_id'],track['id'],track['id'],
                'audio_analysis',{'kind':'AUDIO_ANALYSIS','target_id':track['id'],
                                  'audio_hash':manifest['audio_hash']},finalized=True)
        shutil.rmtree(directory,ignore_errors=True)
    except asyncio.CancelledError:
        raise  # durable job and journal are resumed at service startup
    except Exception as exc:
        if publication_started:
            try:
                actual = await asyncio.to_thread(sha256_file,path)
                if actual == manifest['before'] and actual != manifest['after']:
                    publication_started = False  # e.g. permanent pre-rename permission failure
            except OSError:
                pass  # retain the journal/lock when the result cannot be inspected
        if publication_started:
            # Finish a committed file before allowing another metadata writer.
            # No re-analysis/download is performed by this retry.
            from store import redact
            store.execute('UPDATE audio_analysis_tracks SET error=?,updated_at=? WHERE track_id=?',
                          (redact(exc)[-2000:],utcnow(),job['target']))
            raise DeferredOperation('Finishing audio analysis tag synchronization: '+str(exc)) from exc
        from store import redact
        store.fail_job(job,'audio_analysis',str(exc))
        store.execute("""UPDATE audio_analysis_tracks SET state='failed',error=?,updated_at=?
            WHERE track_id=?""",(redact(exc)[-2000:],utcnow(),job['target']))
        release_track(store,job['target'])
        pipeline.report(job)('WARNING','Automatic audio analysis was not published: '+redact(exc))
        shutil.rmtree(directory,ignore_errors=True)
