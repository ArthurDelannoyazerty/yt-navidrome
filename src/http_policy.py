"""Conservative request spacing, bounded retries, Retry-After and daily quota handling.

Installed only in provider/metadata processes, never in the working yt-dlp downloader.
"""
from __future__ import annotations

import os
import random
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

from store import Store
from state_machines import cooldown_state


MUSICBRAINZ_INTERACTIVE = 0
MUSICBRAINZ_BACKGROUND = 10
_musicbrainz_priority = ContextVar("musicbrainz_priority", default=None)


class MusicBrainzPriority:
    """One coalesced request can become interactive while waiting for a slot."""

    def __init__(self, value=MUSICBRAINZ_BACKGROUND):
        self.value = value
        self.id = uuid.uuid4().hex

    def promote(self, store):
        self.value = MUSICBRAINZ_INTERACTIVE
        # A foreground caller may join a background cache fetch that is already
        # queued in another thread. Promote that exact request, without a second
        # provider call or cancellation of the durable background work.
        store.execute("UPDATE musicbrainz_waiters SET priority=? WHERE request_id=?",
                      (self.value, self.id))


@contextmanager
def musicbrainz_priority(priority):
    """Copied by asyncio.to_thread; does not affect unrelated async requests."""
    token = _musicbrainz_priority.set(priority)
    try:
        yield
    finally:
        _musicbrainz_priority.reset(token)


class ApiDeferred(requests.RequestException):
    def __init__(self, message: str, *, retry_at: float | None = None):
        super().__init__(message)
        self.retry_at = retry_at


def retry_delay(value: str | None, now=None) -> float:
    if not value:
        return 0
    try:
        return max(0, float(value))
    except ValueError:
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - (time.time() if now is None else now))
        except (TypeError, ValueError, OverflowError):
            return 0


def is_shared_musicbrainz_wait(message: str) -> bool:
    """True only for request-slot contention, never for actual HTTP failures.

    Beets may combine multiple deferred plugin messages with semicolons.
    A mixed HTTP 503 and slot-wait report must keep the normal failure backoff.
    """
    parts = [part.strip() for part in str(message).split(";")]
    return bool(parts) and all(
        part == "musicbrainz.org: waiting for shared provider cooldown"
        for part in parts
    )


def is_musicbrainz_transient(message: str) -> bool:
    """Recognize *only* shared MusicBrainz waits and temporary provider failures.

    Beets combines individual plugin failures with semicolons, and a single
    HTTP 503 also has a semicolon-delimited explanatory suffix. Order must not
    change whether the failure consumes a track's exponential retry budget.
    Reject mixed unrelated failures so we don't hide permanent errors.
    """
    parts = [part.strip() for part in str(message).split(";") if part.strip()]
    transient = {
        "musicbrainz.org: waiting for shared provider cooldown",
        "musicbrainz.org: connection failed after three attempts",
        *(f"musicbrainz.org: HTTP {code}"
          for code in (429, 500, 502, 503, 504, 520, 521, 522, 523, 524)),
    }
    explanations = {"automatic attempts exhausted or long provider cooldown"}
    return bool(parts) and any(part in transient for part in parts) and all(
        part in transient or part in explanations for part in parts
    )


