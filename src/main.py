"""FastAPI control plane. Run one worker process per state directory."""
from dotenv import load_dotenv
load_dotenv()

import asyncio
import fcntl
import hashlib
import json
import logging
import re
import shutil
import traceback
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from audio_tags import inspect_tags
from common import LIBRARY, ROOT, utcnow
from pipeline import Pipeline, write_playlist
from approval_prefetch import ApprovalPrefetch
from metadata_routes import install_metadata_routes
from catalogue_routes import install_catalogue_routes, cache_worker
from review_routes import install_review_routes
from artwork_routes import install_artwork_routes
from audio_analysis_routes import install_audio_analysis_routes
from audio_editor_routes import install_audio_editor_routes
from language_review_routes import install_language_review_routes
from providers import parse_source
from store import SCHEMA_VERSION, Store
from state_machines import MACHINES, SOURCE_INACTIVE, SERVICE

STATIC_ROOT = ROOT / "static"
INDEX_TEMPLATE = (STATIC_ROOT / "index.html").read_text()
_asset_digest = hashlib.sha256()
for _asset_name in ("style.css", "ui-state.js", "router.js", "app.js", "spotify-ui.js", "metadata-ui.js", "artwork-ui.js", "help-ui.js", "pele-flowchart.js", "catalogue-ui.js", "album-ui.js", "language-ui.js", "force-graph.css", "force-graph.min.js", "graph-ui.js", "navigation.js", "catalogue-tabs.js", "audio-analysis-ui.js", "audio-editor-ui.js"):
    _asset_digest.update((STATIC_ROOT / _asset_name).read_bytes())
STATIC_VERSION = _asset_digest.hexdigest()[:12]


