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
    return trace_sql(db, monkeypatch)


def trace_sql(database, monkeypatch):
    queries = []
    connect = database.db

    @contextmanager
    def traced():
        with connect() as con:
            con.set_trace_callback(lambda sql: queries.append(" ".join(sql.upper().split())))
            yield con

    monkeypatch.setattr(database, "db", traced)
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


def test_index_recordings_preloads_active_and_cached_scopes_once(db, monkeypatch):
    catalogue = Catalogue(db)
    catalogue.init()
    catalogue.index_recordings([RECORDING_1])
    with catalogue.db() as con:
        con.execute("UPDATE scopes SET state='RUNNING',cursor=7,priority=150 WHERE section='lookup'")
        con.execute("UPDATE scopes SET state='COMPLETE',last_complete_at='2099-01-01' WHERE section='release'")
    queries = trace_sql(catalogue, monkeypatch)
    result = catalogue.index_recordings([RECORDING_1, RECORDING_2, RECORDING_2])
    assert result["new_requests"] == 2
    assert len([sql for sql in queries if sql.startswith("SELECT") and "FROM SCOPES" in sql]) == 1
    with catalogue.db() as con:
        row = con.execute("SELECT state,cursor,priority FROM scopes WHERE entity_id=? AND section='lookup'",
                          (RECORDING_1,)).fetchone()
        assert tuple(row) == ("RUNNING", 7, 100)
        con.execute("UPDATE scopes SET last_complete_at='2000-01-01' WHERE state='COMPLETE'")
    assert catalogue.index_recordings([RECORDING_1])["new_requests"] == 1


def test_followup_scan_only_reads_matching_receipts_in_recovery_window(db, monkeypatch):
    # Simulate upgrading a database with old, already-processed split receipts.
    with db.db() as con:
        con.execute("DROP INDEX operation_receipt_followup")
        con.execute("DROP INDEX operation_receipt_finalized")
        insert = """INSERT INTO operation_receipts(operation_id,user_id,action,result,completed_at,finalized_at)
                    VALUES (?,'admin','INGEST',?,?,?)"""
        con.execute(insert, ("old", '{"reingest_origin_id":"stale"}', "0000", "done"))
        con.executemany(insert, ((str(i), '{}', f"{i:04}", "done") for i in range(1, 1999)))
        con.execute(insert, ("split", '{"reingest_origin_id":"remaining"}', "1999", "done"))
        con.execute(insert, ("art", '{"artwork_pending":true}', "2000", "done"))
        con.execute(insert, ("unfinished", '{"artwork_pending":true}', "2001", None))
    db.init()
    rows = db.rows

    def checked(sql, args=()):
        plan = " ".join(row["detail"] for row in rows("EXPLAIN QUERY PLAN " + sql, args))
        assert "operation_receipt_followup" in plan and "operation_receipt_finalized" in plan
        assert "TEMP B-TREE" not in plan
        matches = rows(sql, args)
        assert [row["operation_id"] for row in matches] == ["art", "split"]
        return matches

    with monkeypatch.context() as patch:
        patch.setattr(db, "rows", checked)
        assert db.receipts_with_followups()[1]["result"]["reingest_origin_id"] == "remaining"
    db.finalize_receipt("unfinished")
    db.execute("UPDATE operation_receipts SET result='{}' WHERE operation_id='art'")
    assert [row["operation_id"] for row in db.receipts_with_followups()] == ["unfinished", "split"]


def test_reingest_only_receipt_does_not_take_artwork_write_lock(db, statements):
    worker = pipeline.Pipeline(db)
    statements.clear()
    worker.queue_receipt_followup({
        "operation_id": "split", "finalized_at": "done",
        "result": {"reingest_origin_id": "origin", "source_id": "missing"},
    })
    assert not any(sql.startswith("BEGIN IMMEDIATE") for sql in statements)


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
