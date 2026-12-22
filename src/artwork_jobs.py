"""Durable per-track image changes without audio downloads or re-encoding."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

from artwork import Artwork, FRAMINGS, write_front_cover
from common import atomic_copy, atomic_json, sha256_file, utcnow
from source_metadata import correction_revision
from state_machines import SwapPhase, swap_phase, RECEIPT, receipt_state


def revision(con, track):
    pref = con.execute("SELECT * FROM artwork_preferences WHERE track_id=? AND user_id=?", (track["id"], track["user_id"])).fetchone()
    return hashlib.sha256(json.dumps([correction_revision(track), dict(pref) if pref else None], sort_keys=True).encode()).hexdigest()


def queue(store, track_id, user, reviewed_revision, *, selection=None, framing="original", refresh=False,
          repair_shared=False):
    if framing not in FRAMINGS:
        raise ValueError("Unknown image framing")
    with store.db() as con:
        con.execute("BEGIN IMMEDIATE")
        track = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (track_id, user)).fetchone()
        if not track:
            raise LookupError("Track not found for this library")
        if reviewed_revision != revision(con, track):
            raise ValueError("This track changed; reopen its artwork and review again")
        if repair_shared:
            if selection or con.execute("SELECT 1 FROM artwork_preferences WHERE track_id=? AND user_id=? AND mode='manual'",
                                        (track_id, user)).fetchone():
                raise ValueError("Shared-cover repair never changes a manual artwork selection")
        if track["health"] != "AVAILABLE" or not track["current_asset_id"]:
            raise ValueError("Download audio before changing artwork")
        if track["operation_state"] not in {"IDLE", "NEEDS_APPROVAL", "STOPPED"} or con.execute(
            "SELECT 1 FROM jobs WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')", (track_id,)
        ).fetchone():
            raise ValueError("Finish or retry the existing operation before changing artwork")
        if (store.path.parent / "staging" / track_id / "apply-request.json").exists():
            raise ValueError("Retry the interrupted metadata application before changing artwork")
        if selection and selection != "auto" and not con.execute(
            "SELECT 1 FROM artwork_candidates WHERE id=? AND track_id=? AND user_id=?", (selection, track_id, user)
        ).fetchone():
            raise LookupError("Artwork is not available on this track")
        payload = {"mode": "artwork", "operation": uuid.uuid4().hex, "selection": selection,
                   "framing": framing, "refresh": bool(refresh), "repair_shared": bool(repair_shared),
                   "asset_id": track["current_asset_id"],
                   "previous_state": track["operation_state"], "previous_kind": track["operation_kind"],
                   "previous_error": track["operation_error"]}
        if not store.enqueue("track", track_id, user, payload, con=con):
            raise ValueError("This track already has an active job")
        # Leave candidate bytes, choices and approval token intact.
        con.execute("UPDATE tracks SET operation_state='QUEUED',operation_kind='ARTWORK',operation_error=NULL,updated_at=? WHERE id=?", (utcnow(), track_id))
    return {"message": "Artwork update queued. Audio and music metadata are retained."}


def stage_repair(path, staged, expected, image):
    """One local staging copy; never rewrite or hash a no-op file."""
    shutil.copy2(path, staged)
    before = sha256_file(staged)
    if before != expected:
        raise ValueError("Audio changed externally; verify it before changing artwork")
    write_front_cover(staged, image)
    with staged.open("rb") as stream:
        os.fsync(stream.fileno())
    return before, sha256_file(staged)


def commit_result(store, track, asset, payload, manifest, stat, refreshed=None):
    """Commit a receipt and restore the previous track state, even for no-ops."""
    with store.db() as con:
        con.execute("BEGIN IMMEDIATE")
        latest = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?",
                             (track["id"], track["user_id"])).fetchone()
        current = con.execute("SELECT * FROM assets WHERE id=? AND state='CURRENT'", (asset["id"],)).fetchone()
        if (not latest or latest["current_asset_id"] != asset["id"] or not current
                or current["sha256"] not in {manifest["before"], manifest["after"]}):
            raise ValueError("Audio changed before committing artwork")
        changed = manifest["before"] != manifest["after"]
        if changed:
            con.execute("UPDATE assets SET sha256=?,size_bytes=?,mtime_ns=? WHERE id=? AND state='CURRENT'",
                        (manifest["after"], stat.st_size, stat.st_mtime_ns, asset["id"]))
            # Audio-analysis features and written tags are unchanged. Rebase
            # only analysis rows that already matched this exact old revision.
            from audio_analysis import revision as analysis_revision
            old = {**dict(latest), "asset_sha": manifest["before"]}
            new = {**old, "asset_sha": manifest["after"]}
            con.execute("""UPDATE audio_analysis_tracks SET revision=?,source_sha=?
                WHERE track_id=? AND user_id=? AND revision=? AND source_sha=?
                AND state NOT IN ('running','publishing')""",
                (analysis_revision(new), manifest["after"], track["id"], track["user_id"],
                 analysis_revision(old), manifest["before"]))
        result = manifest["artwork"]
        if payload.get("album_change") and not result.get("unresolved") and not result.get("retained"):
            from album_covers import link_undo
            link_undo(con, track, payload["album_change"], manifest["before"], manifest["after"])
        previous = con.execute("SELECT mode,candidate_id,framing FROM artwork_preferences WHERE track_id=? AND user_id=?",
                               (track["id"], track["user_id"])).fetchone()
        wanted = tuple(result.get(k) for k in ("mode", "candidate_id", "framing"))
        # No-op/unresolved jobs must not manufacture a new preference or
        # invalidate the gallery revision just to record a check.
        if not result.get("unresolved") and not result.get("retained") and (previous is None or tuple(previous) != wanted):
            Artwork.record(con, track, result)
        con.execute("UPDATE tracks SET beets_id=COALESCE(?,beets_id),operation_state=?,operation_kind=?,operation_error=?,updated_at=? WHERE id=?",
                    ((refreshed or {}).get("beets_id"), payload["previous_state"], payload["previous_kind"], payload["previous_error"], utcnow(), track["id"]))
        store._record_receipt_locked(con, payload["operation"], track["user_id"], track["id"], track["id"], "artwork",
            {"kind": "ARTWORK", "target_id": track["id"], "previous_state": payload["previous_state"],
             "previous_kind": payload["previous_kind"], "previous_error": payload["previous_error"],
             "artwork_status": "unresolved" if result.get("unresolved") else "updated" if changed else "unchanged"},
            finalized=True)


def report_result(pipeline, job, manifest):
    result = manifest["artwork"]
    for warning in result.get("warnings", []):
        pipeline.report(job)("WARNING", warning)
    if result.get("unresolved"):
        return  # The warning already describes the outcome, not a file update.
    if manifest["before"] == manifest["after"]:
        pipeline.report(job)("INFO", "Artwork already correct or retained; audio file unchanged")
    else:
        pipeline.report(job)("INFO", "Per-track artwork updated; encoded audio and pending review retained")


async def process(pipeline, job):
    from audio_analysis_publish import finish_file_mutation
    from artwork_bulk import file_signature, owned_path, track_identity, prepare_job
    from runtime import DeferredOperation

    store = pipeline.store
    payload = json.loads(job["payload"])
    operation = payload["operation"]
    repair = bool(payload.get("repair_shared"))
    track = store.owned("tracks", job["target"], job["user_id"])
    directory = store.path.parent / "staging" / ("artwork-" + track["id"] + "-" + operation)
    completed = store.operation_receipt(operation)
    if completed and receipt_state(completed) == "FINALIZED":
        previous = completed["result"]
        store.update("tracks", track["id"], operation_state=previous["previous_state"],
                     operation_kind=previous.get("previous_kind"), operation_error=previous.get("previous_error"))
        shutil.rmtree(directory, ignore_errors=True)
        return
    asset = store.current_asset(track["id"])
    if not asset or asset["id"] != payload["asset_id"]:
        raise ValueError("Current audio changed; reopen its artwork")
    path = owned_path(track, asset)
    manifest_path = directory / "image-plan.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        if manifest["asset_id"] != asset["id"] or manifest["path"] != str(path):
            raise ValueError("Current audio changed while artwork was pending")
    elif repair:
        preparation = getattr(pipeline, "artwork_preparation", None)
        prepared = (await preparation.take(job) if preparation is not None
                    else await finish_file_mutation(prepare_job, store, job))
        if prepared is None:
            raise ValueError("Artwork preparation is missing its publication journal")
        if (track_identity(track, asset, Artwork(store).preference(track)) != prepared["identity"]
                or file_signature(path) != prepared["signature"]):
            raise ValueError("Audio or artwork selection changed while repair was prepared")
        result = prepared["artwork"]
        if prepared["image"] is None:
            # Nothing to publish. Do not copy, hash, save, change mtime,
            # start Beets or trigger a Navidrome scan for this file.
            pipeline.checkpoint(job, "applying")
            if file_signature(path) != prepared["signature"]:
                raise ValueError("Audio changed before artwork verification completed")
            manifest = {"asset_id": asset["id"], "path": str(path), "before": asset["sha256"],
                        "after": asset["sha256"], "artwork": result}
            commit_result(store, track, asset, payload, manifest, path.stat())
            report_result(pipeline, job, manifest)
            return
        directory.mkdir(parents=True, exist_ok=True)
        staged = directory / "image.opus"
        before, after = await finish_file_mutation(stage_repair, path, staged,
                                                   asset["sha256"], prepared["image"])
        manifest = {"asset_id": asset["id"], "path": str(path), "before": before,
                    "after": after, "artwork": result}
        atomic_json(manifest_path, manifest)
    else:
        # Keep the existing isolated manual artwork flow. Its result uses
        # the same publication journal and no-op completion below.
        directory.mkdir(parents=True, exist_ok=True)
        before = await asyncio.to_thread(sha256_file, path)
        if not asset.get("sha256") or before != asset["sha256"]:
            raise ValueError("Audio changed externally; verify it before changing artwork")
        staged = directory / "image.opus"
        await finish_file_mutation(atomic_copy, path, staged)
        result = await pipeline.bridge(job, track, directory, "artwork", path=str(staged),
            selection=payload.get("selection"), framing=payload["framing"], refresh=payload["refresh"])
        manifest = {"asset_id": asset["id"], "path": str(path), "before": before,
                    "after": await asyncio.to_thread(sha256_file, staged), "artwork": result}
        atomic_json(manifest_path, manifest)
    pipeline.checkpoint(job, "applying")
    current = await asyncio.to_thread(sha256_file, path)
    swap = swap_phase(current, manifest["before"], manifest["after"])
    changed = manifest["before"] != manifest["after"]
    publication_started = changed and swap == SwapPhase.PUBLISHED
    try:
        if swap == SwapPhase.STAGED:
            staged = directory / "image.opus"
            if not staged.is_file() or await asyncio.to_thread(sha256_file, staged) != manifest["after"]:
                raise ValueError("Staged artwork changed; refusing replacement")
            publication_started = True
            await finish_file_mutation(atomic_copy, staged, path)
        elif swap == SwapPhase.CONFLICT:
            raise ValueError("Audio changed during artwork review; it was not overwritten")
        refreshed = None
        if changed:
            # A picture-only update has no reason to initialize provider
            # plugins, reanalyse loudness, or rewrite tags through Beets.
            refreshed = await pipeline.bridge(job, track, directory,
                        "artwork_refresh" if repair else "refresh", path=str(path))
            if await asyncio.to_thread(sha256_file, path) != manifest["after"]:
                raise ValueError("Audio changed during synchronization; verify it before retrying")
        commit_result(store, track, asset, payload, manifest, path.stat(), refreshed)
    except Exception as exc:
        if repair and publication_started:
            try:
                if await asyncio.to_thread(sha256_file, path) == manifest["after"]:
                    raise DeferredOperation("Finishing published artwork synchronization: " + str(exc)) from exc
            except OSError:
                raise DeferredOperation("Checking interrupted artwork publication: " + str(exc)) from exc
        raise
    shutil.rmtree(directory, ignore_errors=True)
    report_result(pipeline, job, manifest)


def queue_merge_followup(store, receipt):
    """Reconsider a new merged video's artwork once, after the merge commits."""
    if not receipt or not receipt.get("finalized_at"):
        return False
    with store.db() as con:
        con.execute("BEGIN IMMEDIATE")
        saved = con.execute("SELECT result FROM operation_receipts WHERE operation_id=?", (receipt["operation_id"],)).fetchone()
        result = json.loads(saved["result"]) if saved else {}
        if not result.get("artwork_pending"):
            return False
        track = con.execute("SELECT * FROM tracks WHERE id=? AND user_id=?", (result.get("target_id"), receipt["user_id"])).fetchone()
        if track and (track["operation_state"] != "IDLE" or con.execute("SELECT 1 FROM jobs WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')", (track["id"],)).fetchone()):
            return False
        queued = False
        if track and track["health"] == "AVAILABLE" and track["current_asset_id"]:
            payload = {"mode": "artwork", "operation": uuid.uuid4().hex, "selection": None, "framing": "original",
                       "refresh": False, "asset_id": track["current_asset_id"], "previous_state": "IDLE",
                       "previous_kind": None, "previous_error": None}
            queued = store.enqueue("track", track["id"], track["user_id"], payload, con=con)
            if queued:
                con.execute("UPDATE tracks SET operation_state='QUEUED',operation_kind='ARTWORK',updated_at=? WHERE id=?", (utcnow(), track["id"]))
        result.pop("artwork_pending", None)
        con.execute("UPDATE operation_receipts SET result=? WHERE operation_id=?", (json.dumps(result), receipt["operation_id"]))
        return queued
