"""Live MusicBrainz work wins the next shared slot without losing cache jobs."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import multiprocessing
import threading
import time
from types import SimpleNamespace

import pytest
import requests

import http_policy
from http_policy import (ApiDeferred, HttpPolicy, MusicBrainzPriority,
                         MUSICBRAINZ_BACKGROUND, MUSICBRAINZ_INTERACTIVE,
                         musicbrainz_priority)
from musicbrainz_search import MusicBrainzSearch
from store import Store


def test_existing_database_gets_priority_gate_without_resetting_cooldowns(db):
    db.defer_api("musicbrainz.org", time.time() + 120)
    cooldown = db.one("SELECT next_at FROM api_clock WHERE host='musicbrainz.org'")["next_at"]
    db.execute("DROP TABLE musicbrainz_waiters")
    reopened = Store(db.path)
    reopened.init()
    assert reopened.one("SELECT COUNT(*) AS n FROM musicbrainz_waiters")["n"] == 0
    assert reopened.one("SELECT next_at FROM api_clock WHERE host='musicbrainz.org'")["next_at"] == cooldown


def test_slot_spacing_uses_time_after_database_writer_contention(db, monkeypatch):
    clock = [1000.0]
    entering = threading.Event()
    original_db = db.db

    @contextmanager
    def competing_connection():
        with original_db() as con:
            entering.set()
            yield con

    monkeypatch.setattr(http_policy, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=time.monotonic,
        sleep=lambda delay: pytest.fail("The host slot is ready once the database lock is acquired")))
    with original_db() as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        blocker.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(db, "db", competing_connection)
        attempt = pool.submit(HttpPolicy(db)._musicbrainz_slot)
        try:
            assert entering.wait(10)
            # The request arrived at 1000 but cannot reserve until 1005.
            clock[0] = 1005.0
        finally:
            blocker.commit()
        attempt.result(timeout=10)
    assert db.one("SELECT next_at FROM api_clock WHERE host='musicbrainz.org'")["next_at"] == 1006.1


def _background_process(path, clock, waiting, resume, yielded, finish, result):
    """Use a real separate process, but control time/CPU order deterministically."""
    sleeps = 0

    def sleep(delay):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            waiting.set()
            assert resume.wait(10)
        else:
            yielded.set()
            assert finish.wait(10)

    http_policy.time = SimpleNamespace(
        time=lambda: clock.value, monotonic=time.monotonic, sleep=sleep)
    try:
        HttpPolicy(Store(path))._musicbrainz_slot()
        result.put(clock.value)
    except BaseException as exc:
        result.put(repr(exc))


def test_live_search_takes_next_slot_before_existing_beets_process(db, monkeypatch):
    ctx = multiprocessing.get_context("spawn")
    clock = ctx.Value("d", 1000.0)
    waiting, resume, yielded, finish = (ctx.Event() for _ in range(4))
    result = ctx.Queue()
    db.defer_api("musicbrainz.org", 1001.1)
    process = ctx.Process(target=_background_process,
                          args=(db.path, clock, waiting, resume, yielded, finish, result))
    process.start()
    try:
        assert waiting.wait(10), "Background process must be registered before live search"

        def foreground_sleep(delay):
            clock.value += delay
            # Give the older background process the first chance at the due
            # slot. It must yield because a live waiter is now registered.
            resume.set()
            assert yielded.wait(10)

        monkeypatch.setattr(http_policy, "time", SimpleNamespace(
            time=lambda: clock.value, monotonic=time.monotonic, sleep=foreground_sleep))
        with musicbrainz_priority(MusicBrainzPriority(MUSICBRAINZ_INTERACTIVE)):
            HttpPolicy(Store(db.path))._musicbrainz_slot()
        live_at = clock.value
        assert live_at == pytest.approx(1001.1)
        assert db.one("SELECT COUNT(*) AS n FROM musicbrainz_waiters")["n"] == 1
        clock.value += 1.1
        finish.set()
        background_at = result.get(timeout=10)
        assert isinstance(background_at, float), background_at
        assert background_at - live_at >= 1.099
        process.join(timeout=10)
        assert process.exitcode == 0
        assert db.one("SELECT COUNT(*) AS n FROM musicbrainz_waiters")["n"] == 0
    finally:
        resume.set()
        finish.set()
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)
        result.close()


def test_expired_waiter_cannot_block_background_after_crash(db, monkeypatch):
    monkeypatch.setattr(http_policy, "time", SimpleNamespace(
        time=lambda: 1000.0, monotonic=time.monotonic,
        sleep=lambda delay: pytest.fail("Expired live demand must not delay background work")))
    db.execute("INSERT INTO musicbrainz_waiters VALUES (?,?,?,?,?)",
               ("crashed", "crashed-request", MUSICBRAINZ_INTERACTIVE, 900, 999))
    HttpPolicy(db)._musicbrainz_slot()
    assert db.one("SELECT COUNT(*) AS n FROM musicbrainz_waiters")["n"] == 0


def test_interactive_priority_never_bypasses_shared_retry_after(db, monkeypatch):
    monkeypatch.setattr(http_policy, "time", SimpleNamespace(
        time=lambda: 1000.0, monotonic=time.monotonic,
        sleep=lambda delay: pytest.fail("Long provider cooldown must defer promptly")))
    db.defer_api("musicbrainz.org", 4600)
    with musicbrainz_priority(MusicBrainzPriority(MUSICBRAINZ_INTERACTIVE)):
        with pytest.raises(ApiDeferred) as exc:
            HttpPolicy(db)._musicbrainz_slot()
    assert exc.value.retry_at == 4600
    assert db.one("SELECT next_at FROM api_clock WHERE host='musicbrainz.org'")["next_at"] == 4600
    assert db.one("SELECT COUNT(*) AS n FROM musicbrainz_waiters")["n"] == 0


def test_interrupted_slot_wait_removes_priority_lease(db, monkeypatch):
    def interrupted(delay):
        raise KeyboardInterrupt()

    monkeypatch.setattr(http_policy, "time", SimpleNamespace(
        time=lambda: 1000.0, monotonic=time.monotonic, sleep=interrupted))
    db.defer_api("musicbrainz.org", 1001.1)
    with musicbrainz_priority(MusicBrainzPriority(MUSICBRAINZ_INTERACTIVE)):
        with pytest.raises(KeyboardInterrupt):
            HttpPolicy(db)._musicbrainz_slot()
    assert db.one("SELECT COUNT(*) AS n FROM musicbrainz_waiters")["n"] == 0
    assert db.one("SELECT next_at FROM api_clock WHERE host='musicbrainz.org'")["next_at"] == 1001.1


def test_joined_background_fetch_is_promoted_and_keeps_one_provider_request(db, monkeypatch):
    searcher = MusicBrainzSearch(db)
    started, release = threading.Event(), threading.Event()
    priorities = []

    def request(*args):
        priority = HttpPolicy(db).musicbrainz_priority
        priorities.append(priority)
        db.execute("INSERT INTO musicbrainz_waiters VALUES (?,?,?,?,?)",
                   ("test-fetch", priority.id, priority.value, time.time(), time.time() + 10))
        started.set()
        assert release.wait(10)
        db.execute("DELETE FROM musicbrainz_waiters WHERE id='test-fetch'")
        return {"items": [], "total": 0}

    monkeypatch.setattr(searcher, "request", request)

    async def run():
        background = asyncio.create_task(searcher.search(title="Song", background=True))
        assert await asyncio.to_thread(started.wait, 10)
        assert priorities[0].value == MUSICBRAINZ_BACKGROUND
        live = asyncio.create_task(searcher.search(title="Song"))
        try:
            async def promoted():
                while True:
                    row = await asyncio.to_thread(db.one,
                        "SELECT priority FROM musicbrainz_waiters WHERE id='test-fetch'")
                    if row and row["priority"] == MUSICBRAINZ_INTERACTIVE:
                        return
                    await asyncio.sleep(0)

            await asyncio.wait_for(promoted(), 5)
        finally:
            release.set()
        first, second = await asyncio.gather(background, live)
        assert first == second
        assert len(priorities) == 1
        assert not searcher.pending and not searcher.pending_priority

    asyncio.run(run())


def test_background_cache_fetches_cannot_fill_live_concurrency_budget(db):
    searcher = MusicBrainzSearch(db)
    release = threading.Event()
    started = [threading.Event() for _ in range(4)]

    def background_request(index):
        started[index].set()
        assert release.wait(10)
        return {"background": index}

    async def run():
        background = [asyncio.create_task(searcher._cached(
            ("background", i), lambda index=i: background_request(index), interactive=False))
            for i in range(4)]
        try:
            assert all(await asyncio.gather(*(asyncio.to_thread(event.wait, 10) for event in started)))
            live = await searcher._cached(("live", 1), lambda: {"live": True})
            assert live == {"live": True}
            assert all(not task.done() for task in background)
        finally:
            release.set()
        assert await asyncio.gather(*background) == [{"background": i} for i in range(4)]

    asyncio.run(run())


def test_cancelled_live_waiter_preserves_shared_background_fetch(db, monkeypatch):
    searcher = MusicBrainzSearch(db)
    started, release = threading.Event(), threading.Event()
    calls = []

    def request(*args):
        priority = HttpPolicy(db).musicbrainz_priority
        calls.append(priority)
        started.set()
        assert release.wait(10)
        return {"items": [], "total": 0}

    monkeypatch.setattr(searcher, "request", request)

    async def run():
        background = asyncio.create_task(searcher.search(title="Song", background=True))
        assert await asyncio.to_thread(started.wait, 10)
        live = asyncio.create_task(searcher.search(title="Song"))
        try:
            async def joined():
                while calls[0].value != MUSICBRAINZ_INTERACTIVE:
                    await asyncio.sleep(0)
            await asyncio.wait_for(joined(), 5)
            live.cancel()
            with pytest.raises(asyncio.CancelledError):
                await live
            assert not background.done()
        finally:
            release.set()
        result = await background
        assert await searcher.search(title="Song") == result
        assert len(calls) == 1
        assert not searcher.pending and not searcher.pending_priority

    asyncio.run(run())


def test_background_retry_yields_shared_slot_to_live_search(db, monkeypatch):
    clock = [1000.0]
    background = HttpPolicy(db)
    live = MusicBrainzPriority(MUSICBRAINZ_INTERACTIVE)
    attempted = []

    def original(session, request, **kwargs):
        attempted.append((request.url, clock[0]))
        response = requests.Response()
        response.status_code = 503 if len(attempted) == 1 else 200
        response._content = b'{}'
        response._content_consumed = True
        return response

    def sleep(delay):
        clock[0] += delay
        if len(attempted) == 1:
            # Backoff has committed and released its SQLite transaction. A live
            # request can take the due slot before the background retry.
            with musicbrainz_priority(live):
                policy = HttpPolicy(Store(db.path))
                policy.send(original, requests.Session(), requests.Request(
                    "GET", "https://musicbrainz.org/ws/2/recording?live").prepare())

    monkeypatch.setattr(http_policy, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=time.monotonic, sleep=sleep))
    monkeypatch.setattr(http_policy.random, "random", lambda: 0)
    background.send(original, requests.Session(), requests.Request(
        "GET", "https://musicbrainz.org/ws/2/recording?background").prepare())
    assert [url.rsplit("?", 1)[1] for url, _ in attempted] == ["background", "live", "background"]
    assert attempted[1][1] - attempted[0][1] >= 5
    assert attempted[2][1] - attempted[1][1] >= 1.099
    assert db.one("SELECT COUNT(*) AS n FROM musicbrainz_waiters")["n"] == 0
