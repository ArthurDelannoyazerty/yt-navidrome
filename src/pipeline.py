"""Durable provider-aware ingestion, replacement and integrity workflows."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path

from audio_tags import inspect_tags
from source_metadata import capture_source, snapshot, source_choice, save_identification_report
from common import (
    LIBRARY, ROOT, STATE, atomic_copy, atomic_json, atomic_text,
    discovery_comment, canonical_source_urls, next_nightly, safe_name, sha256_file, utcnow,
)
from http_policy import ApiDeferred, HttpPolicy, is_shared_musicbrainz_wait, is_musicbrainz_transient
from providers import PROVIDERS
from runtime import DeferredOperation, DownloaderRuntime, ProcessError, SourceAccessError, run_process
from spotdl_runtime import SpotDLRuntime
from store import JobCancelled
from state_machines import SERVICE, SCHEDULE, schedule_state
from state_machines import (
    SOURCE_INACTIVE, COMMIT_STAGES, PUBLICATION, RECEIPT, SwapPhase,
    swap_phase, publication_phase, receipt_state,
)


class ReplacementIdentityMismatch(RuntimeError):
    pass


def write_playlist(store, source):
    """Export only live sources; archive/purge and file writes share a DB lock."""
    with store.db() as con:
        con.execute("BEGIN IMMEDIATE")
        current = con.execute("SELECT * FROM sources WHERE id=? AND user_id=?",
                              (source["id"], source["user_id"])).fetchone()
        if not current or current["status"] in SOURCE_INACTIVE or not current["is_playlist"]:
            return
        source = dict(current)
        user_root = (LIBRARY / source["user_id"]).resolve()
        folder = user_root / "000000-playlists"
        destination = folder / f"{safe_name(source['title'])}--{source['id'][:8]}.m3u"
        order = "m.position,m.entry_id" if os.getenv("PLAYLIST_ORDER", "source") == "source" else "m.added_at,m.position,m.entry_id"
        tracks = con.execute(
            f"""SELECT a.path,t.title,t.matched_title FROM memberships m
                JOIN track_origins o ON o.id=m.origin_id JOIN tracks t ON t.id=o.track_id
                JOIN assets a ON a.id=t.current_asset_id AND a.state='CURRENT'
                WHERE m.source_id=? AND t.user_id=? ORDER BY {order}""",
            (source["id"], source["user_id"]),
        ).fetchall()
        lines = ["#EXTM3U"]
        for track in tracks:
            path = Path(track["path"]).resolve()
            if not path.is_relative_to(user_root):
                raise ValueError("Refusing a playlist path outside this user's library")
            if path.is_file():
                title = (track["matched_title"] or track["title"]).replace("\n", " ").replace("\r", " ")
                lines += [f"#EXTINF:-1,{title}", os.path.relpath(path, folder).replace(os.sep, "/")]
        atomic_text(destination, "\n".join(lines) + "\n", mode=0o644)
        if source.get("playlist_path") and source["playlist_path"] != str(destination):
            old = Path(source["playlist_path"]).resolve()
            if old.parent == folder:
                old.unlink(missing_ok=True)
        con.execute("UPDATE sources SET playlist_path=? WHERE id=? AND user_id=?",
                    (str(destination), source["id"], source["user_id"]))


class Pipeline:
    def __init__(self, store):
        self.store = store
        self.lifecycle = SERVICE.initial
        self.downloader = DownloaderRuntime(store)
        self.spotdl = SpotDLRuntime(store)
        self.album_manager = None  # installed by catalogue_routes
        self.audio_analysis = None  # independent inference, serial tag publication
        self.artwork_preparation = None  # bounded cache-only readers while work() runs
        self.stopping = asyncio.Event()
        self.children: set[asyncio.Task] = set()
        self.job_tasks: dict[int, asyncio.Task] = {}
        self.downloader_update_task: asyncio.Task | None = None
        self.spotdl_update_task: asyncio.Task | None = None

    def cancel_job(self, job_id: int):
        """Signal cancellation on the task's event loop, never from a worker thread."""
        job = self.store.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        task = self.job_tasks.get(job_id)
        if not (job and job["cancel_requested"] and task and not task.done()
                and job["stage"] not in COMMIT_STAGES):
            return False

        def interrupt():
            current = self.store.one("SELECT * FROM jobs WHERE id=?", (job_id,))
            if (current and current["cancel_requested"] and not task.done()
                    and current["stage"] not in COMMIT_STAGES):
                task.cancel()

        try:
            task.get_loop().call_soon_threadsafe(interrupt)
        except RuntimeError:
            # The process may be shutting down. The durable cancellation flag
            # remains authoritative and recovery acknowledges it on restart.
            return False
        return True

    def checkpoint(self, job, stage=None):
        # Helpers are also used directly for non-queued verification. Worker
        # entry points always require a real durable job before invoking them.
        if job.get("id") is not None:
            self.store.job_checkpoint(job["id"], stage)

    def report(self, job):
        return lambda level, message: self.store.event(level, message, job["user_id"], job["target"])

    async def bridge_request(self, job, directory: Path, name: str, request: dict, timeout=1800):
        # A known shared cooldown is not a reason to launch Beets and ask each
        # metadata plugin to fail (and print a full traceback) all over again.
        # Other bridge operations may be entirely local and must still run.
        if name in {"identify", "metadata"}:
            clock = self.store.one(
                "SELECT next_at FROM api_clock WHERE host=?", ("musicbrainz.org",)
            )
            until = float(clock["next_at"]) if clock else 0.0
            if until - time.time() > 5:
                raise DeferredOperation(
                    "musicbrainz.org: waiting for shared provider cooldown",
                    retry_at=until,
                )
        request_path = directory / f"{name}-request.json"
        result_path = directory / f"{name}-result.json"
        result_path.unlink(missing_ok=True)
        atomic_json(request_path, request)
        try:
            await run_process(
                [sys.executable, ROOT / "beets_bridge.py", request_path, result_path],
                self.report(job), timeout=timeout,
            )
        except ProcessError as exc:
            if exc.returncode != 75:
                raise
            marker = "WARNING DEFERRED "
            payload = None
            for line in reversed(exc.output):
                if line.startswith(marker):
                    try:
                        payload = json.loads(line[len(marker):])
                    except (TypeError, ValueError):
                        payload = None
                    break
            message = payload.get("message") if isinstance(payload, dict) and payload.get("message") else "Metadata provider temporarily unavailable"
            retry_at = payload.get("retry_at") if isinstance(payload, dict) else None
            raise DeferredOperation(message, retry_at=retry_at) from exc
        if not result_path.exists():
            raise RuntimeError("Metadata worker returned no result")
        return json.loads(result_path.read_text())

    async def bridge(self, job, track, directory, mode, **kwargs):
        if "source_urls" not in track:
            track = {**track, "source_urls": canonical_source_urls([
                origin["url"] for origin in self.store.origins_for_track(track["id"], track["user_id"])
            ] + [track.get("source_url", "")])}
        return await self.bridge_request(job, directory, mode,
                                         {"track": track, "user": track["user_id"], "mode": mode, **kwargs})

    async def metadata_for_recording(self, job, track, directory, mbid):
        return await self.bridge_request(job, directory, "metadata",
                                         {"mode": "metadata", "user": track["user_id"], "mbid": mbid})

    def _sources_for_track(self, track_id: str):
        return self.store.rows(
            """SELECT DISTINCT s.* FROM sources s JOIN memberships m ON m.source_id=s.id
               JOIN track_origins o ON o.id=m.origin_id WHERE o.track_id=?""", (track_id,),
        )

    async def rewrite_track_playlists(self, track_id: str):
        for source in self._sources_for_track(track_id):
            await asyncio.to_thread(write_playlist, self.store, source)

    @staticmethod
    def _backup_sqlite(source: Path, destination: Path):
        if not source.exists():
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(source)
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

    @staticmethod
    def _restore_sqlite(source: Path, destination: Path):
        if not source.exists():
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(source)
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

    async def backup_current(self, track: dict, directory: Path):
        path = Path(track["file_path"]).resolve() if track.get("file_path") else None
        if not path or not path.is_file():
            return None
        backup_file = directory / "previous-current.opus"
        await asyncio.to_thread(shutil.copy2, path, backup_file)
        beets_db = STATE / "beets" / track["user_id"] / "library.db"
        beets_backup = directory / "beets-before.sqlite"
        await asyncio.to_thread(self._backup_sqlite, beets_db, beets_backup)
        return {"path": str(path), "file": str(backup_file),
                "beets_db": str(beets_db), "beets_backup": str(beets_backup)}

    async def restore_current(self, backup):
        if not backup:
            return
        backup_file = Path(backup["file"])
        destination = Path(backup["path"])
        if backup_file.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(shutil.copy2, backup_file, destination)
        await asyncio.to_thread(self._restore_sqlite, Path(backup["beets_backup"]), Path(backup["beets_db"]))

    async def refresh_asset_fingerprint(self, track_id: str):
        asset = self.store.current_asset(track_id)
        if not asset:
            raise ValueError("No current asset exists to refresh")
        path = Path(asset["path"])
        before = path.stat()
        digest = await asyncio.to_thread(sha256_file, path)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise RuntimeError("Audio changed while its fingerprint was being updated")
        self.store.update("assets", asset["id"], sha256=digest,
                          size_bytes=after.st_size, mtime_ns=after.st_mtime_ns)

    async def usable_asset(self, track: dict, asset: dict | None) -> bool:
        if not asset:
            return False
        path = Path(asset["path"]).resolve()
        if not path.is_relative_to((LIBRARY / track["user_id"]).resolve()):
            return False
        try:
            if not path.is_file() or path.stat().st_size == 0:
                return False
            digest = await asyncio.to_thread(sha256_file, path)
            return bool(asset.get("sha256") and digest == asset["sha256"])
        except OSError:
            return False

    async def finish_delete(self, job, receipt, directory):
        """Retryable post-commit cleanup; never unlink a newly reused asset path."""
        result = receipt["result"]
        directory.mkdir(parents=True, exist_ok=True)
        try:
            await self.bridge(job, result["track"], directory, "forget")
            root = (LIBRARY / receipt["user_id"]).resolve()
            for recorded in result.get("paths", []):
                path = Path(recorded).resolve()
                if not path.is_relative_to(root):
                    raise ValueError("Refusing deletion outside this user's library")
                reused = self.store.one("SELECT 1 FROM assets WHERE path=? AND state='CURRENT'", (str(path),))
                if not reused:
                    path.unlink(missing_ok=True)
            from audio_editor import purge_track_files
            from audio_analysis_publish import finish_file_mutation
            await finish_file_mutation(purge_track_files, self.store, receipt["user_id"], result["track"]["id"])
            for source_id in result.get("sources", []):
                source = self.store.one("SELECT * FROM sources WHERE id=? AND user_id=?", (source_id, receipt["user_id"]))
                if source:
                    await asyncio.to_thread(write_playlist, self.store, source)
            self.store.finalize_receipt(receipt["operation_id"])
            shutil.rmtree(directory, ignore_errors=True)
        except Exception as exc:
            # The track row is gone. Keep cleanup in the durable queue rather
            # than creating an inaccessible FAILED track action.
            raise DeferredOperation(f"Deletion committed; cleanup will retry: {exc}") from exc
        return result

    async def finish_operation_receipt(self, job, receipt: dict, directory: Path):
        """Finish idempotent filesystem/playlist work after a transactional commit."""
        if receipt_state(receipt) == "FINALIZED":
            shutil.rmtree(directory, ignore_errors=True)
            return receipt["result"]
        result = receipt["result"]
        if result.get("kind") == "DELETED" and result.get("track"):
            return await self.finish_delete(job, receipt, directory)
        target_id = result.get("target_id")
        source_id = result.get("source_id")
        if target_id:
            await self.rewrite_track_playlists(target_id)
        if source_id and source_id != target_id:
            await self.rewrite_track_playlists(source_id)
        if result.get("kind") == "DEDUPLICATED" and target_id:
            current = self.store.one("SELECT * FROM tracks WHERE id=?", (target_id,))
            if current and current.get("file_path") and Path(current["file_path"]).is_file():
                comment_dir = STATE / "staging" / f"comment-{target_id}"
                comment_dir.mkdir(parents=True, exist_ok=True)
                await self.bridge(job, current, comment_dir, "comment", path=current["file_path"])
                await self.refresh_asset_fingerprint(target_id)
                shutil.rmtree(comment_dir, ignore_errors=True)
        if source_id and source_id != target_id and not result.get("source_orphan"):
            remaining = self.store.one("SELECT * FROM tracks WHERE id=?", (source_id,))
            if remaining and remaining.get("file_path") and Path(remaining["file_path"]).is_file():
                comment_dir = STATE / "staging" / f"comment-{source_id}"
                comment_dir.mkdir(parents=True, exist_ok=True)
                await self.bridge(job, remaining, comment_dir, "comment", path=remaining["file_path"])
                await self.refresh_asset_fingerprint(source_id)
                shutil.rmtree(comment_dir, ignore_errors=True)
        old_assets = list(result.get("old_assets") or [])
        if result.get("old_asset"):
            old_assets.append(result["old_asset"])
        new_path = Path(result["new_path"]).resolve() if result.get("new_path") else None
        user_root = (LIBRARY / receipt["user_id"]).resolve()
        seen_old_paths: set[Path] = set()
        for old_asset in old_assets:
            if not old_asset or not old_asset.get("path"):
                continue
            old_path = Path(old_asset["path"]).resolve()
            if old_path in seen_old_paths:
                continue
            seen_old_paths.add(old_path)
            if old_path != new_path and old_path.is_relative_to(user_root):
                old_path.unlink(missing_ok=True)
        if result.get("source_orphan") and source_id:
            if result.get("local_merge"):
                # The placeholder has no asset, path or beets item. Never
                # invoke beets deletion/lookup using the old video's title.
                if self.store.one("SELECT id FROM tracks WHERE id=?", (source_id,)):
                    if self.store.track_has_origins(source_id):
                        raise ValueError("Unexpected origins on the merged placeholder")
                    self.store.delete_track(source_id, receipt["user_id"])
            else:
                await self.cleanup_orphan_track(job, source_id)
        elif source_id and source_id != target_id:
            if self.store.one("SELECT id FROM tracks WHERE id=?", (source_id,)):
                self.store.complete_operation(source_id)
        if target_id and self.store.one("SELECT id FROM tracks WHERE id=?", (target_id,)):
            asset = self.store.current_asset(target_id)
            health = "AVAILABLE" if asset and Path(asset["path"]).is_file() else "MISSING"
            self.store.complete_operation(target_id, health=health)
        self.store.finalize_receipt(receipt["operation_id"])
        shutil.rmtree(directory, ignore_errors=True)
        return result

    async def activate_result(self, job, plan: dict, result: dict, receipt: dict,
                              operation: str, directory: Path):
        result = dict(result)
        final = Path(result["file_path"]).resolve()
        user_root = (LIBRARY / plan["working_track"]["user_id"]).resolve()
        if not final.is_relative_to(user_root) or not final.is_file():
            raise RuntimeError("Metadata worker returned an invalid destination")
        stat = final.stat()
        asset = {
            "path": str(final), "sha256": await asyncio.to_thread(sha256_file, final),
            "size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "downloader_name": receipt.get("downloader_name"),
            "downloader_version": receipt.get("downloader_version"), "source_url": plan["origin"]["url"],
        }
        warnings = result.pop("warnings", [])
        committed = self.store.commit_processed_identity(plan, result, asset, plan.get("action") or "process", operation)
        for warning in warnings:
            self.report(job)("WARNING", warning)
        await self.finish_operation_receipt(job, self.store.operation_receipt(operation), directory)
        self.report(job)("INFO", f"Saved: {result['matched_title']}")
        return committed

    async def recover_apply_state(self, job, source_track: dict, directory: Path, operation: str):
        """Resume after beets moved/wrote a file but before activation completed."""
        plan_path = directory / "identity-plan.json"
        request_path = directory / "apply-request.json"
        if not plan_path.is_file() or not request_path.is_file():
            return None
        saved = json.loads(plan_path.read_text())
        if saved.get("operation") != operation:
            return None
        plan = saved["plan"]
        request = json.loads(request_path.read_text())
        receipt_path = directory / "download-complete.json"
        receipt = json.loads(receipt_path.read_text()) if receipt_path.is_file() else {
            "downloader_name": "unknown", "downloader_version": "unknown", "source_url": plan["origin"]["url"],
        }
        result_path = directory / "apply-result.json"
        result = json.loads(result_path.read_text()) if result_path.is_file() else None
        candidate = None
        if result is None:
            recovered = await self.bridge(job, request["track"], directory, "inspect", path="", operation=operation)
            if recovered.pop("found", False):
                complete = recovered.pop("complete", False)
                if complete:
                    result = recovered
                else:
                    candidate = Path(recovered["file_path"])
        if result is not None:
            await self.activate_result(job, plan, result, receipt, operation, directory)
            return {"completed": True}
        if candidate and candidate.is_file():
            return {"completed": False, "plan": plan, "candidate": candidate,
                    "selected": request.get("selected"), "receipt": receipt, "overrides": request.get("overrides", {})}
        return None

    def queue_receipt_followup(self, receipt: dict | None):
        if not receipt:
            return False
        result = receipt.get("result") or {}
        if result.get("artwork_pending"):
            from artwork_jobs import queue_merge_followup
            queue_merge_followup(self.store, receipt)
        source_id = result.get("source_id")
        origin_id = result.get("reingest_origin_id")
        if not source_id or not origin_id:
            return False
        track = self.store.one("SELECT * FROM tracks WHERE id=?", (source_id,))
        if not track or track["health"] != "UNAVAILABLE" or track["operation_state"] != "IDLE":
            return False
        try:
            self.store.queue_track(source_id, receipt["user_id"], {"mode": "ingest", "origin_id": origin_id})
            self.store.event("INFO", "Queued remaining origin after identity split", receipt["user_id"], source_id)
            return True
        except (ValueError, LookupError):
            return False

    async def cleanup_orphan_track(self, job, track_id: str):
        if self.store.track_has_origins(track_id):
            return
        track = self.store.one("SELECT * FROM tracks WHERE id=?", (track_id,))
        if not track:
            return
        directory = STATE / "staging" / f"cleanup-{track_id}"
        directory.mkdir(parents=True, exist_ok=True)
        try:
            await self.bridge(job, track, directory, "delete", path=track.get("file_path") or "")
        except Exception as exc:
            self.report(job)("WARNING", f"Could not remove orphan beets item cleanly: {exc}")
        path = Path(track["file_path"]).resolve() if track.get("file_path") else None
        user_root = (LIBRARY / track["user_id"]).resolve()
        if path and path.is_relative_to(user_root):
            path.unlink(missing_ok=True)
        self.store.delete_track(track_id, track["user_id"])
        from audio_editor import purge_track_files
        from audio_analysis_publish import finish_file_mutation
        await finish_file_mutation(purge_track_files, self.store, track["user_id"], track_id)
        shutil.rmtree(directory, ignore_errors=True)

    async def process_delete(self, job, track, action: str, operation: str):
        directory = STATE / "staging" / track["id"]
        self.store.delete_track_with_receipt(track["id"], track["user_id"], operation, action)
        await self.finish_operation_receipt(job, self.store.operation_receipt(operation), directory)
        suffix = " and ignored" if action != "delete" else ""
        display = track.get("matched_title") or track["title"]
        self.report(job)("INFO", f"Deleted{suffix}: {display}")

    async def _download_candidate(self, job, track, origin, directory, operation, *, reuse_only=False):
        self.checkpoint(job, "downloading")
        receipt_path = directory / "download-complete.json"
        candidate = directory / f"temp_{track['id']}.opus"
        if candidate.is_file() and receipt_path.is_file():
            receipt = json.loads(receipt_path.read_text())
            if receipt.get("source_url") == origin["url"]:
                return candidate, receipt
        if operation == "refresh_suggestions" or reuse_only:
            raise ValueError("The existing audio for this review is missing; refresh suggestions again")
        current_origin = self.store.owned("track_origins", origin["id"], track["user_id"])
        if not current_origin["download_enabled"]:
            raise ValueError("This video is disabled. Enable it or choose another video.")
        candidate.unlink(missing_ok=True)
        receipt_path.unlink(missing_ok=True)
        try:
            candidate, receipt = await self.downloader.download(origin["url"], track["id"], directory, self.report(job))
            # A stop can race the final downloader output. It must win before
            # anything is published or this candidate is offered for approval.
            self.checkpoint(job, "identifying")
        except SourceAccessError as exc:
            self.checkpoint(job)
            self.store.update("track_origins", origin["id"], availability="UNAVAILABLE",
                              download_enabled=0, disabled_at=utcnow(),
                              disabled_reason=str(exc), last_error=str(exc))
            raise
        except DeferredOperation as exc:
            self.checkpoint(job)
            self.store.update("track_origins", origin["id"], availability="DEFERRED", last_error=str(exc))
            raise
        except JobCancelled:
            raise
        except Exception as exc:
            self.checkpoint(job)
            self.store.update("track_origins", origin["id"], availability="UNAVAILABLE", last_error=str(exc))
            raise
        if job.get("id") is not None:
            self.store.update("jobs", job["id"], download_failures=0)
        self.store.update("track_origins", origin["id"], availability="AVAILABLE", last_error=None, last_download_at=utcnow())
        self.store.update("tracks", track["id"], temp_path=str(candidate))
        self.report(job)("INFO", f"Downloaded candidate from {origin['provider']} for {operation}")
        return candidate, receipt

    async def _retain_review_audio(self, job, track, origin, directory):
        """Keep a pristine staged download, otherwise copy verified current audio."""
        self.checkpoint(job, "identifying")
        candidate = directory / f"temp_{track['id']}.opus"
        receipt_path = directory / "download-complete.json"
        receipt = json.loads(receipt_path.read_text()) if receipt_path.is_file() else {}
        if not candidate.is_file() or receipt.get("source_url") != origin["url"]:
            asset = self.store.current_asset(track["id"])
            if not asset or not await self.usable_asset(track, asset):
                raise ValueError("Verified existing audio is required to refresh suggestions")
            candidate = Path(asset["path"])
            receipt = {"source_url": origin["url"], "downloader_name": asset.get("downloader_name"),
                       "downloader_version": asset.get("downloader_version")}
        retained = directory.parent / f"{track['id']}-review-{job['id']}.opus"
        try:
            before = await asyncio.to_thread(sha256_file, candidate)
            await asyncio.to_thread(atomic_copy, candidate, retained)
            if await asyncio.to_thread(sha256_file, retained) != before:
                raise ValueError("The existing audio changed while preparing review; try again")
            self.checkpoint(job)
            return retained, receipt
        except BaseException:
            retained.unlink(missing_ok=True)
            raise

    async def _resolve_replacement(self, job, origin, directory):
        marker = directory / "replacement-source.json"
        if marker.is_file():
            saved = json.loads(marker.read_text())
            if saved.get("origin_id") == origin["id"]:
                return self.store.owned("track_origins", origin["id"], origin["user_id"])
        self.checkpoint(job, "resolving")
        source = {"provider": origin["provider"], "source_key": "video:" + origin["media_key"],
                  "url": origin["url"], "is_playlist": False}
        http = HttpPolicy(self.store, self.report(job))
        try:
            resolved = await asyncio.to_thread(PROVIDERS[origin["provider"]].resolve, source, http)
        except ApiDeferred as exc:
            self.checkpoint(job)
            if str(exc).startswith("Video is missing, private, or unavailable to the API"):
                message = "This replacement video is unavailable. Choose another video."
                self.store.update("track_origins", origin["id"], download_enabled=0, disabled_at=utcnow(),
                                  disabled_reason=message, availability="UNAVAILABLE", last_error=message)
                raise SourceAccessError(message) from exc
            raise
        self.checkpoint(job)
        if len(resolved.entries) != 1 or resolved.entries[0].key != origin["media_key"]:
            raise ValueError("The replacement URL did not resolve to the selected video")
        entry = resolved.entries[0]
        self.store.update("track_origins", origin["id"], title=entry.title, channel=entry.channel)
        atomic_json(marker, {"origin_id": origin["id"]})
        return self.store.owned("track_origins", origin["id"], origin["user_id"])

    async def _identification_choices(self, job, track, directory, candidate, origin=None):
        origin = origin or self.store.one(
            "SELECT * FROM track_origins WHERE track_id=? ORDER BY id LIMIT 1", (track["id"],)
        )
        # The selected audio origin is the seed, never an unrelated canonical title.
        seed = dict(track)
        if origin:
            original = snapshot(self.store, origin)
            seed.update({"title": origin["title"], "source_title": original["source_title"],
                         "source_channel": origin.get("channel"), "source_tags": original["tags"],
                         "source_basis": original["basis"], "origin_id": origin["id"]})
        self.checkpoint(job, "identifying")
        identified = await self.bridge(job, seed, directory, "identify", path=str(candidate))
        rejected = {row["mbid"] for row in self.store.rows(
            "SELECT mbid FROM origin_identity_rejections WHERE origin_id=?", (origin["id"],)
        )} if origin else set()
        rejected_top = bool(identified["choices"] and identified["choices"][0].get("mbid") in rejected)
        identified = {**identified, "choices": [choice for choice in identified["choices"] if choice.get("mbid") not in rejected]}
        if rejected_top:
            # Separating an upload is an explicit rejection of its old match.
            # Never promote the next candidate to an automatic strong match.
            identified["automatic"] = False
        choices = list(identified["choices"])
        if track.get("mbid"):
            if not any(choice.get("mbid") == track["mbid"] for choice in choices):
                try:
                    current = await self.metadata_for_recording(job, track, directory, track["mbid"])
                    choices.append(current)
                except DeferredOperation:
                    raise
                except Exception as exc:
                    self.report(job)("WARNING", f"Could not load current identity metadata: {exc}")
        if track.get("current_asset_id") and not track.get("temporary_candidate_sha256"):
            choices.append({
                "title": track.get("matched_title") or track["title"], "artist": "", "album": "",
                "mbid": track.get("mbid"), "similarity": 0.0,
                "description": "Keep current applied metadata (not a source reset)", "kind": "asis", "asis": True,
            })
        if origin:
            choices.append(source_choice(snapshot(self.store, origin)))
        return identified, choices

    def _select_automatic(self, action: str, track: dict, identified: dict):
        if action in {"ingest", "refresh_suggestions"} or track.get("temporary_candidate_sha256"):
            return None
        choices = identified["choices"]
        top = choices[0] if choices else None
        if action == "replace_source":
            # An alternative URL is an association chosen by the user. Only a
            # strong match to the confirmed recording may bypass fresh review.
            if (track.get("mbid") and identified["automatic"] and top
                    and top.get("mbid") == track["mbid"]):
                return top
            return None
        if action == "redownload" and track.get("mbid"):
            if not identified["automatic"] or not top or top.get("mbid") != track["mbid"]:
                raise ReplacementIdentityMismatch(
                    "The replacement audio did not strongly match the current confirmed recording. "
                    "The existing file was retained. Use Reprocess to review an identity change."
                )
            return top
        if action == "reprocess" and track.get("mbid") and top:
            if top.get("mbid") != track["mbid"]:
                return None
        if identified["automatic"] and top:
            return top
        return None

    async def ensure_temporary_audio(self, job, track, origin, candidate, receipt, directory):
        if track.get("current_asset_id") and not track.get("temporary_candidate_sha256"):
            return track
        if track.get("mbid"):
            return track
        digest = await asyncio.to_thread(sha256_file, candidate)
        asset = self.store.current_asset(track["id"])
        if (track.get("temporary_candidate_sha256") != digest
                or track.get("current_origin_id") != origin["id"]
                or not await self.usable_asset(track, asset)):
            self.checkpoint(job, "publishing")
            result = await self.bridge(job, track, directory, "temporary", path=str(candidate),
                                       source=snapshot(self.store, origin))
            final = Path(result["file_path"]).resolve()
            root = (LIBRARY / track["user_id"]).resolve()
            if not final.is_relative_to(root) or not final.is_file():
                raise ValueError("Invalid temporary audio destination")
            stat = final.stat()
            self.store.commit_temporary_audio(track["id"], origin["id"], result, {
                **receipt, "path": str(final), "sha256": await asyncio.to_thread(sha256_file, final),
                "size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            }, digest)
            # A legacy waiting file can be replaced by a new download before
            # the offline move-only migration. Remove that old publication only
            # after the new asset path has committed; never delete arbitrary
            # files or the immutable candidate in STATE/staging.
            if asset and asset["path"] != str(final):
                previous = Path(asset["path"])
                root = (LIBRARY / track["user_id"]).resolve()
                if (previous.parent == root / "Waiting for approval"
                        and previous.name == track["id"] + ".opus"
                        and previous.resolve().is_relative_to(root)
                        and not previous.parent.is_symlink()
                        and not previous.is_symlink()
                        and not self.store.one(
                            "SELECT 1 FROM assets WHERE path=? AND state='CURRENT'",
                            (str(previous),)
                        )):
                    previous.unlink(missing_ok=True)
        # Always retry exports, including after a crash following the DB commit.
        await self.rewrite_track_playlists(track["id"])
        return self.store.owned("tracks", track["id"], track["user_id"])

    async def _apply_candidate(self, job, source_track, origin, selected, candidate,
                               receipt, action, operation_id, directory,
                               overrides=None, persisted_plan=None):
        self.checkpoint(job, "applying")
        replacing_source = action == "replace_source"
        if replacing_source:
            chosen_mbid = (selected or {}).get("mbid") or (selected or {}).get("tags", {}).get("mb_trackid")
            if source_track.get("mbid") and chosen_mbid != source_track["mbid"]:
                raise ReplacementIdentityMismatch(
                    "The alternative video must match the confirmed recording. Existing audio was retained. "
                    "Review the current track's identity separately before replacing its source."
                )
            existing = self.store.one(
                "SELECT id FROM tracks WHERE user_id=? AND mbid=? AND id<>?",
                (source_track["user_id"], chosen_mbid, source_track["id"]),
            ) if chosen_mbid else None
            if existing:
                raise ReplacementIdentityMismatch(
                    "This recording already exists in the library. The alternative URL was retained on "
                    "this track, but its audio was not activated. Review the two tracks before merging them."
                )
        # Old approval lists offered "keep current/source tags" before there
        # was a temporary beets item. Do not accidentally approve its placeholder
        # album when resuming such a list after an upgrade.
        if selected and selected.get("asis") and source_track.get("temporary_candidate_sha256"):
            selected = source_choice(snapshot(self.store, origin))
        if selected and selected.get("kind") == "source":
            action = "restore_source"
        plan_path = directory / "identity-plan.json"
        if persisted_plan is not None:
            plan = persisted_plan
        elif plan_path.is_file():
            saved = json.loads(plan_path.read_text())
            plan = saved["plan"] if saved.get("operation") == operation_id else None
        else:
            plan = None
        if plan is None:
            if (self.album_manager and selected and selected.get("mbid")
                    and not selected.get("asis") and not source_track.get("release_id")
                    and not (overrides or {}).get("release_id") and origin):
                preference = self.album_manager.preferred_release(
                    source_track["user_id"], origin["id"], selected["mbid"])
                if preference:
                    overrides = {**(overrides or {}), "release_id": preference}
            plan = self.store.identity_plan(source_track["id"], origin["id"], selected, action,
                                            replacement=replacing_source)
            plan["action"] = action
            if selected and selected.get("kind") == "source":
                plan["metadata_source"], plan["metadata_edited"] = "source", bool(overrides)
            elif selected and not selected.get("asis"):
                plan["metadata_source"], plan["metadata_edited"] = "musicbrainz", bool(set(overrides or {}) & {"artist", "title", "album"})
            else:
                plan["metadata_source"] = source_track.get("metadata_source", "unknown")
                plan["metadata_edited"] = bool(source_track.get("metadata_edited") or overrides)
            atomic_json(plan_path, {"operation": operation_id, "plan": plan})
        # An earlier rejected attempt may have persisted identity-plan.json.
        # Re-read the DB on EVERY attempt: selective unblocking must take effect
        # on Retry, and a newly blocked identity must not slip through a stale plan.
        plan["ignored"] = self.store.ignored_recording(
            source_track["user_id"], plan.get("selected_mbid"),
        )
        if plan["ignored"]:
            if action == "ingest" and not source_track.get("current_asset_id"):
                self.store.ignore_identified_origin(origin["id"], plan["selected_mbid"],
                                                     selected.get("title") or source_track["title"], operation_id)
                shutil.rmtree(directory, ignore_errors=True)
                self.report(job)("INFO", "Ignored music was rediscovered and skipped")
                return {"ignored": True, "target_id": None}
            raise ValueError("The selected identity is in this user's ignored-music list")
        target_track = dict(plan["working_track"])
        target_track["source_url"] = origin["url"]
        target_track["artwork_origin_id"] = origin["id"]
        target_track["artwork_extra_origin_id"] = origin["id"]
        if plan["route"] == "split":
            target_track["artwork_track_id"] = source_track["id"]
            target_track["artwork_split"] = True
        target_track["source_urls"] = canonical_source_urls(
            ([o["url"] for o in self.store.origins_for_track(target_track["id"], target_track["user_id"])]
             if plan["route"] != "split" else []) + [origin["url"]] + plan.get("associated_source_urls", [])
        )
        target_asset = self.store.current_asset(target_track["id"])
        if plan["route"] == "existing" and await self.usable_asset(target_track, target_asset):
            self.store.commit_existing_identity(plan, action, operation_id)
            operation_receipt = self.store.operation_receipt(operation_id)
            await self.finish_operation_receipt(job, operation_receipt, directory)
            return {"target_id": operation_receipt["result"]["target_id"], "deduplicated": True}
        backup = None
        result = None
        if plan["route"] == "in_place" and source_track.get("file_path"):
            backup = await self.backup_current(source_track, directory)
        try:
            result_path = directory / "apply-result.json"
            phase = publication_phase(self.store.operation_receipt(operation_id),
                                      result_exists=result_path.is_file(), candidate_exists=True)
            if phase == "PUBLISHED":
                result = json.loads(result_path.read_text())
            else:
                # The reviewed candidate is an immutable approval receipt. Beets
                # rewrites Opus tags *before* all provider calls have completed;
                # a MusicBrainz cooldown must not mutate the reviewed bytes and
                # invalidate the user's choice on the next attempt.
                working = directory / "apply-working.opus"
                if Path(candidate).resolve() != working.resolve():
                    await asyncio.to_thread(atomic_copy, candidate, working)
                result = await self.bridge(job, target_track, directory, "apply", path=str(working),
                                           selected=selected, operation=operation_id, overrides=overrides or {})
                phase = PUBLICATION.send(phase, "swap")
            PUBLICATION.send(phase, "commit")
            return await self.activate_result(job, plan, result, receipt, operation_id, directory)
        except Exception:
            if not self.store.operation_receipt(operation_id):
                if result and result.get("file_path"):
                    try:
                        await self.bridge(job, target_track, directory, "delete", path=result["file_path"])
                    except Exception as cleanup_error:
                        self.report(job)("WARNING", f"Could not remove an uncommitted replacement cleanly: {cleanup_error}")
                        final = Path(result["file_path"]).resolve()
                        user_root = (LIBRARY / target_track["user_id"]).resolve()
                        old_path = Path(backup["path"]).resolve() if backup else None
                        if final.is_relative_to(user_root) and final != old_path:
                            final.unlink(missing_ok=True)
                await self.restore_current(backup)
            raise

    async def repair_tags(self, job, track, directory, operation, mode="repair"):
        """Repair a staged copy, then swap atomically; retry never re-downloads."""
        asset = self.store.current_asset(track["id"])
        if not asset:
            raise ValueError("No current audio asset to repair")
        path = Path(asset["path"]).resolve()
        if not path.is_relative_to((LIBRARY / track["user_id"]).resolve()):
            raise ValueError("Refusing repair outside this user's library")
        manifest_file = directory / "repair-plan.json"
        if manifest_file.exists():
            manifest = json.loads(manifest_file.read_text())
            if manifest["asset_id"] != asset["id"] or manifest["path"] != str(path):
                raise ValueError("Current asset changed since repair began")
        else:
            before = await asyncio.to_thread(sha256_file, path)
            if asset.get("sha256") and before != asset["sha256"]:
                raise ValueError("Audio hash changed externally; review or redownload it before tag repair")
            staged = directory / "repaired.opus"
            if mode == "language_reverse":
                from language_reverse import key as undo_key
                payload = json.loads(job["payload"])
                snapshot = self.store.setting(undo_key(track["user_id"], track["id"]), {}) or {}
                undo = STATE / "language-undo" / track["user_id"] / (
                    track["id"] + "-" + payload["restore_sha"] + ".opus")
                if (payload.get("expected_after") != before
                        or payload.get("asset_id") != asset["id"]
                        or payload.get("backup_path") != str(undo)
                        or undo.is_symlink() or not undo.is_file()
                        or await asyncio.to_thread(sha256_file, undo) != payload["restore_sha"]
                        or track["mbid"] != payload.get("mbid")
                        or track.get("release_id") != payload.get("release_id")):
                    raise ValueError("Original snapshot or confirmed recording changed; refusing reverse")
                if snapshot.get("state") == "applied" and (
                    snapshot.get("after") != before or snapshot.get("before") != payload["restore_sha"]
                ):
                    raise ValueError("A newer language update replaced the requested undo snapshot")
                await asyncio.to_thread(shutil.copy2, undo, staged)
            else:
                await asyncio.to_thread(shutil.copy2, path, staged)
                await self.bridge(job, track, directory, mode, path=str(staged))
            language_report = None
            if mode in {"language", "language_reverse"}:
                from localized_names import language_change_report
                language_report = await asyncio.to_thread(language_change_report, path, staged)
            manifest = {"asset_id": asset["id"], "path": str(path), "staged": str(staged),
                        "before": before, "after": await asyncio.to_thread(sha256_file, staged)}
            if language_report is not None:
                manifest["language_report"] = language_report
            atomic_json(manifest_file, manifest)
        actual = await asyncio.to_thread(sha256_file, path)
        self.checkpoint(job, "applying")
        if mode == "language" and actual == manifest["before"]:
            # A separate, persistent original-byte snapshot permits manual
            # recovery even after the normal repair staging directory is gone.
            backup_path = STATE / "language-undo" / track["user_id"] / (
                track["id"] + "-" + manifest["before"] + ".opus")
            if not backup_path.is_file():
                backup_path.parent.mkdir(parents=True, exist_ok=True)
                if shutil.disk_usage(backup_path.parent).free < path.stat().st_size + 256 * 1024 * 1024:
                    raise ValueError("Not enough SSD space for language-tag undo backup")
                await asyncio.to_thread(atomic_copy, path, backup_path)
            if await asyncio.to_thread(sha256_file, backup_path) != manifest["before"]:
                raise ValueError("Language undo backup is missing or corrupt")
        swap = swap_phase(actual, manifest["before"], manifest["after"])
        if swap == SwapPhase.STAGED:
            staged = Path(manifest["staged"])
            if await asyncio.to_thread(sha256_file, staged) != manifest["after"]:
                raise ValueError("Staged repair changed; refusing replacement")
            await asyncio.to_thread(atomic_copy, staged, path)
        elif swap == SwapPhase.CONFLICT:
            raise ValueError("Audio changed while repair was pending; original was not overwritten")
        refreshed = await self.bridge(job, track, directory, "refresh", path=str(path))
        stat = path.stat()
        digest = await asyncio.to_thread(sha256_file, path)
        if digest != manifest["after"]:
            raise ValueError("Audio changed during beets synchronization")
        payload = json.loads(job["payload"])
        matched = (payload.get("previous_matched_title") or refreshed.get("matched_title")
                   if mode == "language_reverse" else
                   refreshed.get("matched_title") if mode == "language" else None)
        self.store.commit_repair(track["id"], asset["id"],
                                 {"sha256": digest, "size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns},
                                 refreshed.get("beets_id"), operation, action=mode,
                                 matched_title=matched)
        if mode in {"language", "language_reverse"}:
            from language_reverse import key as undo_key
            setting = undo_key(track["user_id"], track["id"])
            if mode == "language":
                self.store.set_setting(setting, {
                    "state": "applied", "before": manifest["before"],
                    "after": manifest["after"], "backup_path": str(
                        STATE / "language-undo" / track["user_id"] / (
                            track["id"] + "-" + manifest["before"] + ".opus")),
                    "previous_matched_title": track.get("matched_title"),
                    "asset_id": asset["id"], "path": str(path),
                    "mbid": track["mbid"], "release_id": track.get("release_id"),
                })
            else:
                self.store.set_setting(setting, {
                    "state": "reversed", "before": digest,
                    "after": manifest["before"], "asset_id": asset["id"],
                    "mbid": track["mbid"], "release_id": track.get("release_id"),
                })
        shutil.rmtree(directory, ignore_errors=True)
        self.report(job)(
            "INFO",
            ("Reversed English-name update. " + manifest.get("language_report", "") +
             " Original Opus tags restored; no download or identity/path change.")
            if mode == "language_reverse" else
            manifest.get("language_report", "English-first tags updated; MusicBrainz identity unchanged.")
            if mode == "language" else
            "Updated source links without downloading or re-encoding" if mode == "source_links" else
            "Repaired discovery and loudness tags without redownloading or changing identity")

    async def process_track(self, job):
        self.store.job_checkpoint(job["id"])
        payload = json.loads(job["payload"])
        mode = payload.get("mode", "ingest")
        if mode == "language_change":
            from language_review_publish import process
            await process(self, job)
            return
        if mode == "audio_analysis":
            from audio_analysis_publish import process
            await process(self, job)
            return
        if mode == "artwork":
            from artwork_jobs import process
            await process(self, job)
            return
        if mode == "audio_edit":
            from audio_editor import process
            await process(self, job)
            return
        operation = payload.get("operation", str(job["id"]))
        directory = STATE / "staging" / job["target"]
        if mode == "spotify_resolve":
            from spotify_library import process_resolution
            resolved_job = await process_resolution(self, job, directory)
            if resolved_job:
                await self.process_track(resolved_job)
            return
        if mode in {"spotify_link", "spotify_audio"}:
            from spotify_library import process_link
            await process_link(self, job, directory)
            return
        completed = self.store.operation_receipt(operation)
        if completed:
            self.checkpoint(job, "applying")
            try:
                await self.finish_operation_receipt(job, completed, directory)
            except Exception as exc:
                if mode == "merge_local":
                    raise DeferredOperation(f"Local merge committed; cleanup will retry: {exc}") from exc
                raise
            return
        track = self.store.owned("tracks", job["target"], job["user_id"])
        if mode == "merge_local":
            target = self.store.owned("tracks", payload["target_id"], job["user_id"])
            asset = self.store.current_asset(target["id"])
            if (not asset or asset["id"] != payload["asset_id"]
                    or asset["sha256"] != payload["asset_sha256"]
                    or not await self.usable_asset(target, asset)):
                raise ValueError("Destination audio is missing or changed; verify it before merging")
            self.checkpoint(job, "applying")
            self.store.commit_local_merge(job, payload, operation)
            try:
                await self.finish_operation_receipt(job, self.store.operation_receipt(operation), directory)
            except Exception as exc:
                raise DeferredOperation(f"Local merge committed; cleanup will retry: {exc}") from exc
            self.report(job)("INFO", "Merged unavailable entry into existing local music; discovery and playlists retained")
            return
        if mode == "publish_waiting":
            pending = json.loads(track["pending_operation"] or "{}")
            origin = self.store.owned("track_origins", pending["origin_id"], track["user_id"])
            candidate = Path(track["temp_path"])
            receipt_file = directory / "download-complete.json"
            receipt = json.loads(receipt_file.read_text()) if receipt_file.exists() else {"source_url": origin["url"]}
            await asyncio.to_thread(capture_source, self.store, origin, candidate)
            await self.ensure_temporary_audio(job, track, origin, candidate, receipt, directory)
            self.store.pause_for_approval(track["id"], json.loads(track["choices"]), pending, str(candidate))
            return
        action = payload.get("action") or payload.get("pending_action") or mode
        if mode in {"delete", "delete_ignore", "delete_ignore_urls"}:
            await self.process_delete(job, track, mode, operation)
            return
        self.store.set_operation(track["id"], "RUNNING", action)
        directory.mkdir(parents=True, exist_ok=True)
        plan_file = directory / "operation.json"
        previous_plan = json.loads(plan_file.read_text()) if plan_file.exists() else {}
        first_attempt = previous_plan.get("operation") != operation
        if first_attempt:
            if mode in {"refresh_suggestions", "replace_source"} and (directory / "apply-request.json").exists():
                raise ValueError("Retry the previous metadata application before starting a new operation")
            if mode == "replace_source" and (
                payload.get("expected_mbid") != track["mbid"]
                or payload.get("expected_asset_id") != track["current_asset_id"]
            ):
                raise ValueError("The current audio or identity changed; review the track before replacing its source")
            retained = None
            if mode == "refresh_suggestions":
                origin = self.store.owned("track_origins", payload["origin_id"], track["user_id"])
                if origin["track_id"] != track["id"]:
                    raise ValueError("The current audio origin no longer belongs to this track")
                retained, retained_receipt = await self._retain_review_audio(job, track, origin, directory)
            try:
                self.checkpoint(job)
                shutil.rmtree(directory, ignore_errors=True)
                directory.mkdir(parents=True, exist_ok=True)
                atomic_json(plan_file, {"operation": operation, "action": action, "origin_id": payload.get("origin_id")})
                if retained:
                    candidate = directory / f"temp_{track['id']}.opus"
                    await asyncio.to_thread(atomic_copy, retained, candidate)
                    atomic_json(directory / "download-complete.json", retained_receipt)
                    self.store.update("tracks", track["id"], temp_path=str(candidate))
            finally:
                if retained:
                    retained.unlink(missing_ok=True)
        if mode in {"repair", "source_links", "language", "language_reverse"}:
            await self.repair_tags(job, track, directory, operation, mode)
            return
        if mode == "comment":
            asset = self.store.current_asset(track["id"])
            if not asset or not Path(asset["path"]).is_file():
                raise ValueError("No current audio file exists for the discovery comment")
            await self.bridge(job, track, directory, "comment", path=asset["path"])
            await self.refresh_asset_fingerprint(track["id"])
            self.store.complete_operation(track["id"], health="AVAILABLE")
            shutil.rmtree(directory, ignore_errors=True)
            return
        if payload.get("selection_id"):
            selection_file = directory / "reviewed-selection.json"
            previous_selection = json.loads(selection_file.read_text()) if selection_file.exists() else {}
            if previous_selection.get("id") != payload["selection_id"]:
                if (directory / "apply-request.json").exists():
                    raise ValueError("A previous metadata application needs recovery before a new selection")
                (directory / "identity-plan.json").unlink(missing_ok=True)
                atomic_json(selection_file, {"id": payload["selection_id"]})
        if (directory / "apply-request.json").exists():
            self.checkpoint(job, "applying")
        recovery = await self.recover_apply_state(job, track, directory, operation)
        if recovery:
            if recovery["completed"]:
                return
            plan = recovery["plan"]
            await self._apply_candidate(job, track, plan["origin"], recovery["selected"], recovery["candidate"],
                                        recovery["receipt"], plan.get("action") or action, operation, directory,
                                        recovery.get("overrides", {}), persisted_plan=plan)
            return
        if mode in {"retag", "restore_source"}:
            asset = self.store.current_asset(track["id"])
            if not asset or not Path(asset["path"]).is_file():
                raise ValueError("No current audio file exists to retag")
            if payload.get("reviewed_correction") and not await self.usable_asset(track, asset):
                raise ValueError("Current audio changed or is outside this library; verify it before correcting metadata")
            candidate = directory / f"temp_{track['id']}.opus"
            if not candidate.is_file():
                await asyncio.to_thread(shutil.copy2, asset["path"], candidate)
            origin = self.store.one("SELECT * FROM track_origins WHERE id=?", (track["current_origin_id"],))
            if not origin:
                raise ValueError("The current audio has no origin")
            receipt = {"downloader_name": asset.get("downloader_name"), "downloader_version": asset.get("downloader_version"), "source_url": origin["url"]}
            atomic_json(directory / "download-complete.json", receipt)
            selected = payload.get("selected") if mode == "restore_source" else {"asis": True, "mbid": track.get("mbid")}
            overrides = payload.get("overrides", {})
            if overrides.get("mbid"):
                selected = await self.metadata_for_recording(job, track, directory, overrides["mbid"])
            await self._apply_candidate(job, track, origin, selected, candidate, receipt, mode, operation, directory, overrides)
            return
        origin = self.store.owned("track_origins", payload["origin_id"], track["user_id"])
        if origin["track_id"] != track["id"]:
            raise ValueError("Selected origin no longer belongs to this track")
        if action == "replace_source":
            origin = await self._resolve_replacement(job, origin, directory)
        candidate, receipt = await self._download_candidate(
            job, track, origin, directory, action, reuse_only=bool(payload.get("reviewed_correction")),
        )
        self.checkpoint(job, "identifying")
        if action != "refresh_suggestions" and not (directory / "apply-request.json").exists():
            await asyncio.to_thread(capture_source, self.store, origin, candidate)
        # A replacement is reviewed against the existing playable audio. Never
        # replace an already playable temporary album before that review either.
        if action != "refresh_suggestions" and not (action == "replace_source" and track.get("current_asset_id")):
            track = await self.ensure_temporary_audio(job, track, origin, candidate, receipt, directory)
        self.checkpoint(job, "identifying")
        selected = payload.get("selected") if mode == "resume" else None
        candidate_digest = await asyncio.to_thread(sha256_file, candidate)
        review_again = mode == "resume" and (
            not payload.get("candidate_sha256") or payload["candidate_sha256"] != candidate_digest
        )
        if review_again:
            selected = None
            # A failed pre-apply attempt may have saved an identity plan for the
            # previous audio. Fresh approval must not reuse that obsolete route.
            for name in ("identity-plan.json", "apply-request.json", "apply-result.json"):
                (directory / name).unlink(missing_ok=True)
            self.report(job)("WARNING", "Approval no longer matches the staged audio. Fresh review is required.")
        if selected is None:
            identified, choices = await self._identification_choices(job, track, directory, candidate, origin)
            save_identification_report(self.store, origin, track, identified, candidate_digest)
            selected = None if review_again else self._select_automatic(action, track, identified)
            if selected is None:
                pending = {"action": action, "origin_id": origin["id"], "operation": operation,
                           "candidate_sha256": candidate_digest}
                self.checkpoint(job)
                self.store.pause_for_approval(track["id"], choices, pending, str(candidate))
                self.report(job)("INFO", f"Metadata needs approval (beets: {identified['recommendation']})")
                return
        if selected and selected.get("manual"):
            selected = await self.metadata_for_recording(job, track, directory, selected["mbid"])
        await self._apply_candidate(job, track, origin, selected, candidate, receipt, action,
                                    operation, directory, payload.get("overrides", {}))

    async def process_source(self, job):
        self.checkpoint(job)
        with self.store.db() as con:
            con.execute("BEGIN IMMEDIATE")
            source = con.execute("SELECT * FROM sources WHERE id=? AND user_id=?",
                                 (job["target"], job["user_id"])).fetchone()
            if not source or source["status"] in SOURCE_INACTIVE:
                raise JobCancelled("Archived or purging sources cannot synchronize")
            source = dict(source)
            self.store.transition_source(con, source["id"], source["user_id"], "start", error=None)
        http = HttpPolicy(self.store, self.report(job))
        if source["provider"] == "spotify":
            snapshot = await self.spotdl.scan(source, self.report(job))
        else:
            snapshot = await asyncio.to_thread(PROVIDERS[source["provider"]].resolve, source, http)
        self.checkpoint(job)
        stats = self.store.apply_snapshot(source, snapshot)
        source = self.store.owned("sources", source["id"], source["user_id"])
        await asyncio.to_thread(write_playlist, self.store, source)
        self.report(job)("INFO", f"Source synchronized: {snapshot.title} ({stats['entries']} entries, {stats['ignored']} ignored)")

    async def process_integrity(self, job):
        user = self.store.require_user(job["user_id"])
        tracks = self.store.rows("SELECT * FROM tracks WHERE user_id=?", (user,))
        directory = STATE / "staging" / f"integrity-{user}"
        directory.mkdir(parents=True, exist_ok=True)
        audit = await self.bridge_request(job, directory, "audit-many",
                                          {"mode": "audit_many", "user": user, "tracks": tracks}, timeout=1800) if tracks else {}
        issues: list[dict] = []
        expected_paths: set[Path] = set()
        user_root = (LIBRARY / user).resolve()
        for track in tracks:
            asset = self.store.current_asset(track["id"])
            if not asset:
                # Catalog-only sources are awaiting an audio link, not lost files.
                if self.store.one(
                    "SELECT 1 FROM track_origins WHERE track_id=? AND downloadable=0",
                    (track["id"],),
                ) and not self.store.one(
                    "SELECT 1 FROM track_origins WHERE track_id=? AND downloadable=1",
                    (track["id"],),
                ):
                    continue
                if track["health"] == "UNAVAILABLE" and track["operation_state"] in {"QUEUED", "RUNNING", "DEFERRED", "NEEDS_APPROVAL"}:
                    continue
                issues.append({"issue_key": f"track:{track['id']}:no-current-asset", "track_id": track["id"],
                               "kind": "NO_CURRENT_ASSET", "severity": "ERROR", "message": "No current audio asset is recorded."})
                self.store.update("tracks", track["id"], health="MISSING")
                continue
            path = Path(asset["path"]).resolve()
            expected_paths.add(path)
            if not path.is_relative_to(user_root):
                issues.append({"issue_key": f"track:{track['id']}:outside-library", "track_id": track["id"],
                               "asset_id": asset["id"], "kind": "PATH_OUTSIDE_LIBRARY", "severity": "ERROR",
                               "message": "The current asset path is outside this user's library.", "details": {"path": str(path)}})
                self.store.update("tracks", track["id"], health="MISSING")
                continue
            if not path.is_file():
                issues.append({"issue_key": f"track:{track['id']}:missing-file", "track_id": track["id"],
                               "asset_id": asset["id"], "kind": "MISSING_FILE", "severity": "ERROR",
                               "message": "The current audio file is missing.", "details": {"path": str(path)}})
                self.store.update("tracks", track["id"], health="MISSING")
                continue
            stat = path.stat()
            tags = await asyncio.to_thread(inspect_tags, path, track.get("discovered_at"), [o["url"] for o in self.store.origins_for_track(track["id"], user)])
            messages = {
                "DISCOVERY_COMMENT_MISMATCH": "COMMENT or DESCRIPTION differs from the expected discovery date.",
                "SOURCE_COMMENT_MISMATCH": "COMMENT or DESCRIPTION needs the current source URLs.",
                "LOUDNESS_MISSING": "Opus gain or playback peak is missing; Navidrome may skip normalization.",
                "LOUDNESS_INVALID": "Loudness metadata contains invalid gain or peak values.",
                "LOUDNESS_POLICY_UNKNOWN": "Loudness reference has not been verified by the current pipeline.",
                "LOUDNESS_CONFLICT": "A conventional gain tag can override the Opus R128 gain.",
                "UNREADABLE_TAGS": "The Opus metadata could not be read.",
            }
            for kind in tags["issues"]:
                issues.append({"issue_key": f"track:{track['id']}:{kind.lower()}", "track_id": track["id"],
                               "asset_id": asset["id"], "kind": kind,
                               "severity": "ERROR" if kind == "UNREADABLE_TAGS" else "WARNING",
                               "message": messages[kind], "details": {"path": str(path)}})
            digest = asset.get("sha256")
            if not digest or asset.get("size_bytes") != stat.st_size or asset.get("mtime_ns") != stat.st_mtime_ns:
                actual = await asyncio.to_thread(sha256_file, path)
                if digest and actual != digest:
                    issues.append({"issue_key": f"track:{track['id']}:hash-mismatch", "track_id": track["id"],
                                   "asset_id": asset["id"], "kind": "HASH_MISMATCH", "severity": "WARNING",
                                   "message": "The audio file changed after it was activated.", "details": {"path": str(path)}})
                else:
                    self.store.update("assets", asset["id"], sha256=actual, size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
            beets = audit.get(track["id"], {})
            if not beets.get("found"):
                issues.append({"issue_key": f"track:{track['id']}:beets-missing", "track_id": track["id"],
                               "asset_id": asset["id"], "kind": "BEETS_MISSING", "severity": "WARNING",
                               "message": "The track is missing from this user's beets library."})
            elif Path(beets["path"]).resolve() != path:
                issues.append({"issue_key": f"track:{track['id']}:beets-path", "track_id": track["id"],
                               "asset_id": asset["id"], "kind": "BEETS_PATH_MISMATCH", "severity": "WARNING",
                               "message": "Beets points to a different path than the active asset.",
                               "details": {"asset": str(path), "beets": beets["path"]}})
            self.store.update("tracks", track["id"], health="AVAILABLE")
        historical_assets = self.store.rows(
            "SELECT a.* FROM assets a JOIN tracks t ON t.id=a.track_id WHERE t.user_id=? AND a.state<>'CURRENT'", (user,),
        )
        for historical in historical_assets:
            historical_path = Path(historical["path"]).resolve()
            if historical_path.is_file() and historical_path.is_relative_to(user_root):
                expected_paths.add(historical_path)
                current = self.store.current_asset(historical["track_id"])
                if not current or Path(current["path"]).resolve() != historical_path:
                    issues.append({"issue_key": f"asset:{historical['id']}:retained-replacement", "track_id": historical["track_id"],
                                   "asset_id": historical["id"], "kind": "REPLACED_ASSET_RETAINED", "severity": "WARNING",
                                   "message": "A replaced audio file is still present on disk.", "details": {"path": str(historical_path)}})
        if user_root.exists():
            for path in user_root.rglob("*.opus"):
                resolved = path.resolve()
                if resolved not in expected_paths:
                    issues.append({"issue_key": f"orphan:{resolved}", "kind": "ORPHAN_FILE", "severity": "WARNING",
                                   "message": "An Opus file is not referenced by the application database.", "details": {"path": str(resolved)}})
        self.store.replace_integrity_issues(user, issues)
        self.store.set_setting(f"integrity_last:{user}", utcnow())
        shutil.rmtree(directory, ignore_errors=True)
        self.report(job)("INFO", f"Library verification finished: {len(issues)} issue(s)")

    async def _run_job(self, job):
        self.store.job_checkpoint(job["id"])
        if job["kind"] == "sync":
            await self.process_source(job)
        elif job["kind"] == "track":
            await self.process_track(job)
        elif job["kind"] == "purge_source":
            from source_purge import process
            await process(self, job)
        elif job["kind"] == "integrity":
            await self.process_integrity(job)
        elif job["kind"] == "album":
            from album_management import process
            await process(self, job)
        else:
            raise ValueError("Unknown job type")

    async def work(self):
        from artwork_bulk import RepairPreparation, REPAIR
        from artwork_repair import quarantine_shared
        from audio_analysis_publish import finish_file_mutation
        preparation = RepairPreparation(self.store)
        self.artwork_preparation = preparation
        try:
            # Existing queued repairs also benefit after an upgrade. Only
            # libraries with an explicit repair already pending are cleaned.
            for row in self.store.rows("SELECT DISTINCT j.user_id FROM jobs j WHERE "
                    "j.state='PENDING' AND j.kind='track' AND j.cancel_requested=0 "
                    "AND json_extract(j.payload,'$.album_art') IS NULL AND " + REPAIR):
                _, warnings = await finish_file_mutation(quarantine_shared, self.store, row["user_id"])
                for warning in warnings:
                    self.store.event("WARNING", warning, user=row["user_id"])
            await self._work(preparation)
        finally:
            await preparation.close()
            self.artwork_preparation = None

    async def _work(self, preparation):
        while not self.stopping.is_set():
            # When MusicBrainz is in a *provider* cooldown (>5 s), don't
            # repeatedly claim dozens of tracks only to defer them to the
            # same deadline. Leave them queued and keep non-track maintenance
            # and any already-committing work runnable. A normal 1.1-second
            # request slot does not prevent ingesting tracks.
            clock = self.store.one(
                "SELECT next_at FROM api_clock WHERE host=?",
                ("musicbrainz.org",),
            )
            pause_until = float(clock["next_at"]) if clock else 0.0
            skip_tracks = pause_until > time.time() + 5
            job = self.store.claim(skip_tracks=skip_tracks, ready_artwork=preparation.prime())
            if not job:
                sleep_for = (min(5.0, max(0.5, pause_until - time.time() - 4.0))
                             if skip_tracks and not preparation.tasks else 0.2 if preparation.tasks else 2.0)
                if getattr(self, "album_events", None):
                    await self.album_events.idle(sleep_for)
                else:
                    await asyncio.sleep(sleep_for)
                continue
            payload = json.loads(job["payload"])
            kind = payload.get("action") or payload.get("mode") or job["kind"]
            events = getattr(self, "album_events", None)
            album_job = job["kind"] == "album" or payload.get("album_art")
            if events and album_job:
                events.signal(job["user_id"])
            task = asyncio.create_task(self._run_job(job))
            self.job_tasks[job["id"]] = task
            try:
                await task
                self.store.finish_job(job["id"])
                if self.audio_analysis and payload.get("mode") != "audio_analysis":
                    self.audio_analysis.wake.set()
                if job["kind"] == "track":
                    self.queue_receipt_followup(self.store.operation_receipt(payload.get("operation")))
            except asyncio.CancelledError:
                # Shutdown still cancels the worker. A user stop cancels only
                # the child task and leaves this worker to claim the next job.
                if asyncio.current_task().cancelling():
                    raise
                current = self.store.one("SELECT * FROM jobs WHERE id=?", (job["id"],))
                if not current or not current["cancel_requested"]:
                    raise
                self.store.finish_cancelled_job(job["id"])
                self.report(job)("INFO", "Stopped this source operation; existing audio was retained")
            except JobCancelled:
                self.store.finish_cancelled_job(job["id"])
                self.report(job)("INFO", "Stopped this source operation; existing audio was retained")
            except SourceAccessError as exc:
                self.store.fail_job(job, str(kind), str(exc), stopped=True)
                self.report(job)("WARNING", f"Source stopped: {exc}")
            except (DeferredOperation, ApiDeferred) as exc:
                retry_at = self.store.defer_job(
                    job["id"], str(exc), retry_at=getattr(exc, "retry_at", None),
                    download_failure=getattr(exc, "download_failure", False),
                    provider_slot_wait=is_shared_musicbrainz_wait(str(exc)),
                    provider_cooldown=is_musicbrainz_transient(str(exc)),
                )
                if retry_at is not None:
                    when = datetime.fromtimestamp(retry_at, UTC).isoformat()
                    self.report(job)("WARNING", f"{str(kind).upper()} deferred until {when}: {exc}")
                else:
                    current = self.store.one("SELECT state,error FROM jobs WHERE id=?", (job["id"],))
                    if current and current["state"] == "FAILED":
                        self.report(job)("ERROR", current["error"])
            except Exception as exc:
                self.report(job)("ERROR", traceback.format_exc())
                self.store.fail_job(job, str(kind), str(exc))
            finally:
                self.job_tasks.pop(job["id"], None)
                preparation.discard(job["id"])
                if events and album_job:
                    events.finished(job)
                if job["kind"] == "sync":
                    interval = float(os.getenv("SYNC_INTERVAL_HOURS", "6"))
                    next_sync = time.time() + interval * 3600 if interval > 0 else 0
                    self.store.update("sources", job["target"], next_sync=next_sync)
            # HTTP requests already share provider clocks. Local repair
            # publication needs no extra 1.1-second network pacing delay.
            local = job["kind"] == "album" or (payload.get("mode") == "artwork" and payload.get("repair_shared"))
            await asyncio.sleep(0 if local else 1.1)

    async def update_downloader(self):
        try:
            await self.downloader.update()
        except Exception:
            pass

    def start_update(self):
        if self.downloader.lock.locked() or (self.downloader_update_task and not self.downloader_update_task.done()):
            raise ValueError("A downloader update is already queued or running")
        task = asyncio.create_task(self.update_downloader())
        self.downloader_update_task = task
        self.children.add(task)
        task.add_done_callback(self.children.discard)

    async def update_spotdl(self):
        try:
            await self.spotdl.update()
        except Exception:
            pass  # Runtime records the update failure for Maintenance/Activity.

    def start_spotdl_update(self):
        if self.spotdl.lock.locked() or (self.spotdl_update_task and not self.spotdl_update_task.done()):
            raise ValueError("A spotDL update is already queued or running")
        task = asyncio.create_task(self.update_spotdl())
        self.spotdl_update_task = task
        self.children.add(task)
        task.add_done_callback(self.children.discard)

    async def schedule(self):
        next_prune = None
        while not self.stopping.is_set():
            try:
                now = time.time()
                if float(os.getenv("SYNC_INTERVAL_HOURS", "6")) > 0:
                    for source in self.store.rows("SELECT * FROM sources WHERE monitored=1 AND status NOT IN ('REMOVED','PURGING','PURGE_FAILED') AND next_sync<=?", (now,)):
                        self.store.enqueue("sync", source["id"], source["user_id"])
                if os.getenv("YTDLP_UPDATE_ENABLED", "true").lower() == "true":
                    next_at = self.store.setting("next_downloader_update")
                    phase = schedule_state(next_at, now)
                    if phase in {"UNSCHEDULED", "DUE"}:
                        SCHEDULE.send(phase, "arm" if phase == "UNSCHEDULED" else "dispatch")
                        future = next_nightly(datetime.now(UTC), os.getenv("YTDLP_UPDATE_TIME", "04:00"), os.getenv("TZ", "Europe/Paris"))
                        self.store.set_setting("next_downloader_update", future.timestamp())
                        if next_at is not None:
                            self.start_update()
                if os.getenv("SPOTDL_UPDATE_ENABLED", "true").lower() == "true" and self.spotdl.installed():
                    next_at = self.store.setting("next_spotdl_update")
                    phase = schedule_state(next_at, now)
                    if phase in {"UNSCHEDULED", "DUE"}:
                        SCHEDULE.send(phase, "arm" if phase == "UNSCHEDULED" else "dispatch")
                        future = next_nightly(datetime.now(UTC), os.getenv("SPOTDL_UPDATE_TIME", "04:30"), os.getenv("TZ", "Europe/Paris"))
                        self.store.set_setting("next_spotdl_update", future.timestamp())
                        if next_at is not None:
                            self.start_spotdl_update()
                for receipt in self.store.receipts_with_followups():
                    self.queue_receipt_followup(receipt)
                integrity_hours = float(os.getenv("INTEGRITY_INTERVAL_HOURS", "24"))
                if integrity_hours > 0:
                    for user in self.store.rows("SELECT name FROM users"):
                        key = f"integrity_next:{user['name']}"
                        if schedule_state(self.store.setting(key, 0), now) == "DUE":
                            SCHEDULE.send("DUE", "dispatch")
                            self.store.enqueue("integrity", user["name"], user["name"], {"mode": "verify"})
                            self.store.set_setting(key, now + integrity_hours * 3600)
                if next_prune is None:
                    next_prune = self.store.setting("next_history_prune", 0)
                if now >= next_prune:
                    next_prune = now + 3600
                    self.store.set_setting("next_history_prune", next_prune)
                    self.store.execute("DELETE FROM events WHERE id < (SELECT COALESCE(MAX(id),0)-20000 FROM events)")
                    self.store.execute("DELETE FROM state_transition_log WHERE id < (SELECT COALESCE(MAX(id),0)-20000 FROM state_transition_log)")
                    self.store.execute("DELETE FROM jobs WHERE state='DONE' AND id < (SELECT COALESCE(MAX(id),0)-2000 FROM jobs)")
            except Exception:
                self.store.event("ERROR", traceback.format_exc(), target="scheduler")
            await asyncio.sleep(30)
