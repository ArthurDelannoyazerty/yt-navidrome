"""Album review, durable progress and exact-edition artwork without remote traffic."""
import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from mutagen.oggopus import OggOpus

from album_clusters import AlbumClusters
from album_progress import AlbumEvents, progress
from album_workspace import AlbumWorkspace
from artwork import Artwork, embedded, write_front_cover
from common import sha256_file
from localized_names import album_title
from main import create_app
from pipeline import Pipeline
from test_album_pagination import DeferredTasks, seed_families
from test_artwork import packets, picture
from test_catalogue_album import (GROUP, RECORDING_2, RELEASE_A, RELEASE_B,
                                  add_audio_track, setup_catalogue)


def test_open_views_and_persistent_projection(db):
    clusters, families, tracks = seed_families(db, 3, extra_recordings=1)
    params = dict(background_tasks=DeferredTasks(), use_cache=True, lean=True)
    with clusters.catalogue.db() as con:
        clusters.catalogue.upsert_entity(con, "release-group", families[1], {"primary-type": "Single"})
    assert clusters.list("admin", view="albums", **params)["clusters"] == []
    page = clusters.list("admin", view="singles", **params)
    assert page["counts"] == {"albums": 0, "pairs": 1, "singles": 2, "pending": 3}
    assert page["clusters"][0]["id"] == tracks[2]
    single = page["clusters"][0]["suggestion"]
    assert single and not page["clusters"][1]["suggestion"]
    assert clusters.edition("admin", tracks[2], single, view="singles",
                            background_tasks=DeferredTasks())["matched_track_ids"] == [tracks[2]]
    # Two families for one recording still produce one row. Compilations rank last.
    with clusters.catalogue.db() as con:
        gid, rid = str(uuid.uuid4()), str(uuid.uuid4())
        clusters.catalogue.ingest(con, "release", {"id": rid, "title": "Chart hits", "status": "Official",
            "release-group":{"id":gid, "title":"Chart hits", "secondary-types":["Compilation"]}})
        recording = db.owned("tracks", tracks[2], "admin")["mbid"]
        clusters.catalogue._store_release_tracks(con, {"id": rid, "media": [
            {"position":1,"tracks":[{"position":1,"recording":{"id":recording,"title":"Song"}}]}]})
    page = clusters.list("admin", view="singles", focus_id=tracks[2], force_refresh=True, **params)
    assert len(page["clusters"]) == 2 and not any(r["suggestion"] for r in page["clusters"])
    assert [r["id"] for r in page["detail"]["releases"]] == [single, rid]
    db.update("tracks", tracks[2], release_id=single)
    clusters.invalidate("admin")
    assert clusters.list("admin", view="singles", **params)["total_clusters"] == 1
    assert clusters.list("admin", view="all", **params)["total_clusters"] == 4
    with clusters.catalogue.db() as con:
        assert con.execute("SELECT count(*) FROM album_display").fetchone()[0] > 4
        clusters.catalogue.upsert_entity(con,"release",single,{"title":"Updated title"})
        assert not con.execute("SELECT 1 FROM album_display WHERE id=?", (single,)).fetchone()


@pytest.fixture
def workspace(db, environment, monkeypatch):
    monkeypatch.setattr("album_management.LIBRARY", environment[1])
    catalogue, albums = setup_catalogue(db)
    work = AlbumWorkspace(albums)
    work.init()
    AlbumClusters(albums).init()
    return work


def run_next(db, workspace):
    pipeline = Pipeline(db)
    pipeline.album_manager = workspace.manager

    async def refresh(job, track, directory, mode, **kwargs):
        assert mode in ("artwork_refresh", "album_refresh")
        return {"beets_id": 42}

    pipeline.bridge = refresh
    job = db.claim()
    asyncio.run(pipeline._run_job(job))
    db.finish_job(job["id"])
    return job


