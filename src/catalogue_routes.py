"""User-scoped read APIs for the shared public MusicBrainz cache."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Literal
from uuid import UUID
from fastapi.responses import StreamingResponse
from album_progress import AlbumEvents

AlbumView = Literal["all", "albums", "pairs", "singles", "pending"]
from pydantic import BaseModel, Field
from fastapi import BackgroundTasks, Query, Response

from album_management import AlbumManager
from album_workspace import AlbumWorkspace
from album_clusters import AlbumClusters
from catalogue import Catalogue, ENTITY_KINDS, MAX_GRAPH_NODES
from http_policy import ApiDeferred
from language_jobs import (preview as language_preview, queue as queue_languages,
                           preview_progress, queue_progress, canary_status, verify_canary,
                           review_state, batch_status, name_changes,
                           queue_one_name_change, name_change_status)


class SyncRequest(BaseModel):
    user_id: str
    kind: str
    id: str
    sections: list[str] | None = None
    force: bool = False


class AlbumSelection(BaseModel):
    user_id: str
    release_id: str
    source_ids: list[str] = Field(default_factory=list, max_length=20)
    track_ids: list[str] = Field(default_factory=list, max_length=500)


class AlbumLockInput(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    track_id: str = Field(min_length=1, max_length=64)
    locked: bool


class AlbumCompareInput(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    release_ids: list[str] = Field(max_length=12)
    selected_track_ids: list[str] = Field(default_factory=list, max_length=500)
    include_assigned: bool = False


class AlbumPlanInput(BaseModel):
    artwork_policy: Literal["keep", "auto", "missing"] = "auto"
    anchor: str | None = Field(default=None, max_length=128)
    user_id: str = Field(min_length=1, max_length=64)
    decisions: list[dict] = Field(min_length=1, max_length=500)


class AlbumCoverInput(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    artwork_policy: Literal["auto", "missing"]


class AlbumNotFoundClear(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    track_id: str = Field(min_length=1, max_length=64)


class AlbumApply(BaseModel):
    user_id: str
    preview_token: str


class AlbumUndo(BaseModel):
    user_id: str
    change_id: str


class PreferenceInput(BaseModel):
    user_id: str
    source_id: str
    release_id: str | None = None
    enabled: bool = False
    clear: bool = False


class IndexLibraryInput(BaseModel):
    user_id: str
    limit: int = Field(default=500, ge=1, le=5000)


class LanguageReviewStart(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    include_localized: bool = False


class LanguageApplyInput(BaseModel):
    user_id: str
    limit: int = Field(default=3, ge=1, le=5000)
    confirmed: Literal[True]
    include_localized: bool = False
    review_token: str | None = Field(default=None, min_length=32, max_length=32)
    scope: Literal["names", "names_and_originals"] = "names_and_originals"
    smart_only: bool = False


class LanguageUserInput(BaseModel):
    user_id: str
    confirmed: Literal[True]


class LanguageOneChangeInput(BaseModel):
    user_id: str
    track_id: str = Field(min_length=32, max_length=64)
    review_token: str = Field(min_length=32, max_length=32)
    confirmed: Literal[True]

class LanguageReverseInput(BaseModel):
    user_id: str
    track_id: str = Field(min_length=32, max_length=64)
    review_token: str = Field(min_length=32, max_length=32)
    confirmed: Literal[True]


async def cache_worker(catalogue, stopping):
    """Keep remote Catalogue work durable, bounded and below ingestion priority."""
    next_local_scan = 0.0
    pause_until = 0.0
    while not stopping.is_set():
        now = time.time()
        if pause_until > now:
            # A provider-wide cooldown applies to the whole backlog, not just
            # the one scope that happened to lose the MusicBrainz request slot.
            await asyncio.sleep(min(10.0, pause_until - now))
            continue
        if time.monotonic() >= next_local_scan:
            # Discover imports without relying on a browser action.
            try:
                ids = await asyncio.to_thread(
                    catalogue.store.rows,
                    """SELECT DISTINCT mbid FROM tracks
                       WHERE mbid IS NOT NULL AND current_asset_id IS NOT NULL
                         AND health='AVAILABLE' AND temporary_candidate_sha256 IS NULL"""
                )
                await asyncio.to_thread(catalogue.index_recordings, (row["mbid"] for row in ids))
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Automatic MusicBrainz recording indexing failed")
            next_local_scan = time.monotonic() + 600
        if not await asyncio.to_thread(catalogue.has_ready_work):
            await asyncio.sleep(5)
            continue
        # Catalogue and Approval share a small background request allowance
        # when the ingestion queue is busy. Neither worker can monopolize the
        # host-level limiter or manufacture thousands of cooldown errors.
        wait = await asyncio.to_thread(catalogue.store.reserve_musicbrainz_background)
        if wait > 0:
            await asyncio.sleep(min(5.0, wait))
            continue
        scope = await asyncio.to_thread(catalogue.claim)
        if not scope:
            await asyncio.sleep(1)
            continue
        try:
            await asyncio.to_thread(catalogue.process_page, scope)
        except asyncio.CancelledError:
            raise
        except ApiDeferred as exc:
            await asyncio.to_thread(catalogue.fail, scope, exc)
            pause_until = max(time.time() + 2, float(exc.retry_at or 0))
            logging.warning(
                "MusicBrainz catalogue paused for %.0fs; queued scopes retained: %s",
                max(0, pause_until - time.time()), exc,
            )
        except Exception as exc:
            await asyncio.to_thread(catalogue.fail, scope, exc)
            logging.warning("MusicBrainz catalogue sync deferred: %s", exc)
        await asyncio.sleep(0.1)


def install_catalogue_routes(app, store, pipeline):
    catalogue = Catalogue(store)
    albums = AlbumManager(store, catalogue)
    workspace = AlbumWorkspace(albums)
    clusters = AlbumClusters(albums)
    app.state.album_clusters = clusters
    app.state.album_workspace = workspace
    app.state.catalogue = catalogue
    app.state.album_manager = albums
    pipeline.album_manager = albums
    pipeline.album_events = events = AlbumEvents(clusters)
    cover_slots = asyncio.Semaphore(3)

    @app.get("/api/albums/events")
    def album_stream(user_id: str):
        store.require_user(user_id)
        return StreamingResponse(events.stream(user_id), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def cover_bytes(release):
        from album_covers import preview_cover
        import requests
        with catalogue.db() as con:
            if not con.execute("SELECT 1 FROM entities WHERE kind='release' AND id=?", (release,)).fetchone():
                return None
        try:
            return preview_cover(store, release)
        except (ValueError, OSError, requests.RequestException):
            return None

    @app.get("/api/albums/cover/{release_id}")
    async def edition_cover(release_id: UUID):
        async with cover_slots:
            raw = await asyncio.to_thread(cover_bytes, str(release_id))
        if not raw:
            return Response(status_code=404, headers={"Cache-Control": "private, max-age=300"})
        return Response(raw, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/catalogue/search")
    async def search(user_id: str, kind: str = "artist", q: str = Query("", max_length=2048),
                     online: bool = False, local_only: bool = False):
        store.require_user(user_id)
        return await asyncio.to_thread(catalogue.search, kind, q, remote=online,
                                       user_id=user_id, local_only=local_only)

    @app.get("/api/catalogue/entity")
    def entity(user_id: str, kind: str, id: str):
        store.require_user(user_id)
        return catalogue.get(kind, id)

    @app.post("/api/catalogue/sync")
    def sync(data: SyncRequest):
        store.require_user(data.user_id)
        return catalogue.enqueue(data.kind, data.id, data.sections, force=data.force)

    @app.get("/api/catalogue/progress")
    def progress(user_id: str):
        store.require_user(user_id)
        with catalogue.db() as con:
            states = con.execute("SELECT state,COUNT(*) AS count FROM scopes GROUP BY state").fetchall()
            recent = con.execute("""SELECT kind,entity_id,section,state,cursor,total,last_complete_at,
                 last_error FROM scopes WHERE state IN ('PENDING','RUNNING')
                 ORDER BY requested_at LIMIT 25""").fetchall()
            family = con.execute(
                """SELECT
                    SUM(CASE WHEN state='COMPLETE' THEN 1 ELSE 0 END) AS complete,
                    SUM(CASE WHEN state='PENDING' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN state='RUNNING' THEN 1 ELSE 0 END) AS running,
                    SUM(CASE WHEN state='PENDING' AND retry_after > ? THEN 1 ELSE 0 END) AS deferred,
                    COUNT(*) AS total
                   FROM scopes WHERE (kind='release' AND section='lookup')
                      OR (kind='release-group' AND section='release')""",
                (time.time(),),
            ).fetchone()
            editions = con.execute(
                """SELECT COUNT(*) FROM fetched_releases""").fetchone()[0]
            return {"counts": {r["state"]: r["count"] for r in states},
                    "active": [dict(r) for r in recent],
                    "album_cache": {
                        "complete": family["complete"] or 0,
                        "pending": family["pending"] or 0,
                        "running": family["running"] or 0,
                        "deferred": family["deferred"] or 0,
                        "total": family["total"],
                        "cached_tracklists": editions,
                        "note": "Known MusicBrainz release-group edition browses and release tracklists; total grows as editions are discovered.",
                    }}

    @app.post("/api/catalogue/index-library")
    def index_library(data: IndexLibraryInput):
        store.require_user(data.user_id)
        rows = store.rows("""SELECT DISTINCT mbid FROM tracks WHERE user_id=? AND mbid IS NOT NULL
                           ORDER BY mbid LIMIT ?""", (data.user_id, data.limit))
        result = catalogue.index_recordings(row["mbid"] for row in rows)
        return {**result, "queued_or_cached": len(rows),
                "message": "Indexing runs in the background and respects MusicBrainz's shared limiter."}

    @app.get("/api/catalogue/language-preview")
    async def preview_language(user_id: str, include_localized: bool = False):
        # Kept for older API clients. The web UI uses the non-blocking start
        # endpoint below: a 5,000-file scan can exceed reverse proxy limits.
        store.require_user(user_id)
        return await asyncio.to_thread(language_preview, store, user_id, include_localized)

    @app.post("/api/catalogue/language-review-start")
    def language_review_start(data: LanguageReviewStart, background_tasks: BackgroundTasks):
        store.require_user(data.user_id)
        result = preview_progress.start(data.user_id, (bool(data.include_localized),))
        if result["started"]:
            background_tasks.add_task(
                language_preview, store, data.user_id, data.include_localized,
            )
        return result

    @app.get("/api/catalogue/language-progress")
    def language_progress(user_id: str):
        store.require_user(user_id)
        return preview_progress.get(user_id)

    @app.get("/api/catalogue/language-review-state")
    def language_review_state(user_id: str):
        return review_state(store, user_id)

    @app.get("/api/catalogue/language-batch-status")
    def language_batch_status(user_id: str):
        return batch_status(store, user_id)

    @app.get("/api/catalogue/language-name-changes")
    def language_name_changes(user_id: str, review_token: str = Query(min_length=32, max_length=32),
                              offset: int = Query(0, ge=0, le=5000),
                              limit: int = Query(100, ge=1, le=100),
                              smart_only: bool = True):
        return name_changes(store, user_id, review_token, offset, limit, smart_only)

    @app.get("/api/catalogue/language-name-change-status")
    def language_name_change_status(user_id: str, review_token: str = Query(min_length=32, max_length=32)):
        return name_change_status(store, user_id, review_token)

    @app.post("/api/catalogue/language-name-change")
    async def language_name_change(data: LanguageOneChangeInput):
        albums.require_migration_complete()
        store.require_user(data.user_id)
        return await asyncio.to_thread(queue_one_name_change, store, data.user_id,
                                       data.track_id, data.review_token)

    @app.post("/api/catalogue/language-reverse")
    async def language_reverse(data: LanguageReverseInput):
        from language_reverse import queue_reverse
        albums.require_migration_complete()
        store.require_user(data.user_id)
        return await asyncio.to_thread(queue_reverse, store, data.user_id,
                                       data.track_id, data.review_token)

    @app.get("/api/catalogue/language-apply-progress")
    def language_apply_progress(user_id: str):
        store.require_user(user_id)
        return queue_progress.get(user_id)

    @app.get("/api/catalogue/language-canary")
    def language_canary(user_id: str):
        return canary_status(store, user_id)

    @app.post("/api/catalogue/language-canary-verify")
    async def language_canary_verify(data: LanguageUserInput):
        albums.require_migration_complete()
        store.require_user(data.user_id)
        return await asyncio.to_thread(verify_canary, store, data.user_id)

    @app.post("/api/catalogue/language-apply")
    async def apply_language(data: LanguageApplyInput):
        # Backward-compatible synchronous endpoint for existing API clients.
        albums.require_migration_complete()
        store.require_user(data.user_id)
        return await asyncio.to_thread(queue_languages, store, data.user_id, data.limit,
                                       data.include_localized, data.review_token, data.scope,
                                       data.smart_only)

    @app.post("/api/catalogue/language-apply-start")
    def apply_language_start(data: LanguageApplyInput, background_tasks: BackgroundTasks):
        albums.require_migration_complete()
        store.require_user(data.user_id)
        request = (data.limit, bool(data.include_localized), data.review_token,
                   data.scope, bool(data.smart_only))
        result = queue_progress.start(data.user_id, request)
        if result["started"]:
            background_tasks.add_task(
                queue_languages, store, data.user_id, data.limit,
                data.include_localized, data.review_token, data.scope,
                data.smart_only,
            )
        return result

    @app.get("/api/catalogue/graph")
    def graph(user_id: str, view: str = "downloaded", kinds: str = "artist,recording,release,release-group,work",
              q: str = Query("", max_length=2048), focus_id: str | None = None,
              limit: int = Query(180, ge=1, le=MAX_GRAPH_NODES)):
        requested = kinds.split(",") if kinds else []
        if any(kind not in ENTITY_KINDS for kind in requested):
            raise ValueError("Invalid graph node type")
        return catalogue.graph(user_id, view=view, kinds=requested, query=q,
                               focus_id=focus_id, limit=limit)

    @app.get("/api/catalogue/sources")
    def sources(user_id: str):
        store.require_user(user_id)
        return store.rows("SELECT id,title,status,is_playlist FROM sources WHERE user_id=? ORDER BY title", (user_id,))

    @app.get("/api/albums/clusters")
    def album_clusters(background_tasks: BackgroundTasks, response: Response,
                       user_id: str, include_assigned: bool = False,
                       q: str = Query("", max_length=2048),
                       focus_id: str | None = None, refresh: bool = False,
                       detail_only: bool = False, lean: bool = False, view: AlbumView = "all",
                       offset: int | None = Query(None, ge=0),
                       limit: int = Query(60, ge=1, le=200)):
        # A standard DevTools Server-Timing header reveals whether latency is
        # SQLite loads, Python grouping, or response transfer/rendering.
        started = time.perf_counter()
        timings = {}
        result = clusters.list(
            user_id, include_assigned=include_assigned, query=q, view=view,
            focus_id=focus_id, background_tasks=background_tasks,
            use_cache=True, force_refresh=refresh, detail_only=detail_only,
            lean=lean, offset=offset, limit=limit, timing=timings,
        )
        timings["total"] = (time.perf_counter() - started) * 1000
        hit = "hit" if timings.pop("snapshot_cache_hit", False) else "miss"
        response.headers["Server-Timing"] = (
            f'album-snapshot;desc="{hit}", ' +
            ", ".join(f"album-{key.replace('_', '-')};dur={value:.1f}"
                      for key, value in timings.items())
        )
        return result

    @app.get("/api/albums/contradictions")
    def album_contradictions(user_id: str, offset: int = Query(0, ge=0),
                             limit: int = Query(50, ge=1, le=100)):
        return clusters.contradictions(user_id, offset=offset, limit=limit)

    @app.get("/api/albums/cluster-edition")
    def album_cluster_edition(background_tasks: BackgroundTasks, user_id: str,
                              anchor_id: str, release_id: str, view: AlbumView = "all",
                              include_assigned: bool = False):
        return clusters.edition(
            user_id, anchor_id, release_id, include_assigned=include_assigned, view=view,
            background_tasks=background_tasks,
        )

    @app.get("/api/albums/lock")
    def album_lock(user_id: str, track_id: str):
        return {"track_id": track_id, "locked": clusters.locked(user_id, track_id)}

    @app.post("/api/albums/lock")
    def album_toggle_lock(data: AlbumLockInput):
        return clusters.toggle_lock(data.user_id, data.track_id, data.locked)

    @app.get("/api/albums/tracks")
    def album_tracks(user_id: str, source_id: str | None = None,
                     include_assigned: bool = False, q: str = Query("", max_length=2048),
                     offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=250)):
        return workspace.tracks(user_id, source_id=source_id,
                                include_assigned=include_assigned, query=q,
                                offset=offset, limit=limit)

    @app.post("/api/albums/compare")
    def album_compare(data: AlbumCompareInput):
        return workspace.compare(data.user_id, data.release_ids,
                                 selected_track_ids=data.selected_track_ids,
                                 include_assigned=data.include_assigned)

    @app.post("/api/albums/plan-preview")
    def album_plan_preview(data: AlbumPlanInput):
        return workspace.preview(data.user_id, data.decisions, artwork_policy=data.artwork_policy,
                                 anchor=data.anchor, localize=True)

    @app.post("/api/albums/plan-apply")
    def album_plan_apply(data: AlbumApply):
        result = workspace.apply(data.user_id, data.preview_token)
        events.signal(data.user_id, invalidate=bool(result["marked_not_found"]), wake=True)
        return result

    @app.post("/api/albums/artwork-preview")
    def library_artwork_preview(data: AlbumCoverInput):
        from album_covers import preview_library
        albums.require_migration_complete()
        return preview_library(store, data.user_id, data.artwork_policy)

    @app.post("/api/albums/artwork-apply")
    def library_artwork_apply(data: AlbumApply):
        from album_covers import apply_library
        albums.require_migration_complete()
        result = apply_library(store, data.user_id, data.preview_token)
        events.signal(data.user_id, wake=True)
        return result

    @app.post("/api/albums/not-found/clear")
    def album_clear_not_found(data: AlbumNotFoundClear):
        result = workspace.clear_not_found(data.user_id, data.track_id)
        events.signal(data.user_id, invalidate=True, wake=True)
        return result

    @app.post("/api/catalogue/recommendations")
    def recommendations(data: AlbumSelection):
        return catalogue.album_recommendations(data.user_id, data.source_ids, data.track_ids)

    @app.post("/api/catalogue/album-preview")
    def preview(data: AlbumSelection):
        return albums.preview(data.user_id, data.release_id, data.source_ids, data.track_ids)

    @app.post("/api/catalogue/album-apply")
    def apply(data: AlbumApply):
        return albums.apply(data.user_id, data.preview_token)

    @app.post("/api/catalogue/album-retry")
    def retry(data: AlbumUndo):
        result = albums.retry(data.user_id, data.change_id)
        events.signal(data.user_id, invalidate=True, wake=True)
        return result

    @app.get("/api/catalogue/album-history")
    def history(user_id: str):
        return albums.history(user_id)

    @app.post("/api/catalogue/album-undo")
    def undo(data: AlbumUndo):
        result = albums.undo(data.user_id, data.change_id)
        events.signal(data.user_id, invalidate=True, wake=True)
        return result

    @app.post("/api/catalogue/preference")
    def preference(data: PreferenceInput):
        return albums.preference(data.user_id, data.source_id, data.release_id,
                                 enabled=data.enabled, clear=data.clear)

    @app.get("/api/catalogue/preferences")
    def preferences(user_id: str):
        return albums.preferences(user_id)

    return catalogue, albums