class HttpPolicy:
    def __init__(self, store: Store, report=None, *, due_slots=False):
        self.store = store
        self.due_slots = due_slots
        self.report = report or (lambda level, text: store.event(level, text))
        self.failures = []
        self.deferred_failures = []
        self.deferred_until = 0.0
        self.musicbrainz_priority = _musicbrainz_priority.get() or MusicBrainzPriority()

    def _defer(self, message: str, retry_at: float | None = None):
        retry_at = float(retry_at or (time.time() + 60))
        self.deferred_failures.append(message)
        self.deferred_until = max(self.deferred_until, retry_at)
        return ApiDeferred(message, retry_at=retry_at)

    def _budget(self):
        pacific = datetime.now(ZoneInfo("America/Los_Angeles"))
        day = pacific.date().isoformat()
        limit = int(os.getenv("YT_DAILY_BUDGET", "9000"))
        with self.store.db() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT used FROM quota WHERE day=?", (day,)).fetchone()
            if row and row[0] >= limit:
                reset = (pacific + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                raise self._defer(
                    f"Local daily API budget ({limit} units) exhausted; "
                    "retry after Pacific midnight",
                    reset.timestamp(),
                )
            con.execute("INSERT INTO quota VALUES (?,1) ON CONFLICT(day) DO UPDATE SET used=used+1", (day,))

    def _musicbrainz_slot(self):
        """Reserve only a due slot, shared with UI searches and beets processes.

        Live searches take the next due slot before ingestion/catalogue work.
        SQLite waiters cover isolated beets processes as well as UI threads.
        They expire after a crash, and are removed on success or deferral. No
        transaction is held during sleep, provider I/O or retry backoff.

        Reserve no future slots: cancelled UI requests cannot extend the host
        clock. Always recheck Retry-After, including after a priority promotion.
        """
        started = time.monotonic()
        waiter = uuid.uuid4().hex
        requested_at = time.time()
        waiting = True
        try:
            while True:
                claimed = False
                with self.store.db() as con:
                    con.execute("BEGIN IMMEDIATE")
                    # Writer contention may have delayed BEGIN. Base spacing
                    # on the actual lock-acquisition time, not an earlier read.
                    now = time.time()
                    con.execute("DELETE FROM musicbrainz_waiters WHERE expires_at<=?", (now,))
                    con.execute("""INSERT INTO musicbrainz_waiters VALUES (?,?,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET
                        priority=excluded.priority,expires_at=excluded.expires_at""",
                        (waiter, self.musicbrainz_priority.id, self.musicbrainz_priority.value,
                         requested_at, now + 10))
                    row = con.execute("SELECT next_at FROM api_clock WHERE host='musicbrainz.org'").fetchone()
                    wait = max(0, (row[0] if row else now) - now)
                    first = con.execute("""SELECT id FROM musicbrainz_waiters
                        ORDER BY priority,requested_at,id LIMIT 1""").fetchone()
                    if first[0] == waiter and cooldown_state(now + wait, now) == "READY":
                        con.execute("INSERT INTO api_clock VALUES ('musicbrainz.org',?) "
                                    "ON CONFLICT(host) DO UPDATE SET next_at=excluded.next_at", (now + 1.1,))
                        con.execute("DELETE FROM musicbrainz_waiters WHERE id=?", (waiter,))
                        claimed = True
                if claimed:
                    waiting = False
                    return
                if wait > 5 or time.monotonic() - started > 5:
                    raise self._defer("musicbrainz.org: waiting for shared provider cooldown",
                                      now + max(wait, 1.1))
                # If a higher-priority waiter has not claimed a ready slot yet,
                # yield briefly instead of spinning or pushing the clock ahead.
                time.sleep(wait if wait else 0.05)
        finally:
            if waiting:
                self.store.execute("DELETE FROM musicbrainz_waiters WHERE id=?", (waiter,))

    def _due_slot(self, host, interval):
        """Concurrent cover readers reserve only a due slot.

        Recheck the shared cooldown after every sleep. Reserving future slots
        would let queued readers run through a newly received Retry-After.
        """
        deadline = time.monotonic() + 5.0
        while True:
            with self.store.db() as con:
                con.execute("BEGIN IMMEDIATE")
                now = time.time()
                row = con.execute("SELECT next_at FROM api_clock WHERE host=?", (host,)).fetchone()
                wait = max(0.0, float(row[0]) - now) if row else 0.0
                if wait == 0:
                    con.execute("INSERT INTO api_clock VALUES (?,?) ON CONFLICT(host) DO UPDATE SET next_at=excluded.next_at",
                                (host, now + interval))
                    return
            if wait > 5 or time.monotonic() + wait > deadline:
                raise self._defer(f"{host}: waiting for provider cooldown", now + max(wait, interval))
            time.sleep(wait)

    def send(self, original, session, request, **kwargs):
        host = urlsplit(request.url).hostname or "unknown"
        interval = 0.4 if host == "api.acoustid.org" else 1.1
        kwargs.setdefault("timeout", (10, 30))
        # Some plugin adapters compress/mutate the prepared request in send().
        # Restore the original payload for each retry rather than compressing twice.
        body, headers = request.body, request.headers.copy()
        for attempt in range(3):
            if host == "musicbrainz.org":
                self._musicbrainz_slot()
                wait = 0
            elif self.due_slots:
                self._due_slot(host, interval)
                wait = 0
            else:
                wait = self.store.reserve_api(host, interval)
            # Normal API spacing (1.1s/0.4s) can wait inline. Longer shared
            # cooldowns should release the single ingestion worker to other jobs.
            if wait > 5:
                message = f"{host}: waiting for provider cooldown ({wait:.0f}s remaining); job deferred"
                raise self._defer(message, time.time() + wait)
            if wait:
                time.sleep(wait)
            if host == "www.googleapis.com":
                self._budget()
            # Each network attempt must pass through this policy, not a hidden adapter retry.
            from urllib3.util.retry import Retry
            session.get_adapter(request.url).max_retries = Retry(total=0)
            request.body = body
            request.headers = headers.copy()
            try:
                response = original(session, request, **kwargs)
            except requests.RequestException as exc:
                self.report("ERROR", f"{host}: request failed ({type(exc).__name__}), attempt {attempt + 1}/3")
                if attempt == 2:
                    message = f"{host}: connection failed after three attempts"
                    raise self._defer(message, time.time() + 60) from exc
                time.sleep(2 ** (attempt + 1) + random.random())
                continue
            status = response.status_code
            reason = ""
            if host == "api.acoustid.org" and status == 200:
                try:
                    data = response.json()
                    if data.get("status") == "error":
                        reason = data.get("error", {}).get("message", "AcoustID lookup failed")
                        self.failures.append(f"{host}: {reason}")
                        self.report("ERROR", f"{host}: {reason}")
                except (ValueError, AttributeError):
                    pass
            if host == "www.googleapis.com" and status >= 400:
                try:
                    errors = response.json().get("error", {}).get("errors", [])
                    reason = errors[0].get("reason", "") if errors else ""
                except (ValueError, AttributeError):
                    pass
            if reason in {"quotaExceeded", "dailyLimitExceeded"}:
                now = datetime.now(ZoneInfo("America/Los_Angeles"))
                reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                self.store.defer_api(host, reset.timestamp())
                response.close()
                raise self._defer(
                    "Provider daily quota exhausted; paused until the next Pacific midnight",
                    reset.timestamp(),
                )
            if host == "api.spotify.com" and status == 429:
                try:
                    value = response.json()
                    quota_reason = value.get("error", {}).get("reason") or value.get("reason")
                except (ValueError, AttributeError):
                    quota_reason = None
                if quota_reason == "QUOTA_EXCEEDED":
                    # Spotify developer-account quota is shared across Client IDs.
                    # This is a retry cooldown, not an assumed provider reset time.
                    delay = max(3600.0, retry_delay(response.headers.get("Retry-After")))
                    retry_at = time.time() + delay
                    self.store.defer_api(host, retry_at)
                    response.close()
                    raise self._defer(
                        "Spotify developer-account quota exhausted; source synchronization paused. "
                        "Other apps on that Spotify developer account share the quota.", retry_at,
                    )
            # A Cloudflare 524 is an upstream origin-read timeout, not a
            # malformed recording. Keep it retryable just like 502/503/504.
            transient = status in {429, 500, 502, 503, 504, 520, 521, 522, 523, 524} or reason in {"rateLimitExceeded", "userRateLimitExceeded"}
            if not transient:
                if status >= 400 and status != 404:
                    self.report("ERROR", f"{host}: HTTP {status} {reason}".rstrip())
                    self.failures.append(f"{host}: HTTP {status}")
                return response
            delay = max(retry_delay(response.headers.get("Retry-After")), 2 ** (attempt + 1) + random.random())
            mb_503 = host == "musicbrainz.org" and status == 503
            if mb_503:
                # MusicBrainz uses HTTP 503 for IP/application/global throttling,
                # often without Retry-After. Do not probe again after only 2s
                # when the whole provider is already under pressure.
                delay = max(delay, 5.0 * (2 ** attempt))
            if status == 524:
                # Cloudflare already waited up to ~125s for the remote origin.
                # Repeating that same slow request immediately would block
                # the metadata worker again without useful new information.
                delay = max(delay, 120.0)
            self.store.defer_api(host, time.time() + delay)
            defer = attempt == 2 or delay > 60 or (mb_503 and attempt >= 1)
            level = "WARNING" if mb_503 and not defer else "ERROR"
            self.report(level, f"{host}: HTTP {status}; attempt {attempt + 1}/3, cooldown {delay:.1f}s")
            response.close()
            if defer:
                # Preserve the *actual* 503 in the durable retry reason. Otherwise
                # the next slot check turns the failure into a misleading "waiting"
                # error, allowing repeated provider failures to masquerade as
                # harmless slot contention.
                message = f"{host}: HTTP {status}; automatic attempts exhausted or long provider cooldown"
                retry_at = time.time() + max(delay, 60)
                self.store.defer_api(host, retry_at)
                raise self._defer(message, retry_at)
        raise AssertionError("Unreachable")

    def install(self):
        # Scoped to the short-lived beets process. All its requests-based plugins share
        # the persistent host clock; internal adapter retries are disabled below.
        original = requests.sessions.Session.send
        policy = self

        def guarded(session, request, **kwargs):
            return policy.send(original, session, request, **kwargs)

        requests.sessions.Session.send = guarded

    def get_json(self, endpoint, *, params, headers):
        session = requests.Session()
        request = requests.Request("GET", endpoint, params=params, headers=headers)
        prepared = session.prepare_request(request)
        try:
            response = self.send(requests.sessions.Session.send, session, prepared, timeout=(10, 30))
            if not response.ok:
                try:
                    detail = response.json().get("error", {}).get("message", "Request rejected")
                except (ValueError, AttributeError):
                    detail = "Request rejected"
                raise ApiDeferred(f"Source API HTTP {response.status_code}: {detail}")
            return response.json()
        finally:
            session.close()