@pytest.mark.parametrize("preview_art", [True, False])
def test_preview_apply_cover_and_undo(db, environment, workspace, monkeypatch, preview_art):
    tid, path, digest = add_audio_track(db, environment)
    audio = packets(path)
    calls = []
    monkeypatch.setattr("artwork_bulk.fetch_cover", lambda session, rid: calls.append(rid) or picture())
    with TestClient(create_app(db, start_workers=False)) as client:
        for _ in range(2 if preview_art else 0):
            cover = client.get("/api/albums/cover/"+RELEASE_B)
            assert cover.status_code == 200 and cover.headers["content-type"] == "image/jpeg"
        assert not db.rows("SELECT * FROM artwork_candidates")
        assert client.get("/api/albums/cover/"+str(uuid.uuid4())).status_code == 404
        post = {"user_id": "admin", "decisions":[{"track_id":tid,"action":"release",
                "release_id":RELEASE_B}], "anchor": GROUP}
        preview = client.post("/api/albums/plan-preview", json=post).json()
        assert preview["artwork_policy"] == "auto" and preview["can_apply"] == 1
        result = client.post("/api/albums/plan-apply",json={"user_id":"admin",
            "preview_token":preview["preview_token"]}).json()
    assert result["queued"] == 1 and progress(db,"admin")[0]["pending"] == [tid]
    assert not progress(db,"guest")
    change = run_next(db, workspace)["target"]
    batch = progress(db, "admin")[0]
    if preview_art:
        assert not batch["covers"] and batch["done"] == 1
    else:
        assert batch["covers"] == batch["tagged"] == 1 and not batch["done"]
        run_next(db, workspace)
    assert progress(db,"admin")[0]["done"] == 1
    assert calls == [RELEASE_B] and embedded(path) and packets(path) == audio
    assert OggOpus(path)["musicbrainz_trackid"] == [RECORDING_2]
    workspace.manager.undo("admin",change)
    run_next(db, workspace)
    assert sha256_file(path) == digest
    assert not db.rows("SELECT * FROM artwork_preferences")


@pytest.mark.parametrize("policy", ["auto", "missing", "keep", "manual", "unavailable"])
def test_same_release_reapply(db, environment, workspace, monkeypatch, policy):
    tid, path, _ = add_audio_track(db, environment)
    write_front_cover(path, picture(color=(75, 35, 155)))
    old = embedded(path)
    track = db.owned("tracks",tid,"admin")
    db.update("assets", track["current_asset_id"],sha256=sha256_file(path))
    if policy == "manual":
        with db.db() as con:
            Artwork.record(con,track,{"mode":"manual","candidate_id":None,"framing":"original"})
    calls = []
    monkeypatch.setattr("artwork_bulk.fetch_cover", lambda session, rid:
                        calls.append(rid) or (None if policy=="unavailable" else picture()))
    decisions = [{"track_id":tid,"action":"release","release_id":RELEASE_A}]
    preview = workspace.preview("admin", decisions, artwork_policy=policy if policy in ("missing","keep") else "auto")
    if policy in ("manual", "keep"):
        assert not preview["can_apply"]
        return
    assert preview["items"][0]["status"] == "ARTWORK_ONLY" and not preview["impact"]
    workspace.apply("admin",preview["preview_token"])
    run_next(db,workspace)
    assert (embedded(path) != old) == (policy == "auto")
    assert not db.rows("SELECT * FROM album_changes")
    assert calls == ([] if policy=="missing" else [RELEASE_A])
    assert progress(db,"admin")[0]["missing"] == int(policy=="unavailable")


def test_language_rules_and_undo(db, environment, workspace):
    tid, path, _ = add_audio_track(db,environment)
    db.update("tracks",tid,matched_title="Artist - 별빛")
    alias = [{"name":"Starlight","locale":"en"}]
    with workspace.catalogue.db() as con:
        workspace.catalogue.upsert_entity(con,"recording",RECORDING_2,{"title":"별빛","aliases":alias})
        workspace.catalogue.upsert_entity(con,"release",RELEASE_B,{"title":"空"})
        workspace.catalogue.upsert_entity(con,"release-group",GROUP,
            {"title":"空","aliases":[{"locale":"en","name":"Sky"}]})
    assert album_title({"title":"La mer","text-representation":{"language":"fra"},"aliases":alias}) == "La mer"
    decisions = [{"track_id":tid,"action":"release","release_id":RELEASE_B}]
    preview = workspace.preview("admin",decisions,localize=True)
    assert preview["items"][0]["target_album"] == "Sky"
    workspace.apply("admin",preview["preview_token"])
    change = run_next(db,workspace)["target"]
    tags = OggOpus(path)
    assert tags["title"] == ["Starlight"] and tags["originaltitle"] == ["별빛"]
    assert tags["album"] == ["Sky"] and tags["originalalbum"] == ["空"]
    assert db.owned("tracks",tid,"admin")["matched_title"] == "Artist - Starlight"
    workspace.manager.undo("admin",change)
    run_next(db,workspace)
    assert db.owned("tracks",tid,"admin")["matched_title"] == "Artist - 별빛"
    db.update("tracks",tid,metadata_edited=1)
    assert "english_title" not in workspace.preview("admin",decisions,localize=True)["items"][0]["release_tags"]


