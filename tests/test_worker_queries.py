"""Regression checks for idle writers and repeated background queries."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import pipeline
from audio_analysis import AudioAnalysis
from catalogue import Catalogue
from language_review import LanguageReview
from test_catalogue_album import add_audio_track, RECORDING_1, RECORDING_2
from test_language_review import proposal


@pytest.fixture
def statements(db, monkeypatch):
    queries = []
    connect = db.db

    @contextmanager
    def traced():
        with connect() as con:
            con.set_trace_callback(lambda sql: queries.append(" ".join(sql.upper().split())))
            yield con

    monkeypatch.setattr(db, "db", traced)
    return queries


def test_temporary_tables_use_memory(db):
    for database in (db, Catalogue(db)):
        with database.db() as con:
            assert con.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY


def test_idle_workers_do_not_start_write_transactions(db, environment, statements):
    catalogue = Catalogue(db)
    review = LanguageReview(db, catalogue)
    analysis = AudioAnalysis(db, catalogue)
    tid, _, _ = add_audio_track(db, environment)
    review.save_proposals("admin", [proposal(db, [tid])])
    statements.clear()
    assert not review.dispatch()  # Includes reconciliation. The proposal still needs approval.
    assert not analysis.enqueue_publication()
    assert not any(sql.startswith("BEGIN IMMEDIATE") for sql in statements)


def test_seed_reads_existing_analysis_once_for_the_whole_library(db, environment, statements):
    analysis = AudioAnalysis(db, Catalogue(db))
    add_audio_track(db, environment, RECORDING_1)
    analysis.seed()
    add_audio_track(db, environment, RECORDING_2)
    statements.clear()
    analysis.seed()
    reads = [sql for sql in statements if sql.startswith("SELECT") and "FROM AUDIO_ANALYSIS_TRACKS" in sql]
    assert len(reads) == 1
    assert len(db.rows("SELECT track_id FROM audio_analysis_tracks")) == 2


def test_history_pruning_is_hourly_even_after_restart(db, statements, monkeypatch):
    now = 0
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setenv("SPOTDL_UPDATE_ENABLED", "false")

    async def tick(seconds):
        nonlocal now
        assert seconds == 30
        now += seconds
        if now >= stop_at:
            worker.stopping.set()

    monkeypatch.setattr(asyncio, "sleep", tick)
    for stop_at, expected_runs in ((60, 1), (3600, 1), (3630, 2)):
        worker = pipeline.Pipeline(db)
        asyncio.run(worker.schedule())
        tables = [sql.split()[2] for sql in statements if sql.startswith("DELETE FROM ")]
        assert tables == ["EVENTS", "STATE_TRANSITION_LOG", "JOBS"] * expected_runs
