"""Automatic, restartable audio enrichment outside the approval worker.

Expensive inference only reads a verified snapshot. Small tag publications use
the existing serial pipeline, so album/identity changes can never race a write.
Acoustic results are keyed by audio packets rather than mutable file tags.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import time
import uuid

import common
from common import atomic_json, sha256_file, utcnow
from runtime import ProcessError, run_process

PREPARE_DELAYS = (300, 600, 1800, 3600)
ELIGIBLE = """t.health='AVAILABLE' AND a.state='CURRENT'
 AND t.file_path=a.path AND t.temporary_candidate_sha256 IS NULL
 AND (COALESCE(t.mbid,'')<>'' OR t.metadata_source='source')"""
TRACK_SELECT = """SELECT t.*,a.sha256 AS asset_sha,a.state AS asset_state,
 a.path AS asset_path,a.size_bytes,a.mtime_ns FROM tracks t
 JOIN assets a ON a.id=t.current_asset_id"""


def revision(track):
    values = [track['id'], track['current_asset_id'], track['asset_sha'],
              track['file_path'], track['mbid'], track['release_id'],
              track['metadata_source'], track['matched_title'] or track['title']]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def safe_path(track):
    """Only the permanent UUID slot, with no symlink anywhere below the library."""
    path = Path(track['file_path'])
    root = common.LIBRARY.resolve()
    expected = root / track['user_id'] / 'audio' / (track['id'] + '.opus')
    if (path != expected or path.resolve() != expected or path.is_symlink()
            or not path.is_file() or track['asset_path'] != str(path)):
        raise ValueError('Audio is missing or is not in its permanent library slot')
    return path


def validate_analysis(value):
    """Only bounded scalar features cross the worker boundary; never embeddings."""
    if not isinstance(value, dict):
        raise ValueError('Audio engine returned an invalid result')
    out = {}
    for field in ('bpm', 'bpm_confidence', 'key_confidence', 'energy',
                  'danceability', 'instrumental'):
        number = value.get(field)
        if number is not None:
            if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
                raise ValueError('Invalid audio feature: ' + field)
            if field in ('energy', 'danceability', 'instrumental') and not 0 <= number <= 1:
                raise ValueError('Audio probability is outside 0–1: ' + field)
            if field == 'bpm' and not 0 < number <= 1000:
                raise ValueError('Invalid tempo')
        out[field] = number
    key = value.get('key')
    if key is not None and (not isinstance(key, str) or len(key) > 40):
        raise ValueError('Invalid musical key')
    out['key'] = key
    for field in ('moods', 'genres'):
        items = value.get(field) or []
        if not isinstance(items, list) or len(items) > 64 or any(
                not isinstance(item, str) or not item or len(item) > 100 for item in items):
            raise ValueError('Invalid audio labels: ' + field)
        out[field] = list(dict.fromkeys(items))
    provenance = value.get('provenance') or {}
    if not isinstance(provenance, dict) or len(json.dumps(provenance)) > 50000:
        raise ValueError('Invalid audio provenance')
    out['provenance'] = provenance
    for field in ('genre_scores', 'mood_scores'):
        scores = value.get(field, {})
        if not isinstance(scores, dict) or len(scores) > 128:
            raise ValueError('Invalid audio score map: ' + field)
        for label, score in scores.items():
            if (not isinstance(label, str) or not 0 < len(label) <= 100
                    or isinstance(score, bool) or not isinstance(score, (int, float))
                    or not math.isfinite(score) or not 0 <= score <= 1):
                raise ValueError('Invalid named audio score: ' + field)
        out[field] = scores
    # Useful measurements/confidence metadata, without raw vectors or frames.
    for field in ('duration', 'analyzed_seconds', 'warnings'):
        if field in value:
            out[field] = value[field]
    return out


class AudioAnalysis:
    def __init__(self, store, catalogue):
        from audio_analysis_engine import ENGINE_VERSION
        from audio_analysis_metadata import AudioMetadata, METADATA_VERSION, CACHE_TTL_SECONDS
        self.store = store
        self.catalogue = catalogue
        self.metadata = AudioMetadata(catalogue)
        self.metadata_version = METADATA_VERSION
        self.metadata_ttl = CACHE_TTL_SECONDS
        self.engine_version = ENGINE_VERSION
        self.root = store.path.parent / 'audio-analysis'
        self.models = self.root / 'models'
        configured = os.getenv('AUDIO_ANALYSIS_PYTHON')
        self.runtime = None
        if configured:
            self.python = configured
        else:
            from managed_runtime import ManagedRuntime
            self.runtime = ManagedRuntime(self.root / 'runtime', common.ROOT.parent / 'requirements-audio-analysis.txt',
                                          name='audio analysis')
            self.python = str(self.runtime.python)
        self.enabled = os.getenv('AUDIO_ANALYSIS_ENABLED', 'true').lower() not in {'false', '0', 'no'}
        self.wake = asyncio.Event()
        self.engine = {'available': False, 'status': 'pending',
                       'message': 'The local analysis worker initializes automatically.',
                       'version': self.engine_version}
        self.prepared = False
        self._reset_prepare_backoff()
        self.stopping = None

    def recover(self):
        # Inference never publishes these snapshots. The single-instance lock
        # and terminated subprocess groups make abandoned copies disposable.
        shutil.rmtree(self.root / 'work', ignore_errors=True)
        self.store.execute("""UPDATE audio_analysis_tracks SET state='queued',updated_at=?
            WHERE state='running'""", (utcnow(),))
        with self.store.db() as con:
            self.reconcile_publications(con)

    @staticmethod
    def reconcile_publications(con):
        # Source maintenance can cancel a queued tag job. Reflect it without
        # undoing the user's STOPPED state or reporting Running forever.
        con.execute("""UPDATE audio_analysis_tracks SET state=CASE WHEN
              (SELECT operation_state FROM tracks t WHERE t.id=track_id)='IDLE'
              THEN 'analyzed' ELSE 'blocked' END,
              error='Automatic publication is waiting for the track to become idle.',updated_at=?
            WHERE state='publishing' AND NOT EXISTS(SELECT 1 FROM jobs j
              WHERE j.kind='track' AND j.target=audio_analysis_tracks.track_id
              AND j.state IN ('PENDING','RUNNING')
              AND json_extract(j.payload,'$.mode')='audio_analysis')""",(utcnow(),))

    def seed(self):
        """Bounded SQL work; never open/decode files while discovering the backlog."""
        now = utcnow()
        with self.store.db() as con:
            con.execute('BEGIN IMMEDIATE')
            self.reconcile_publications(con)
            analysis_by_track = {row['track_id']: row for row in con.execute("""
                SELECT track_id,state,revision,engine_version,metadata_pending,retry_at,
                       metadata_version,metadata_checked_at FROM audio_analysis_tracks""")}
            tracks = con.execute(TRACK_SELECT + ' WHERE ' + ELIGIBLE +
                                 " AND t.operation_state='IDLE' ORDER BY t.id")
            for record in tracks:
                track = dict(record)
                if not track['asset_sha']:
                    continue
                current = analysis_by_track.get(track['id'])
                rev = revision(track)
                if current is None:
                    con.execute("""INSERT INTO audio_analysis_tracks
                        (track_id,user_id,revision,source_sha,engine_version,updated_at)
                        VALUES (?,?,?,?,?,?)""", (track['id'],track['user_id'],rev,
                        track['asset_sha'],self.engine_version,now))
                elif current['state'] not in {'running', 'publishing'} and (
                        current['revision'] != rev or current['engine_version'] != self.engine_version):
                    con.execute("""UPDATE audio_analysis_tracks SET revision=?,source_sha=?,
                        engine_version=?,state='queued',attempts=0,retry_at=0,error=NULL,
                        metadata_pending=0,updated_at=? WHERE track_id=?""",
                        (rev,track['asset_sha'],self.engine_version,now,track['id']))
                elif current['state'] == 'complete' and (
                        (current['metadata_pending'] and current['retry_at'] <= time.time())
                        or current['metadata_version'] != self.metadata_version
                        or current['metadata_checked_at'] < time.time() - self.metadata_ttl):
                    con.execute("UPDATE audio_analysis_tracks SET state='queued',updated_at=? WHERE track_id=?",
                                (now,track['id']))

    def candidate(self):
        return self.store.one("""SELECT e.* FROM audio_analysis_tracks e
            JOIN tracks t ON t.id=e.track_id JOIN assets a ON a.id=t.current_asset_id
            WHERE """ + ELIGIBLE + """ AND t.operation_state='IDLE'
            AND e.state IN ('queued','blocked') AND e.retry_at<=?
            ORDER BY e.updated_at,e.track_id LIMIT 1""", (time.time(),))

    def current(self, track_id, user_id):
        return self.store.one(TRACK_SELECT + ' WHERE t.id=? AND t.user_id=? AND ' + ELIGIBLE,
                              (track_id,user_id))

    def _engine_report(self, level, line):
        # TensorFlow can produce verbose startup output; errors stay bounded in
        # the subprocess exception and are reported once on the Analysis page.
        if level == 'ERROR':
            self.engine['message'] = str(line)[-1000:]

    async def command(self, command, directory, *, path=None, timeout=900):
        directory.mkdir(parents=True, exist_ok=True)
        output = directory / (command + '.json')
        output.unlink(missing_ok=True)
        args = [self.python, common.ROOT / 'audio_analysis_engine.py', command,
                '--models-dir', self.models, '--output', output]
        if path is not None:
            args.extend(['--input', path])
        process_error = None
        try:
            await run_process(args, self._engine_report, timeout=timeout)
        except ProcessError as exc:
            process_error = exc
        if not output.is_file() or output.stat().st_size > 1024 * 1024:
            if process_error:
                raise process_error
            raise ValueError('Audio engine returned no bounded JSON result')
        result = json.loads(output.read_text())
        if not isinstance(result, dict):
            raise ValueError('Audio engine returned an invalid response')
        if result.get('ok') is not True:
            raise RuntimeError(str(result.get('error', 'Audio engine failed'))[:2000])
        if (result.get('schema_version') != 1 or result.get('mode') != command
                or result.get('engine_version') != self.engine_version):
            raise ValueError('Audio engine contract/version does not match this importer')
        if process_error:
            raise process_error
        return result

    def _reset_prepare_backoff(self):
        self.prepare_after = 0.0
        self.prepare_failures = 0

    async def prepare(self):
        if self.prepared:
            return True
        if time.time() < self.prepare_after:
            return False
        self.engine.update(status='preparing', message='Preparing the persistent analysis runtime and local models.')
        try:
            if self.runtime is not None:
                await self.runtime.ensure(
                    lambda python: self.command('probe', self.root / 'setup', timeout=120),
                    self._engine_report)
            elif not Path(self.python).is_file() and not shutil.which(self.python):
                raise RuntimeError('Configured AUDIO_ANALYSIS_PYTHON is missing; remove the override to use the managed runtime.')
            await self.command('prepare', self.root / 'setup', timeout=900)
            self.engine.update(available=True,status='ready',message='Local models are ready. Audio stays on this server.')
            self.prepared = True
            self._reset_prepare_backoff()
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            from store import redact
            self.engine.update(available=False,status='blocked',message=redact(exc)[-2000:])
            delay = PREPARE_DELAYS[min(self.prepare_failures, len(PREPARE_DELAYS) - 1)]
            self.prepare_failures += 1
            self.prepare_after = time.time() + delay
            return False

    async def audio_hash(self, path):
        # FFmpeg's hash muxer hashes encoded packet payloads, excluding Opus
        # comments, artwork and container metadata. No decode/re-encode occurs.
        output = await run_process(['ffmpeg','-v','error','-i',path,'-map','0:a:0',
            '-c:a','copy','-f','hash','-hash','sha256','-'], lambda *_: None, timeout=120)
        digest = output.strip().removeprefix('SHA256=')
        if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest.lower()):
            raise ValueError('Could not calculate the audio packet fingerprint')
        return digest.lower()

    async def analyze_one(self, queued):
        track = self.current(queued['track_id'], queued['user_id'])
        if not track or track['operation_state'] != 'IDLE' or revision(track) != queued['revision']:
            self.wake.set()
            return
        self.store.execute("""UPDATE audio_analysis_tracks SET state='running',updated_at=?
            WHERE track_id=? AND revision=?""", (utcnow(),track['id'],queued['revision']))
        directory = self.root / 'work' / (track['id'] + '-' + uuid.uuid4().hex)
        cancelled = False
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path = safe_path(track)
            snapshot = directory / 'audio.opus'
            await asyncio.to_thread(shutil.copyfile, path, snapshot)
            if await asyncio.to_thread(sha256_file, snapshot) != track['asset_sha']:
                raise ValueError('Audio changed outside the importer; verify the library before analysis')
            from mutagen.oggopus import OggOpus
            def read_artist():
                return ', '.join(OggOpus(snapshot).get('artist') or [])[:1000]
            artist = await asyncio.to_thread(read_artist)
            audio_hash = await self.audio_hash(snapshot)
            cached = self.store.one('SELECT result FROM audio_analysis_cache WHERE audio_hash=? AND engine_version=?',
                                    (audio_hash,self.engine_version))
            if cached:
                acoustic = validate_analysis(json.loads(cached['result']))
            else:
                result = await self.command('analyze', directory, path=snapshot)
                acoustic = validate_analysis(result.get('analysis'))
                self.store.execute("""INSERT OR REPLACE INTO audio_analysis_cache
                    (audio_hash,engine_version,result,created_at) VALUES (?,?,?,?)""",
                    (audio_hash,self.engine_version,json.dumps(acoustic),utcnow()))
            # The metadata helper uses the shared MusicBrainz BACKGROUND rate
            # lane. A provider outage cannot discard the local measurements.
            try:
                metadata = await asyncio.to_thread(self.metadata.enrich, track,
                                                   acoustic_genres=acoustic['genres'],stop=self.stopping)
            except Exception as exc:
                from store import redact
                metadata = {'genres': acoustic['genres'], 'contexts': [],
                            'context_status': 'unknown', 'metadata_status': 'unavailable',
                            'metadata_errors': [{'message': redact(exc)[:1000]}], 'provenance': {}}
            result = {**acoustic, **metadata, 'provenance': {
                'audio': acoustic.get('provenance', {}), 'metadata': metadata.get('provenance', {})},
                'engine_version': self.engine_version,'artist':artist}
            pending = metadata.get('metadata_status', 'complete') != 'complete'
            retries = [float(item.get('retry_at') or 0) for item in metadata.get('metadata_errors', [])]
            retry_at = max([time.time()+1800, *retries]) if pending else 0
            latest = self.current(track['id'], track['user_id'])
            if not latest or revision(latest) != queued['revision']:
                self.store.execute("UPDATE audio_analysis_tracks SET state='queued',updated_at=? WHERE track_id=?",
                                   (utcnow(),track['id']))
                return
            self.store.execute("""UPDATE audio_analysis_tracks SET state='analyzed',audio_hash=?,result=?,
                attempts=0,retry_at=?,metadata_pending=?,metadata_version=?,metadata_checked_at=?,error=NULL,updated_at=?
                WHERE track_id=? AND revision=?""", (audio_hash,json.dumps(result),retry_at,int(pending),
                self.metadata_version,time.time(),utcnow(),track['id'],queued['revision']))
        except asyncio.CancelledError:
            cancelled = True
            self.store.execute("UPDATE audio_analysis_tracks SET state='queued',updated_at=? WHERE track_id=?",
                               (utcnow(),track['id']))
            raise
        except Exception as exc:
            from store import redact
            attempts = queued['attempts'] + 1
            self.store.execute("""UPDATE audio_analysis_tracks SET state=?,attempts=?,retry_at=?,
                error=?,updated_at=? WHERE track_id=? AND revision=?""",
                ('failed' if attempts >= 3 else 'blocked',attempts,time.time()+min(3600,60*2**attempts),
                 redact(exc)[-2000:],utcnow(),track['id'],queued['revision']))
        finally:
            if not cancelled:
                await asyncio.to_thread(shutil.rmtree,directory,True)

    def enqueue_publication(self):
        """Only one short publication at a time; user operations keep priority."""
        with self.store.db() as con:
            ready = """FROM audio_analysis_tracks e JOIN tracks t ON t.id=e.track_id
                WHERE e.state='analyzed' AND t.operation_state='IDLE'"""
            if not con.execute("SELECT 1 " + ready + " LIMIT 1").fetchone():
                return False
            con.execute('BEGIN IMMEDIATE')
            if con.execute("""SELECT 1 FROM jobs WHERE state IN ('PENDING','RUNNING')
                AND json_extract(payload,'$.mode')='audio_analysis' LIMIT 1""").fetchone():
                return False
            if con.execute("""SELECT 1 FROM jobs WHERE state='RUNNING' OR
                (state='PENDING' AND cancel_requested=0 AND not_before<=?) LIMIT 1""",
                (time.time(),)).fetchone():
                return False  # don't reserve a user's track behind a busy queue
            entries = con.execute("SELECT e.* " + ready + " ORDER BY e.updated_at LIMIT 100").fetchall()
            for entry in entries:
                track = con.execute(TRACK_SELECT+' WHERE t.id=? AND '+ELIGIBLE,(entry['track_id'],)).fetchone()
                if not track or revision(dict(track)) != entry['revision']:
                    con.execute("UPDATE audio_analysis_tracks SET state='queued' WHERE track_id=?",(entry['track_id'],))
                    continue
                payload = {'mode':'audio_analysis','operation':uuid.uuid4().hex,
                           'analysis_revision':entry['revision'],'asset_id':track['current_asset_id']}
                try:
                    inserted = self.store.enqueue('track',entry['track_id'],entry['user_id'],payload,con=con)
                except ValueError:
                    continue  # album/source maintenance currently owns the file
                if not inserted:
                    continue
                con.execute("""UPDATE tracks SET operation_state='QUEUED',operation_kind='AUDIO_ANALYSIS',
                    operation_error=NULL,updated_at=? WHERE id=?""",(utcnow(),entry['track_id']))
                con.execute("UPDATE audio_analysis_tracks SET state='publishing',updated_at=? WHERE track_id=?",
                            (utcnow(),entry['track_id']))
                return True
        return False

    async def work(self, stopping):
        self.stopping = stopping
        self.recover()
        next_seed = 0.0
        while not stopping.is_set():
            if self.enabled:
                try:
                    if time.monotonic() >= next_seed or self.wake.is_set():
                        self.wake.clear()
                        await asyncio.to_thread(self.seed)
                        next_seed = time.monotonic() + 300
                    await asyncio.to_thread(self.enqueue_publication)
                    queued = await asyncio.to_thread(self.candidate)
                    if queued and await self.prepare():
                        await self.analyze_one(queued)
                        await asyncio.sleep(0.1)
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    from store import redact
                    self.engine.update(status='blocked',message=redact(exc)[-2000:])
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except TimeoutError:
                pass

    def retry(self, user_id, track_id=None):
        self.store.require_user(user_id)
        params = [user_id]
        where = 'user_id=?'
        if track_id:
            self.store.owned('tracks',track_id,user_id)
            where += ' AND track_id=?'
            params.append(track_id)
        count = self.store.execute("""UPDATE audio_analysis_tracks SET state='queued',attempts=0,
            retry_at=0,error=NULL WHERE """+where+" AND state IN ('failed','blocked')",params)
        self._reset_prepare_backoff()
        self.wake.set()
        return {'queued':count,'message':'Automatic analysis will retry; existing audio is retained.'}

    def page(self, user_id, *, page=1, page_size=50, status='all', q=''):
        self.store.require_user(user_id)
        states = {'queued','running','complete','failed','blocked'}
        if status not in states | {'all'}:
            raise ValueError('Unknown analysis status')
        # analyzed/publishing are still running from the listener's perspective.
        state = "CASE WHEN e.state IN ('analyzed','publishing') THEN 'running' ELSE COALESCE(e.state,'queued') END"
        base = ' FROM tracks t JOIN assets a ON a.id=t.current_asset_id LEFT JOIN audio_analysis_tracks e ON e.track_id=t.id'
        where = ' WHERE t.user_id=? AND '+ELIGIBLE
        counts = {key:0 for key in ('eligible',*sorted(states))}
        for row in self.store.rows('SELECT '+state+' AS status,COUNT(*) AS n'+base+where+' GROUP BY 1',(user_id,)):
            counts[row['status']] = row['n']
            counts['eligible'] += row['n']
        params = [user_id]
        if status != 'all':
            where += ' AND '+state+'=?'
            params.append(status)
        if q.strip():
            where += " AND (COALESCE(t.matched_title,t.title) LIKE ? ESCAPE '\\' OR t.title LIKE ? ESCAPE '\\' OR json_extract(e.result,'$.artist') LIKE ? ESCAPE '\\')"
            pattern = '%'+q.strip().replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
            params.extend([pattern,pattern,pattern])
        total = self.store.one('SELECT COUNT(*) AS n'+base+where,params)['n']
        pages = max(1,math.ceil(total/page_size))
        page = min(page,pages)
        rows = self.store.rows('SELECT t.id AS track_id,COALESCE(t.matched_title,t.title) AS title,'+
            state+' AS status,e.error,e.updated_at,e.result,e.metadata_pending'+base+where+
            ' ORDER BY t.id LIMIT ? OFFSET ?',(*params,page_size,(page-1)*page_size))
        for row in rows:
            row['analysis'] = json.loads(row.pop('result') or '{}')
            row['artist'] = row['analysis'].get('artist')
            row['metadata_pending'] = bool(row['metadata_pending'])
        engine = dict(self.engine)
        if not self.enabled:
            engine.update(status='disabled',message='Automatic analysis is disabled by AUDIO_ANALYSIS_ENABLED.')
        return {'enabled':self.enabled,'engine':engine,'counts':counts,'items':rows,
                'page':page,'page_size':page_size,'total':total,'pages':pages}