def test_progress_reconnect_retry_and_cleanup(db,environment,workspace):
    tid, _, _ = add_audio_track(db,environment)
    preview = workspace.preview("admin",[{"track_id":tid,"action":"release","release_id":RELEASE_B}])
    workspace.apply("admin",preview["preview_token"])
    events = AlbumEvents(AlbumClusters(workspace.manager))

    async def check():
        stream = events.stream("admin")
        assert "retry:" in await anext(stream)
        assert tid in await anext(stream)
        job = db.claim()
        db.fail_job(job,"album","Injected")
        events.signal("admin")
        current = json.loads((await asyncio.wait_for(anext(stream), 2)).removeprefix("data: "))
        assert current[0]["failed"] == 1 and not current[0]["pending"]
        await stream.aclose()
        assert not events.listeners
        workspace.manager.retry("admin",job["target"])
        assert progress(db,"admin")[0]["pending"] == [tid]

    asyncio.run(check())


def test_library_artwork_revalidates_ownership_and_stale_assignments(db,environment,workspace):
    from album_covers import apply_library, preview_library
    from test_catalogue_album import RECORDING_1, RECORDING_4
    first, _, _ = add_audio_track(db, environment)
    other, _, _ = add_audio_track(db, environment, RECORDING_4)
    locked, _, _ = add_audio_track(db, environment, RECORDING_1)
    AlbumClusters(workspace.manager).toggle_lock("admin",locked,True)
    add_audio_track(db,environment,user="guest")
    preview = preview_library(db,"admin","missing")
    assert preview["tracks"] == 2 and preview["editions"] == 1
    db.update("tracks", other, release_id=RELEASE_B)
    with pytest.raises(ValueError):
        apply_library(db,"guest",preview["preview_token"])
    result = apply_library(db,"admin",preview["preview_token"])
    assert result["queued"] == 1 and result["skipped"] == 1
    assert progress(db,"admin")[0]["pending"] == [first]
    with pytest.raises(ValueError):
        apply_library(db,"admin",preview["preview_token"])


def test_worker_wakes_and_removes_assigned_recordings_from_open_views(db,environment,workspace):
    from test_catalogue_album import RECORDING_4
    first, _, _ = add_audio_track(db, environment)
    other, _, _ = add_audio_track(db, environment, RECORDING_4)
    db.execute("UPDATE tracks SET release_id=NULL")
    clusters = AlbumClusters(workspace.manager)
    events = AlbumEvents(clusters)
    pipeline = Pipeline(db)
    pipeline.album_events = events
    pipeline.album_manager = workspace.manager

    async def bridge(job, track, directory, mode, **kwargs):
        assert mode == "album_refresh"
        return {"beets_id": 51}

    pipeline.bridge = bridge
    opts = dict(background_tasks=DeferredTasks(), use_cache=True, view="pairs", lean=True)
    assert clusters.list("admin", **opts)["total_clusters"] == 1

    async def exercise():
        worker = asyncio.create_task(pipeline.work())
        stream = events.stream("admin")
        try:
            await anext(stream)
            assert "data: []" in await anext(stream)
            proposal = workspace.preview("admin", [
                {"track_id":tid,"action":"release","release_id":RELEASE_B} for tid in (first, other)])
            workspace.apply("admin",proposal["preview_token"])
            events.signal("admin", wake=True)
            async for event in stream:
                if event.startswith("data: ") and json.loads(event[6:])[0]["done"] == 2:
                    break
            assert clusters.list("admin", **opts)["total_clusters"] == 0
            assert clusters.list("admin", view="all", background_tasks=DeferredTasks())["total_tracks"] == 2
        finally:
            pipeline.stopping.set()
            events.signal("admin", wake=True)
            await stream.aclose()
            await worker

    asyncio.run(asyncio.wait_for(exercise(), 8))


def test_explicit_reapply_updates_localized_album_without_moving_other_songs(db,environment,workspace):
    from test_catalogue_album import RECORDING_1
    tid, path, _ = add_audio_track(db, environment)
    other, _, _ = add_audio_track(db, environment, RECORDING_1)
    db.update("tracks", other, release_id=None)
    with workspace.catalogue.db() as con:
        workspace.catalogue.upsert_entity(con, "release", RELEASE_A, {
            "title":"海", "aliases":[{"locale":"en", "name":"Ocean"}]})
    plan = workspace.preview("admin", [{"track_id":t, "action":"release",
        "release_id":RELEASE_A, "assigned_only":True} for t in (tid, other)], localize=True)
    assert plan["can_apply"] == 1 and not plan["impact"]
    assert workspace.apply("admin",plan["preview_token"])["queued"] == 1
    run_next(db, workspace)
    assert OggOpus(path)["album"] == ["Ocean"]
    assert db.owned("tracks",other,"admin")["release_id"] is None
