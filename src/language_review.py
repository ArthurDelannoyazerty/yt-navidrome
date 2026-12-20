"""Paginated name review with durable decisions and serialized publication.

Discovery reads local tags and the existing MusicBrainz cache. One approval
freezes a set of exact per-file changes; the normal track worker publishes them
without downloading, changing identity, or claiming the whole library at once.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
import time
import uuid
from functools import lru_cache
from urllib.parse import quote, urlencode, urlsplit

from mutagen.oggopus import OggOpus
from mutagen import MutagenError

from audio_analysis import ELIGIBLE, TRACK_SELECT, safe_path
from common import utcnow
from language_review_proposals import ORIGINAL_FIELDS, build_proposals, review_row
from store import redact

STATUSES = ('waiting', 'approved', 'not_approved', 'processing', 'failed')
SCAN_PREFIX = 'language-review-scan:'
REVIEW_TAGS = frozenset(ORIGINAL_FIELDS) | frozenset(ORIGINAL_FIELDS.values())


class ScanChanged(ValueError):
    """Published tags changed while a read-only discovery pass was running."""


def file_version(path):
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


@lru_cache(maxsize=1024)
def _context_names(path, version):
    """Read only display names; cache by the actual local file revision."""
    audio = OggOpus(path)
    title = next(iter(audio.get('title', [])), '')
    artists = audio.get('artist') or audio.get('artists') or []
    return title[:1000], '; '.join(artists)[:1000]


def _external_source(url):
    try:
        parts = urlsplit(url or '')
        if (parts.scheme in ('http', 'https') and parts.hostname
                and not parts.username and not parts.password
                and not any(ch.isspace() or ord(ch) < 32 for ch in url)):
            return url
    except (ValueError, TypeError):
        pass
    return None


def _recording_url(mbid):
    try:
        return 'https://musicbrainz.org/recording/' + str(uuid.UUID(mbid))
    except (ValueError, TypeError, AttributeError):
        return None


def _page_context(con, user_id, rows):
    """One representative member per visible change, never the whole library.

    Prefer a currently available, MusicBrainz-identified member. Historical
    rows must not show a new recording that replaced the reviewed identity.
    """
    if not rows:
        return {}
    ids = [row['id'] for row in rows]
    marks = ','.join('?' for _ in ids)
    candidates = con.execute(f"""WITH ranked AS (
        SELECT m.change_id,t.id,t.user_id,t.title,t.matched_title,t.mbid,t.file_path,
            a.path AS asset_path,a.sha256 AS asset_sha,a.source_url AS asset_source_url,
            o.url AS current_url, (
                SELECT fallback.url FROM track_origins fallback
                WHERE fallback.track_id=t.id AND fallback.user_id=t.user_id
                ORDER BY fallback.last_download_at DESC,fallback.id LIMIT 1
            ) AS fallback_url,
            ROW_NUMBER() OVER (PARTITION BY m.change_id ORDER BY
                (t.health='AVAILABLE' AND a.path=t.file_path) DESC,
                (COALESCE(t.mbid,'')<>'') DESC,t.id) AS position
        FROM language_change_members m
        JOIN tracks t ON t.id=m.track_id AND t.user_id=m.user_id
        LEFT JOIN assets a ON a.id=t.current_asset_id AND a.track_id=t.id AND a.state='CURRENT'
        LEFT JOIN track_origins o ON o.id=t.current_origin_id AND o.track_id=t.id AND o.user_id=t.user_id
        WHERE m.user_id=? AND m.change_id IN ({marks}) AND m.mbid IS t.mbid
    ) SELECT * FROM ranked WHERE position=1""", (user_id, *ids)).fetchall()
    result = {}
    for track in candidates:
        title = track['matched_title'] or track['title']
        artist, thumbnail = '', None
        try:
            path = safe_path(track)
            actual_title, artist = _context_names(str(path), file_version(path))
            title = actual_title or title
            query = urlencode({'user_id': user_id, 'thumbnail': 'true',
                               'v': track['asset_sha'] or ''})
            thumbnail = '/api/tracks/' + quote(track['id'], safe='') + '/artwork/current/image?' + query
        except (OSError, ValueError, TypeError, EOFError, MutagenError):
            pass  # Context is optional; a missing file cannot break the review.
        result[track['change_id']] = {
            'title': title[:1000], 'artist': artist,
            'source_url': (_external_source(track['asset_source_url']) or
                           _external_source(track['current_url']) or
                           _external_source(track['fallback_url'])),
            'musicbrainz_url': _recording_url(track['mbid']),
            'thumbnail_url': thumbnail,
        }
    return result


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def proposal_key(proposal):
    return digest([proposal['user_id'], proposal['kind'], proposal['before'],
                   proposal['after'], proposal['members'][0]['track_id']
                   if proposal['kind'] == 'title' else None])


class LanguageReview:
    def __init__(self, store, catalogue):
        self.store, self.catalogue = store, catalogue
        self.wake = asyncio.Event()
        self.scans = {}
        self.closing = threading.Event()

    def scan_state(self, user_id):
        return self.store.setting(SCAN_PREFIX + user_id,
                                  {'state': 'idle', 'processed': 0, 'total': 0, 'error': None})

    def _progress(self, user_id, **values):
        self.store.set_setting(SCAN_PREFIX + user_id,
                               {**self.scan_state(user_id), **values, 'updated_at': utcnow()})

    def recover(self):
        self.closing.clear()
        for row in self.store.rows('SELECT key,value FROM settings WHERE key LIKE ?',
                                   (SCAN_PREFIX + '%',)):
            if json.loads(row['value']).get('state') == 'running':
                self._progress(row['key'][len(SCAN_PREFIX):], state='failed',
                               error='Refresh was interrupted. Refresh the list to resume.')
        self.reconcile()

    def scan(self, user_id, *, _attempt=0):
        """Build the complete library once; pagination never repeats discovery."""
        self.store.require_user(user_id)
        tracks = self.store.rows(TRACK_SELECT + ' WHERE t.user_id=? AND ' + ELIGIBLE +
                                 ' ORDER BY t.id', (user_id,))
        self._progress(user_id, state='running', processed=0, total=len(tracks), error=None,
                       skipped=0, conflicts=0)
        rows, snapshots, skipped = [], {}, 0
        try:
            with self.catalogue.db() as con:
                con.execute('BEGIN')
                for position, track in enumerate(tracks, 1):
                    if self.closing.is_set():
                        raise RuntimeError('Refresh was interrupted. Refresh the list to resume.')
                    try:
                        path = safe_path(track)
                        before = file_version(path)
                        audio = OggOpus(path)
                        # Do not retain thousands of embedded cover images in
                        # memory just to compare a handful of name fields.
                        tags = {key: list(audio[key]) for key in REVIEW_TAGS if key in audio}
                        if before != file_version(path):
                            raise ScanChanged('Audio changed during discovery')
                        rows.append(review_row(con, track, tags))
                        snapshots[track['id']] = (track['current_asset_id'], track['asset_sha'],
                            track['mbid'], track['release_id'], track['file_path'], before)
                    except ScanChanged:
                        raise
                    except (OSError, ValueError, EOFError, MutagenError):
                        skipped += 1
                    if position % 25 == 0:
                        self._progress(user_id, processed=position, skipped=skipped)
            conflicts = []
            proposals = build_proposals(rows, conflicts=conflicts)
            if self.closing.is_set():
                raise RuntimeError('Refresh was interrupted. Refresh the list to resume.')
            self.save_proposals(user_id, proposals, snapshots=snapshots)
            self._progress(user_id, state='complete', processed=len(tracks), skipped=skipped,
                           conflicts=len(conflicts), error=None)
            return proposals
        except Exception as exc:
            if isinstance(exc, ScanChanged) and _attempt < 2 and not self.closing.is_set():
                return self.scan(user_id, _attempt=_attempt + 1)
            self._progress(user_id, state='failed', error=redact(exc)[:2000])
            raise

    async def start_refresh(self, user_id):
        self.store.require_user(user_id)
        if self.closing.is_set():
            raise ValueError('The service is stopping')
        existing = self.scans.get(user_id)
        if existing and not existing.done():
            return self.scan_state(user_id)
        self._progress(user_id, state='running', processed=0, total=0, error=None)

        async def run():
            # Keep the instance lock until the scan thread has actually stopped.
            thread = asyncio.create_task(asyncio.to_thread(self.scan, user_id))
            try:
                await asyncio.shield(thread)
            except asyncio.CancelledError:
                await asyncio.gather(thread, return_exceptions=True)
                raise
            except Exception:
                pass  # The durable scan state exposes the error to the caller.
            finally:
                self.wake.set()

        self.scans[user_id] = asyncio.create_task(run(), name='language-review-scan-' + user_id)
        return self.scan_state(user_id)

    async def close(self):
        self.closing.set()
        await asyncio.gather(*self.scans.values(), return_exceptions=True)
        self.scans.clear()

    def save_proposals(self, user_id, proposals, *, snapshots=None):
        """Refresh pending membership while retaining approvals and rejections."""
        now = utcnow()
        with self.store.db() as con:
            con.execute('BEGIN IMMEDIATE')
            if snapshots is not None:
                track_ids = {member['track_id'] for proposal in proposals for member in proposal['members']}
                for track_id in track_ids:
                    track = con.execute(TRACK_SELECT + ' WHERE t.id=? AND t.user_id=? AND ' + ELIGIBLE,
                                        (track_id, user_id)).fetchone()
                    try:
                        current = (track['current_asset_id'], track['asset_sha'], track['mbid'],
                                   track['release_id'], track['file_path'], file_version(safe_path(track))) if track else None
                    except (ValueError, OSError):
                        current = None
                    if current is None or snapshots.get(track_id) != current:
                        raise ScanChanged('Music changed during refresh. Refresh the list again.')
            con.execute("UPDATE language_changes SET present=0 WHERE user_id=? AND current=1 "
                        "AND status IN ('waiting','not_approved','failed')", (user_id,))
            for proposal in proposals:
                if proposal['user_id'] != user_id:
                    raise ValueError('A language proposal belongs to another library')
                key = proposal_key(proposal)
                members = sorted(proposal['members'], key=lambda member: member['track_id'])
                revision = digest([key, members])
                existing = con.execute('SELECT * FROM language_changes WHERE user_id=? '
                                       'AND group_key=? AND current=1', (user_id, key)).fetchone()
                if existing and existing['status'] == 'processing':
                    continue  # An approval's scope is immutable once queued.
                if existing and existing['status'] == 'approved':
                    # Previously approved tracks may have been reverted or new
                    # matching music imported. They require a new decision.
                    con.execute('UPDATE language_changes SET current=0 WHERE id=?', (existing['id'],))
                    existing = None
                if existing:
                    change_id = existing['id']
                    if existing['status'] == 'failed':
                        applied = {row['track_id'] for row in con.execute(
                            "SELECT track_id FROM language_change_members WHERE change_id=? AND status='applied'",
                            (change_id,))}
                        members = [member for member in members if member['track_id'] not in applied]
                        # Rebuilt evidence may fix a failed field, but never
                        # re-execute members that already succeeded.
                    else:
                        con.execute('DELETE FROM language_change_members WHERE change_id=?', (change_id,))
                    con.execute('UPDATE language_changes SET present=1,revision=?,updated_at=? WHERE id=?',
                                (revision, now, change_id))
                else:
                    change_id = uuid.uuid4().hex
                    con.execute('''INSERT INTO language_changes
                        (id,user_id,group_key,kind,before_name,after_name,revision,created_at,updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?)''',
                        (change_id, user_id, key, proposal['kind'], proposal['before'],
                         proposal['after'], revision, now, now))
                for member in members:
                    previous = con.execute('SELECT id FROM language_change_members WHERE change_id=? AND track_id=?',
                                           (change_id, member['track_id'])).fetchone()
                    if previous:
                        # Keep the original job link: retry may reset only the
                        # failed track operation owned by this member.
                        con.execute('''UPDATE language_change_members SET fields=?,asset_id=?,mbid=?,release_id=?,
                            updated_at=? WHERE id=?''', (encoded(member['fields']), member['asset_id'],
                            member.get('mbid'), member.get('release_id'), now, previous['id']))
                        continue
                    con.execute('''INSERT INTO language_change_members
                        (id,change_id,track_id,user_id,fields,asset_id,mbid,release_id,status,updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?)''',
                        (uuid.uuid4().hex, change_id, member['track_id'], user_id,
                         encoded(member['fields']), member['asset_id'], member.get('mbid'),
                         member.get('release_id'), 'failed' if existing and
                         existing['status'] == 'failed' else 'waiting', now))
                con.execute('''UPDATE language_changes SET track_count=(SELECT COUNT(*)
                    FROM language_change_members WHERE change_id=?) WHERE id=?''', (change_id, change_id))

    def page(self, user_id, *, status='waiting', page=1, page_size=50, q=''):
        self.store.require_user(user_id)
        status = 'waiting' if status == 'to_select' else status
        if status not in STATUSES or page < 1 or not 1 <= page_size <= 200:
            raise ValueError('Invalid language review filter or pagination')
        query = str(q).strip()[:200]
        where = "user_id=? AND (status!='waiting' OR (current=1 AND present=1))"
        args = [user_id]
        if query:
            pattern = '%' + query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            where += " AND (before_name LIKE ? ESCAPE '\\' OR after_name LIKE ? ESCAPE '\\')"
            args.extend((pattern, pattern))
        with self.store.db() as con:
            counts = {name: 0 for name in STATUSES}
            counts.update({row['status']: row['n'] for row in con.execute(
                'SELECT status,COUNT(*) AS n FROM language_changes WHERE ' + where + ' GROUP BY status', args)})
            total = counts[status]
            pages = max(1, math.ceil(total / page_size))
            page = min(page, pages)
            rows = con.execute('''SELECT id,kind,before_name AS before,after_name AS after,
                track_count,status,error,updated_at,revision,present,current FROM language_changes WHERE '''
                + where + ' AND status=? ORDER BY created_at,id LIMIT ? OFFSET ?',
                [*args, status, page_size, (page - 1) * page_size]).fetchall()
            context = _page_context(con, user_id, rows)
        return {'items': [dict(row) | {'track': context.get(row['id'])} for row in rows], 'counts': counts, 'total': total,
                'page': page, 'page_size': page_size, 'pages': pages, 'scan': self.scan_state(user_id)}

    def decide(self, user_id, change_id, revision, action):
        self.store.require_user(user_id)
        if action not in ('approve', 'reject', 'retry'):
            raise ValueError('Unknown language decision')
        with self.store.db() as con:
            con.execute('BEGIN IMMEDIATE')
            change = con.execute('SELECT * FROM language_changes WHERE id=? AND user_id=?',
                                 (change_id, user_id)).fetchone()
            if not change:
                raise LookupError('Name change not found in this library')
            if change['revision'] != revision:
                raise ValueError('This change has been refreshed. Review the current list and try again.')
            if action == 'approve' and change['status'] in ('processing', 'approved'):
                return {'status': change['status'], 'track_count': change['track_count']}
            allowed = {'approve': ('waiting', 'not_approved'), 'reject': ('waiting', 'not_approved'),
                       'retry': ('failed',)}
            if change['status'] not in allowed[action] or not change['current'] or not change['present']:
                raise ValueError('This change is no longer available for that decision. Refresh the list.')
            now = utcnow()
            if action == 'retry':
                if con.execute("""SELECT 1 FROM language_change_members m JOIN jobs j ON j.id=m.job_id
                    WHERE m.change_id=? AND j.state IN ('PENDING','RUNNING') LIMIT 1""", (change_id,)).fetchone():
                    raise ValueError('This change is still finishing its current operation. Try again shortly.')
                # Only release a failed operation owned by this exact member;
                # never reset a user's stop or another failed library action.
                for member in con.execute("SELECT * FROM language_change_members WHERE change_id=? AND status='failed'",
                                          (change_id,)).fetchall():
                    job = con.execute('SELECT * FROM jobs WHERE id=?', (member['job_id'],)).fetchone()
                    if job and job['state'] == 'FAILED':
                        payload = json.loads(job['payload'])
                        if payload.get('member_id') == member['id'] and payload.get('mode') == 'language_change':
                            con.execute("""UPDATE tracks SET operation_state='IDLE',operation_kind=NULL,
                                operation_error=NULL,updated_at=? WHERE id=? AND user_id=?
                                AND operation_state='FAILED' AND operation_kind='LANGUAGE_CHANGE'
                                AND NOT EXISTS(SELECT 1 FROM jobs WHERE kind='track' AND target=? AND id>?)""",
                                (now, member['track_id'], user_id, member['track_id'], job['id']))
                con.execute("UPDATE language_change_members SET status='waiting',job_id=NULL,error=NULL,updated_at=? "
                            "WHERE change_id=? AND status='failed'", (now, change_id))
            target = 'not_approved' if action == 'reject' else 'processing'
            con.execute('UPDATE language_changes SET status=?,error=NULL,updated_at=? WHERE id=?',
                        (target, now, change_id))
        return {'status': target, 'track_count': change['track_count']}

    @staticmethod
    def _aggregate(con):
        for change in con.execute("SELECT id,track_count FROM language_changes WHERE status='processing'").fetchall():
            members = con.execute('''SELECT m.status,m.error,j.state AS job_state
                FROM language_change_members m LEFT JOIN jobs j ON j.id=m.job_id WHERE m.change_id=?''',
                                  (change['id'],)).fetchall()
            if any(row['status'] in ('waiting', 'processing') or row['job_state'] in ('PENDING', 'RUNNING')
                   for row in members):
                error = next((row['error'] for row in members if row['error']), None)
                con.execute('UPDATE language_changes SET error=? WHERE id=?', (error, change['id']))
                continue
            failures = [row['error'] for row in members if row['status'] == 'failed']
            missing = len(members) < change['track_count']
            target = 'failed' if failures or missing or not members else 'approved'
            error = (next((value for value in failures if value), 'Some tracks could not be updated.')
                     if failures else 'Some reviewed tracks were removed.' if missing or not members else None)
            con.execute('UPDATE language_changes SET status=?,error=?,updated_at=? WHERE id=?',
                        (target, error, utcnow(), change['id']))

    def reconcile(self):
        with self.store.db() as con:
            # A change can still need aggregation after its last member finished or was removed.
            if not con.execute("""SELECT 1 FROM language_changes WHERE status='processing'
                UNION ALL SELECT 1 FROM language_change_members WHERE status='processing' LIMIT 1""").fetchone():
                return
            con.execute('BEGIN IMMEDIATE')
            for member in con.execute("""SELECT m.id,j.state,j.error FROM language_change_members m
                LEFT JOIN jobs j ON j.id=m.job_id WHERE m.status='processing'""").fetchall():
                if member['state'] in ('PENDING', 'RUNNING'):
                    continue
                # Applied members are committed with their publication receipt.
                # A DONE job alone does not establish that it wrote these tags.
                error = member['error'] or ('Processing was cancelled.' if member['state'] == 'CANCELLED'
                                           else 'Processing ended without a completed publication.')
                con.execute("UPDATE language_change_members SET status='failed',error=?,updated_at=? WHERE id=?",
                            (redact(error)[:2000], utcnow(), member['id']))
            self._aggregate(con)

    def _fields_for_dispatch(self, con, member, change, track):
        """Compose independent approved artists, never silently accept edits.

        Only a chain of completed Language publications may explain a changed
        shared credit. External edits still fail the exact-before check.
        """
        fields = json.loads(member['fields'])
        audio = OggOpus(safe_path(track))
        tags = {key: list(audio[key]) for key in REVIEW_TAGS if key in audio}
        changed = [field for field, diff in fields.items()
                   if tags.get(field, []) not in (diff['before'], diff['after'])]
        if not changed:
            return fields
        prior = [json.loads(row['fields']) for row in con.execute("""SELECT fields
            FROM language_change_members WHERE track_id=? AND asset_id=? AND status='applied'
            AND mbid IS ? AND release_id IS ? AND id!=?""",
            (member['track_id'], member['asset_id'], member['mbid'], member['release_id'], member['id']))]
        for field in changed:
            reachable = {encoded(fields[field]['before'])}
            remaining = [entry[field] for entry in prior if field in entry]
            for _ in range(len(remaining)):
                found = {encoded(diff['after']) for diff in remaining if encoded(diff['before']) in reachable}
                if found.issubset(reachable):
                    break
                reachable.update(found)
            if encoded(tags.get(field, [])) not in reachable:
                raise ValueError(f'{field} changed since review; refresh the list before retrying.')
        from language_review_proposals import member_for_change
        with self.catalogue.db() as cache:
            row = review_row(cache, track, tags)
        refreshed = member_for_change(row, kind=change['kind'], before=change['before_name'], after=change['after_name'])
        for field in changed:
            replacement = (refreshed or {}).get('fields', {}).get(field)
            if not replacement or (field.startswith('ORIGINAL') and replacement['after'] != fields[field]['after']):
                raise ValueError(f'{field} changed since review; refresh the list before retrying.')
            fields[field] = replacement
        return fields

    def dispatch(self):
        self.reconcile()
        with self.store.db() as con:
            waiting = """FROM language_change_members m JOIN language_changes c ON c.id=m.change_id
                WHERE m.status='waiting' AND c.status='processing'"""
            if not con.execute("SELECT 1 " + waiting + " LIMIT 1").fetchone():
                return False
            con.execute('BEGIN IMMEDIATE')
            active = con.execute("SELECT state,not_before FROM jobs WHERE kind='track' "
                                 "AND state IN ('PENDING','RUNNING') "
                                 "AND json_extract(payload,'$.mode')='language_change'").fetchall()
            # One runnable name job at a time; a deferred post-publication
            # synchronization must not block every other library. Bound the
            # number of temporarily reserved files during a wider outage.
            if len(active) >= 8 or any(job['state'] == 'RUNNING' or job['not_before'] <= time.time()
                                       for job in active):
                return False
            candidates = con.execute("SELECT m.* " + waiting + " ORDER BY c.updated_at,c.id,m.id").fetchall()
            for member in candidates:
                track = con.execute(TRACK_SELECT + ' WHERE t.id=? AND t.user_id=? AND ' + ELIGIBLE,
                                    (member['track_id'], member['user_id'])).fetchone()
                try:
                    if (not track or track['current_asset_id'] != member['asset_id']
                            or track['mbid'] != member['mbid'] or track['release_id'] != member['release_id']):
                        raise ValueError('The reviewed track identity or audio asset changed. Refresh the list.')
                    if track['operation_state'] in ('QUEUED', 'RUNNING', 'DEFERRED'):
                        continue
                    if track['operation_state'] != 'IDLE':
                        raise ValueError('Resolve the existing track operation before retrying this change.')
                    change = con.execute('SELECT * FROM language_changes WHERE id=?', (member['change_id'],)).fetchone()
                    fields = self._fields_for_dispatch(con, member, change, dict(track))
                    payload = {'mode': 'language_change', 'operation': uuid.uuid4().hex,
                               'change_id': member['change_id'], 'member_id': member['id'], 'fields': fields,
                               'asset_id': member['asset_id'], 'mbid': member['mbid'], 'release_id': member['release_id']}
                    try:
                        queued = self.store.enqueue('track', member['track_id'], member['user_id'], payload, con=con)
                    except ValueError:
                        continue  # Album/source maintenance temporarily owns it.
                    if not queued:
                        continue
                    job_id = con.execute("SELECT id FROM jobs WHERE kind='track' AND target=? AND state='PENDING'",
                                         (member['track_id'],)).fetchone()['id']
                    now = utcnow()
                    con.execute("""UPDATE language_change_members SET fields=?,status='processing',job_id=?,
                        error=NULL,updated_at=? WHERE id=?""", (encoded(fields), job_id, now, member['id']))
                    con.execute("""UPDATE tracks SET operation_state='QUEUED',operation_kind='LANGUAGE_CHANGE',
                        operation_error=NULL,updated_at=? WHERE id=?""", (now, member['track_id']))
                    return True
                except (ValueError, OSError, EOFError, MutagenError) as exc:
                    con.execute("UPDATE language_change_members SET status='failed',error=?,updated_at=? WHERE id=?",
                                (redact(exc)[:2000], utcnow(), member['id']))
            self._aggregate(con)
        return False

    async def work(self, stopping):
        while not stopping.is_set():
            self.wake.clear()
            # Dispatch is short, but join its thread on shutdown before the
            # instance lock is released or another replica can claim the DB.
            task = asyncio.create_task(asyncio.to_thread(self.dispatch))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise
            except Exception as exc:
                self.store.event('ERROR', 'Language review worker: ' + redact(exc), target='language-review')
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except TimeoutError:
                pass