class SourcePurgeInput(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    source_url: str = Field(min_length=1, max_length=2048)


class SourceMonitoringInput(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    monitored: bool


class UserInput(BaseModel):
    name: str


class SourceInput(BaseModel):
    user_id: str
    urls: list[str] = Field(min_length=1, max_length=100)
    monitored: bool = False
    label: str | None = None


class ActionInput(BaseModel):
    user_id: str
    mode: str = "retry"
    origin_id: str | None = None
    index: int | None = None
    approval_token: str | None = None
    revision: str | None = None
    overrides: dict[str, str | None] = Field(default_factory=dict)


class OriginControlInput(BaseModel):
    user_id: str
    reason: str = Field(default="Disabled by user", max_length=1000)


class ReplacementInput(BaseModel):
    user_id: str
    url: str = Field(min_length=1, max_length=2048)


class LocalMergeInput(BaseModel):
    user_id: str
    target_id: str = Field(min_length=1, max_length=64)


class EventHandler(logging.Handler):
    def __init__(self, store):
        super().__init__(logging.WARNING)
        self.store = store

    def emit(self, record):
        try:
            self.store.event(record.levelname, self.format(record), target="server")
        except Exception:
            self.handleError(record)


def create_app(store=None, start_workers=True):
    store = store or Store()
    pipeline = Pipeline(store)
    # Public catalogue has its own SQLite file; local decisions stay in ingestor.sqlite.
    catalogue, albums = None, None
    prefetch = None

    async def warm_album_index(app):
        try:
            await asyncio.to_thread(app.state.album_clusters.warm)
        except Exception:
            logging.warning("Album index warm-up failed. Album views will load on demand.", exc_info=True)

    @asynccontextmanager
    async def lifespan(app):
        pipeline.lifecycle = SERVICE.send(pipeline.lifecycle, "start")
        tasks = []
        app.state.album_warmup = None
        handler = None
        lock = None
        try:
            store.path.parent.mkdir(parents=True, exist_ok=True)
            lock = (store.path.parent / "instance.lock").open("w")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Run one API worker/replica per state directory") from None
            # The move-only migration and Navidrome verification form one
            # maintenance boundary. Never resume ingestion, metadata changes or
            # scheduled sync while track IDs/ratings are awaiting verification.
            for name, tool in (
                ("stable-path-migration.json", "stable_path_migrate.py"),
                ("waiting-audio-migration.json", "migrate_waiting_audio.py"),
            ):
                journal = store.path.parent / name
                if journal.is_file():
                    state = json.loads(journal.read_text(encoding="utf-8")).get("state")
                    if state != "COMPLETE":
                        label = ("Stable-path migration" if name == "stable-path-migration.json"
                                 else "waiting-audio-migration.json")
                        raise RuntimeError(
                            f"{label} is {state or 'unrecognized'} (not acknowledged). "
                            "Keep the importer stopped, verify Navidrome track IDs, "
                            "playlists and ratings, then acknowledge the migration "
                            f"with tools/{tool} ack."
                        )
            store.init()
            catalogue.init()
            albums.init()
            app.state.album_workspace.init()
            app.state.album_clusters.init()
            prefetch.init()
            language_review.recover()
            pipeline.lifecycle = SERVICE.send(pipeline.lifecycle, "migrated")
            handler = EventHandler(store)
            logging.getLogger().addHandler(handler)
            pipeline.stopping.clear()
            if start_workers:
                # A newly deployed image must not start creating identifier-based
                # paths alongside legacy album-derived paths. Perform the offline
                # move-only migration and Navidrome canary verification first.
                for existing in store.rows("""SELECT id,user_id,file_path FROM tracks
                    WHERE current_asset_id IS NOT NULL AND health='AVAILABLE'
                    AND file_path IS NOT NULL
                    AND temporary_candidate_sha256 IS NULL"""):
                    expected = (LIBRARY / existing["user_id"] / "audio" /
                                (existing["id"] + ".opus")).resolve()
                    if Path(existing["file_path"]).resolve() != expected:
                        raise RuntimeError(
                            "Legacy album-derived file paths exist in this library. "
                            "Stop the importer, back up music and Navidrome, and "
                            "run tools/stable_path_migrate.py before starting workers."
                        )
                store.recover()
                for binary in ("ffmpeg", "fpcalc", "deno"):
                    if not shutil.which(binary):
                        store.event("ERROR", f"Required binary not found: {binary}", target="startup")
                # Only long-lived workers belong in the health check.
                app.state.album_warmup = asyncio.create_task(warm_album_index(app), name="albums-index")
                tasks = [asyncio.create_task(pipeline.work(), name="worker"),
                         asyncio.create_task(pipeline.schedule(), name="scheduler"),
                         asyncio.create_task(cache_worker(catalogue, pipeline.stopping), name="catalogue-worker"),
                         asyncio.create_task(prefetch.work(pipeline.stopping), name="approval-prefetch-worker"),
                         asyncio.create_task(analysis.work(pipeline.stopping), name="audio-analysis-worker"),
                         asyncio.create_task(language_review.work(pipeline.stopping), name="language-review-worker")]

                def report_task_failure(task):
                    if not task.cancelled() and task.exception():
                        if "fail" in SERVICE.transitions[pipeline.lifecycle]:
                            pipeline.lifecycle = SERVICE.send(pipeline.lifecycle, "fail")
                        store.event("ERROR", f"{task.get_name()} stopped unexpectedly: {task.exception()}",
                                    target="server")

                for task in tasks:
                    task.add_done_callback(report_task_failure)
            app.state.worker_tasks = tasks
            pipeline.lifecycle = SERVICE.send(pipeline.lifecycle, "ready")
            yield
        except BaseException:
            if "fail" in SERVICE.transitions[pipeline.lifecycle]:
                pipeline.lifecycle = SERVICE.send(pipeline.lifecycle, "fail")
            raise
        finally:
            pipeline.lifecycle = SERVICE.send(pipeline.lifecycle, "stop")
            pipeline.stopping.set()
            language_review.closing.set()
            for task in tasks + list(pipeline.children):
                task.cancel()
            await asyncio.gather(*tasks, *list(pipeline.children), return_exceptions=True)
            # Cancelling to_thread would leave its database work running past lock release.
            if app.state.album_warmup is not None:
                await app.state.album_warmup
            await language_review.close()
            if handler:
                logging.getLogger().removeHandler(handler)
            if lock:
                lock.close()
            pipeline.lifecycle = SERVICE.send(pipeline.lifecycle, "stopped")

    app = FastAPI(title="Music Ingestor", lifespan=lifespan)
    app.state.store = store
    app.state.pipeline = pipeline
    install_metadata_routes(app, store)
    install_review_routes(app, store)
    install_artwork_routes(app, store)
    install_audio_editor_routes(app, store)
    catalogue, albums = install_catalogue_routes(app, store, pipeline)
    analysis = install_audio_analysis_routes(app, store, catalogue, pipeline)
    language_review = install_language_review_routes(app, store, catalogue, albums)
    prefetch = ApprovalPrefetch(store, catalogue, app.state.musicbrainz_search)
    app.state.approval_prefetch = prefetch
    app.state.musicbrainz_search.prefetch = prefetch
    app.mount("/static", StaticFiles(directory=STATIC_ROOT), name="static")

    @app.middleware("http")
    async def browser_security(request, call_next):
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
            from urllib.parse import urlsplit
            if urlsplit(origin).netloc != request.headers.get("host"):
                store.event("ERROR", "Rejected cross-origin write request", target="api")
                return JSONResponse(
                    {"error": "Cross-origin writes are not allowed"}, status_code=403
                )
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'"
        )
        # The HTML must always be revalidated so it can point at the current
        # content-addressed frontend assets. Versioned static URLs are immutable.
        if request.url.path == "/" or request.url.path.startswith("/libraries/"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        elif request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    async def error_response(request, exc):
        status = 404 if isinstance(exc, LookupError) else 400
        if isinstance(exc, RequestValidationError):
            status = 422
        elif isinstance(exc, HTTPException):
            status = exc.status_code
        elif not isinstance(exc, (ValueError, LookupError)):
            status = 500
        detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        store.event("ERROR", f"{request.method} {request.url.path}: {detail}", target="api")
        if status == 500:
            store.event("ERROR", traceback.format_exc(), target="api")
            detail = "Internal server error. See the event log."
        return JSONResponse({"error": detail}, status_code=status)

    for exception in (
        ValueError,
        LookupError,
        HTTPException,
        RequestValidationError,
        Exception,
    ):
        app.add_exception_handler(exception, error_response)

    def frontend_shell():
        return HTMLResponse(INDEX_TEMPLATE.replace("__STATIC_VERSION__", STATIC_VERSION))

    @app.get("/")
    def index():
        return frontend_shell()

    # The browser router owns these paths; API endpoints and static files never
    # fall through to the application shell. Direct links/refresh therefore
    # work without a client-side hash or changing any existing JSON endpoints.
    def frontend_route_allowed(section):
        parts = section.strip("/").split("/")
        if not parts or any(not p or len(p) > 200 or
                            not re.fullmatch(r"[A-Za-z0-9._~-]+", p) or p in {".", ".."}
                            for p in parts):
            return False
        page, *rest = parts
        if page in {"music", "approval", "sources", "help"}:
            return len(rest) <= 1
        if page in {"catalogue", "graph"}:
            return (page == "catalogue" and len(rest) == 1 and rest[0] in {"cache", "language", "audio-analysis", "audio-editor"}) or not rest or (len(rest) == 2 and
                                rest[0] in {"artist", "recording", "release", "release-group", "work"})
        if page == "albums":
            return not rest or len(rest) == 1 or (len(rest) == 3 and rest[1] == "editions")
        return page in {"language", "activity", "maintenance"} and not rest

    @app.get("/libraries/{library}/{section:path}", include_in_schema=False)
    def frontend_entry(library: str, section: str):
        if (not library or len(library) > 64 or not re.fullmatch(r"[A-Za-z0-9._~-]+", library)
                or not frontend_route_allowed(section)):
            raise HTTPException(404, "Unknown application page")
        return frontend_shell()

    @app.get("/healthz")
    def health():
        store.one("SELECT 1")
        stopped = [task.get_name() for task in getattr(app.state, "worker_tasks", []) if task.done()]
        if pipeline.lifecycle == "FAILED" or stopped:
            raise HTTPException(
                503, "Background worker stopped (" + ", ".join(stopped or ["unknown"]) +
                "). Inspect the event log and restart."
            )
        return {"ok": True}

    @app.get("/api/users")
    def users():
        return [row["name"] for row in store.rows("SELECT name FROM users ORDER BY name")]

    @app.post("/api/users")
    def add_user(data: UserInput):
        store.add_user(data.name)
        return {"name": data.name}

    @app.get("/api/sources")
    def sources(user_id: str):
        store.require_user(user_id)
        return store.rows(
            """SELECT s.id,s.user_id,s.provider,s.source_key,s.url,s.title,
                      s.is_playlist,s.monitored,
                      CASE WHEN EXISTS (
                        SELECT 1 FROM jobs j WHERE j.kind='purge_source'
                        AND j.target=s.id AND j.user_id=s.user_id
                        AND j.state IN ('PENDING','RUNNING')
                      ) THEN 'PURGING' ELSE s.status END AS status,
                      s.error,s.synced_at,s.next_sync,s.playlist_path
               FROM sources s WHERE s.user_id=? ORDER BY s.title""", (user_id,)
        )

    @app.post("/api/sources")
    def add_sources(data: SourceInput):
        refs = [parse_source(url) for url in data.urls]
        return [
            store.add_source(ref, data.user_id, data.monitored, data.label)
            for ref in refs
        ]

    @app.get("/api/sources/{source_id}/purge-preview")
    def source_purge_preview(source_id: str, user_id: str):
        from source_purge import preview
        return preview(store, source_id, user_id)

    @app.post("/api/sources/{source_id}/purge")
    def purge_source(source_id: str, data: SourcePurgeInput):
        from source_purge import queue
        result = queue(store, source_id, data.user_id, data.source_url)
        for job_id in result.pop("interrupt_job_ids", []):
            pipeline.cancel_job(job_id)
        return result

    @app.post("/api/sources/{source_id}/retry")
    def retry_source(source_id: str, data: ActionInput):
        with store.db() as con:
            con.execute("BEGIN IMMEDIATE")
            source = con.execute("SELECT * FROM sources WHERE id=? AND user_id=?", (source_id, data.user_id)).fetchone()
            if not source:
                raise LookupError("Source not found for this user")
            if source["status"] in SOURCE_INACTIVE:
                raise ValueError("Restore archived sources or retry their cleanup first")
            if not store.enqueue("sync", source_id, data.user_id, con=con):
                raise ValueError("This source already has an active sync")
            if source["status"] != "PENDING":
                store.transition_source(con, source_id, data.user_id, "queue", error=None)
        return {"message": "Source sync queued"}

    @app.post("/api/sources/{source_id}/monitoring")
    def source_monitoring(source_id: str, data: SourceMonitoringInput):
        with store.db() as con:
            con.execute("BEGIN IMMEDIATE")
            source = con.execute("SELECT * FROM sources WHERE id=? AND user_id=?", (source_id, data.user_id)).fetchone()
            if source and (source["status"] in SOURCE_INACTIVE or con.execute(
                "SELECT 1 FROM jobs WHERE kind='purge_source' AND target=? AND user_id=? AND state IN ('PENDING','RUNNING')",
                (source_id, data.user_id),
            ).fetchone()):
                raise ValueError("Source purge is already in progress")
            if not source:
                raise LookupError("Source not found for this user")
            if not source["is_playlist"] or source["provider"] == "legacy":
                raise ValueError("Monitoring is available for provider playlists and collections")
            con.execute("UPDATE sources SET monitored=? WHERE id=?", (int(data.monitored), source_id))
            if data.monitored:
                store.enqueue("sync", source_id, data.user_id, con=con)
        return {"message": "Monitoring resumed; sync queued" if data.monitored else "Monitoring paused; music and playlist history retained. A sync already running may finish."}

    @app.post("/api/sources/{source_id}/restore")
    def restore_source(source_id: str, data: SourcePurgeInput):
        with store.db() as con:
            con.execute("BEGIN IMMEDIATE")
            source = con.execute("SELECT * FROM sources WHERE id=? AND user_id=?", (source_id, data.user_id)).fetchone()
            if not source:
                raise LookupError("Source not found for this user")
            if source["url"] != data.source_url or source["status"] != "REMOVED":
                raise ValueError("Only this user's archived source URL may be restored")
            store.transition_source(con, source_id, data.user_id, "restore", error=None, next_sync=0, monitored=0)
            if not store.enqueue("sync", source_id, data.user_id, con=con):
                raise ValueError("This source already has active work")
        return {"message": "Source restored; synchronization queued. Monitoring remains off."}

    @app.delete("/api/sources/{source_id}")
    def delete_source(source_id: str, user_id: str):
        from source_purge import archive
        result = archive(store, source_id, user_id)
        for job_id in result.pop("interrupt_job_ids", []):
            pipeline.cancel_job(job_id)
        return result

    @app.get("/api/state-machines")
    def state_machine_catalog():
        return {"schema": SCHEMA_VERSION, "machines": [m.describe() for m in MACHINES.values()]}

    @app.get("/api/tracks")
    def tracks(
        user_id: str,
        page: int = Query(1, ge=1),
        limit: int = Query(50, ge=1, le=100),
        status: str = "ALL",
        q: str = Query("", max_length=2048),
    ):
        return store.dashboard_tracks(user_id, page, limit, status, q)

    @app.get("/api/disabled-origins")
    def disabled_origins(user_id: str):
        return store.disabled_origins(user_id)

    @app.post("/api/tracks/{track_id}/origins/{origin_id}/disable")
    async def disable_origin(track_id: str, origin_id: str, data: OriginControlInput):
        result = store.disable_origin(track_id, origin_id, data.user_id,
                                      data.reason.strip() or "Disabled by user")
        if result["job_id"] is not None:
            pipeline.cancel_job(result["job_id"])
        if result["publication_finishing"]:
            result["message"] = (
                "Video disabled. The current audio update is already publishing and will finish safely."
            )
        elif result["cancellation_pending"]:
            result["message"] = "Stopping this operation. The video is disabled; existing audio and playlists are kept."
        elif result["cancelled"]:
            result["message"] = "Retries stopped and video disabled. Existing audio and playlists are kept."
        else:
            result["message"] = "Video disabled. Existing audio, metadata and playlists are kept."
        return result

    @app.post("/api/tracks/{track_id}/origins/{origin_id}/enable")
    def enable_origin(track_id: str, origin_id: str, data: OriginControlInput):
        return store.enable_origin(track_id, origin_id, data.user_id)

    @app.get("/api/tracks/{track_id}/merge-local/candidates")
    def local_merge_candidates(track_id: str, user_id: str, q: str = Query("", max_length=2048),
                               page: int = Query(1, ge=1)):
        return store.local_merge_candidates(track_id, user_id, q, page)

    @app.post("/api/tracks/{track_id}/merge-local")
    def local_merge(track_id: str, data: LocalMergeInput):
        return store.queue_local_merge(track_id, data.target_id, data.user_id)

    @app.post("/api/tracks/{track_id}/replacement")
    def replace_source(track_id: str, data: ReplacementInput):
        return store.queue_replacement(track_id, data.user_id, data.url)

    @app.post("/api/tracks/{track_id}/origins/{origin_id}/{mode}")
    def manage_origin(track_id: str, origin_id: str, mode: str, data: ActionInput):
        if mode not in {"detach", "ignore"}:
            raise ValueError("Only detach and ignore are supported for origins")
        result = store.manage_origin(track_id, origin_id, data.user_id, mode)
        failures = []
        for source_id in result["source_ids"]:
            try:
                source = store.owned("sources", source_id, data.user_id)
                write_playlist(store, source)
            except Exception as exc:
                # The DB mutation is already committed. Do not report a failed
                # mutation and encourage the browser to submit it twice.
                store.event("ERROR", f"Playlist export refresh failed after origin {mode}: {exc}",
                            data.user_id, source_id)
                failures.append(source_id)
        result["playlist_refresh_failed"] = failures
        result["message"] = (
            "Track separated; its audio is queued for download and review" if mode == "detach"
            else "Origin removed and ignored; remaining audio kept"
        )
        if failures:
            result["message"] += "; some playlist exports need another sync"
        return result

    @app.get("/api/tracks/{track_id}")
    def track_details(track_id: str, user_id: str):
        details = store.track_details(track_id, user_id)
        asset = store.current_asset(track_id)
        if asset:
            path = Path(asset["path"]).resolve()
            # Resolve from the current configuration, not client-supplied paths.
            from common import LIBRARY as library_root
            if not path.is_relative_to((library_root / user_id).resolve()):
                details["file_tags"] = {"issues": ["PATH_OUTSIDE_LIBRARY"],
                                        "error": "Refusing to inspect another library"}
            else:
                details["file_tags"] = inspect_tags(path, details.get("discovered_at"), [o["url"] for o in details["origins"]])
        else:
            details["file_tags"] = {"issues": ["NO_CURRENT_ASSET"],
                                    "error": "There is no current audio file"}
        return details

    @app.post("/api/tracks/{track_id}/action")
    def track_action(track_id: str, data: ActionInput):
        allowed = {
            "retry", "approve", "redownload", "reprocess", "refresh_suggestions", "retag",
            "delete", "delete_ignore", "delete_ignore_urls", "repair",
        }
        if data.mode not in allowed:
            raise ValueError("Unsupported track action")
        if set(data.overrides) - {"artist", "title", "album", "mbid", "release_id"}:
            raise ValueError("Unsupported metadata override")
        import uuid
        for key in ("mbid", "release_id"):
            if data.overrides.get(key):
                uuid.UUID(data.overrides[key])
        store.queue_track(
            track_id,
            data.user_id,
            data.model_dump(exclude={"user_id"}, exclude_none=True),
        )
        return {"message": "Track operation queued"}

    @app.post("/api/batch")
    def batch(data: ActionInput):
        return store.queue_bulk(data.user_id, data.mode)

    @app.get("/api/failures/export")
    def export_failures(user_id: str):
        """Export every failure for this user, independent of UI page/search."""
        store.require_user(user_id)
        rows = store.rows(
            """SELECT t.id,t.title,t.matched_title,t.health,t.operation_state,
                      t.operation_kind,t.operation_error,t.mbid,t.file_path,
                      o.provider,o.url AS source_url
               FROM tracks t LEFT JOIN track_origins o ON o.id=COALESCE(
                 t.current_origin_id,
                 (SELECT id FROM track_origins WHERE track_id=t.id ORDER BY id LIMIT 1)
               ) WHERE t.user_id=? AND t.operation_state='FAILED'
               ORDER BY t.operation_kind,t.id""", (user_id,),
        )
        body = {"user_id": user_id, "scope": "library_user", "generated_at": utcnow(),
                "count": len(rows), "failures": rows}
        return Response(
            json.dumps(body, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="failures-{user_id}.json"'},
        )

    @app.get("/api/events")
    def events(user_id: str, after: int = Query(0, ge=0)):
        store.require_user(user_id)
        if not after:
            return list(reversed(store.rows(
                "SELECT * FROM events WHERE user_id=? OR user_id IS NULL "
                "ORDER BY id DESC LIMIT 200",
                (user_id,),
            )))
        return store.rows(
            "SELECT * FROM events WHERE id>? AND (user_id=? OR user_id IS NULL) "
            "ORDER BY id LIMIT 500",
            (after, user_id),
        )

    @app.get("/api/integrity")
    def integrity(
        user_id: str, page: int = Query(1, ge=1),
        limit: int = Query(50, ge=1, le=100), kind: str = Query("ALL", max_length=80),
    ):
        return store.integrity_report(user_id, page, limit, kind)

    @app.post("/api/integrity/run")
    def run_integrity(data: ActionInput):
        store.require_user(data.user_id)
        if not store.enqueue(
            "integrity", data.user_id, data.user_id, {"mode": "verify"}
        ):
            raise ValueError("A library verification is already queued or running")
        return {"message": "Library verification queued"}

    @app.get("/api/ignored")
    def ignored(user_id: str):
        return store.list_ignored(user_id)

    @app.post("/api/ignored/{ignored_id}/allow-recording")
    def allow_ignored_recording(ignored_id: str, data: ActionInput):
        result = store.allow_ignored_recording(ignored_id, data.user_id)
        return {**result, "message": (
            "MusicBrainz recording is allowed again; "
            f"{result['urls_still_ignored']} source URL(s) remain ignored. "
            "Use Retry on the failed music."
        )}

    @app.delete("/api/ignored/{ignored_id}/origins/{provider}/{media_key}")
    def restore_ignored_origin(ignored_id: str, provider: str, media_key: str, user_id: str):
        result = store.restore_ignored_origin(ignored_id, user_id, provider, media_key)
        return {**result, "message": (
            "Selected source URL can be imported again; "
            f"{result['urls_still_ignored']} other URL(s) remain ignored."
        )}

    @app.delete("/api/ignored/{ignored_id}")
    def restore_ignored(ignored_id: str, user_id: str):
        store.restore_ignored(ignored_id, user_id)
        return {"message": "Ignored music restored; it can be imported again"}

    @app.get("/api/system")
    def system():
        try:
            active = pipeline.downloader.active()
        except Exception as exc:
            active = {"error": str(exc)}
        try:
            spotdl = pipeline.spotdl.active()
        except Exception as exc:
            spotdl = {"error": str(exc)}
        return {
            "downloader": active,
            "spotdl": spotdl,
            "youtube_circuit": pipeline.downloader.circuit_status(),
            "last_update": store.setting("downloader_update"),
            "next_update": store.setting("next_downloader_update"),
            "spotdl_last_update": store.setting("spotdl_update"),
            "spotdl_next_update": store.setting("next_spotdl_update") if pipeline.spotdl.installed() else None,
            "beets": "2.14.1",
            "schema": SCHEMA_VERSION,
        }

    @app.post("/api/downloader/update")
    async def update_downloader_async():
        pipeline.start_update()
        return {"message": "Downloader update queued"}

    @app.post("/api/downloader/rollback")
    async def rollback_downloader():
        if pipeline.downloader.lock.locked() or (pipeline.downloader_update_task and not pipeline.downloader_update_task.done()):
            raise ValueError("Wait for the active downloader update to finish")
        previous = await pipeline.downloader.rollback()
        return {"message": f"Downloader rolled back to {previous['version']}"}

    @app.post("/api/spotdl/update")
    async def update_spotdl():
        pipeline.start_spotdl_update()
        return {"message": "spotDL update queued"}

    @app.post("/api/spotdl/rollback")
    async def rollback_spotdl():
        if pipeline.spotdl.lock.locked() or (pipeline.spotdl_update_task and not pipeline.spotdl_update_task.done()):
            raise ValueError("Wait for the active spotDL update to finish")
        previous = await pipeline.spotdl.rollback()
        return {"message": f"spotDL rolled back to {previous['version']}"}

    from spotify_routes import install_spotify_routes
    install_spotify_routes(app, store)
    return app


app = create_app()
