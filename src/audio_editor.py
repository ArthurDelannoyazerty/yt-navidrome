"""Local, revision-checked audio cuts with a recoverable publication journal.

No provider access, identification, artwork changes, or replacement of the
logical track/asset. Only the ordinary serial file worker can publish audio.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import uuid

from mutagen import MutagenError
from mutagen.oggopus import OggOpus

from audio_analysis import TRACK_SELECT, safe_path
from audio_analysis_publish import finish_file_mutation
from common import atomic_copy, atomic_json, sha256_file, utcnow
from runtime import DeferredOperation, run_process
from state_machines import SwapPhase, swap_phase

RATE = 48000
MAX_MS = 2 * 60 * 60 * 1000
MIN_REMAINING_MS = 100
ACTIVE = {"QUEUED", "RUNNING", "DEFERRED"}
OPERATION = re.compile(r"^[0-9a-f]{32}$")
LRC_TIME = re.compile(r"\[(\d+):([0-5]\d)(?:[.:](\d{1,3}))?\]")
ENHANCED_TIME = re.compile(r"<\d+:\d+|\[\d+:\d+")
ACOUSTIC_TAGS = {"bpm", "initialkey", "key", "mood", "energy", "danceability",
                 "instrumentalness", "ingestor_audio_analysis", "ingestor_audio_sha256"}
LOUDNESS_TAGS = {"r128_track_gain", "r128_album_gain", "replaygain_track_gain",
                 "replaygain_track_peak", "replaygain_album_gain", "replaygain_album_peak",
                 "replaygain_reference_loudness", "ingestor_loudness_policy",
                 "ingestor_integrated_lufs", "ingestor_true_peak_dbfs"}


def revision(track):
    return hashlib.sha256(json.dumps([track["id"], track["user_id"], track["current_asset_id"],
        track["asset_sha"], track["file_path"], track["mbid"], track["release_id"]],
        ensure_ascii=False).encode()).hexdigest()


def get_track(store, track_id, user):
    store.require_user(user)
    track = store.one(TRACK_SELECT + " WHERE t.id=? AND t.user_id=?", (track_id, user))
    if not track:
        raise LookupError("No current audio in this library")
    return track


def editable(track):
    return (track["health"] == "AVAILABLE" and track["asset_state"] == "CURRENT"
            and track["operation_state"] == "IDLE" and bool(track["asset_sha"])
            and not track["temporary_candidate_sha256"] and not track["pending_operation"])


def source_path(track):
    if track["health"] != "AVAILABLE" or track["asset_state"] != "CURRENT" or not track["asset_sha"]:
        raise ValueError("Verified local audio is required")
    return safe_path(track)


def signature(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def verify_stat(track, path):
    stat = path.stat()
    if (stat.st_size, stat.st_mtime_ns) != (track["size_bytes"], track["mtime_ns"]):
        raise ValueError("Audio changed outside the importer; verify the library and reopen the editor")


def duration_ms(path):
    try:
        audio = OggOpus(path)
    except MutagenError as exc:
        raise ValueError("Selected audio is not a readable Opus file") from exc
    length = round(audio.info.length * 1000)
    if not MIN_REMAINING_MS <= length <= MAX_MS:
        raise ValueError("Audio editor supports tracks from 0.1 seconds to two hours")
    if audio.info.channels not in {1, 2}:
        raise ValueError("Audio editor currently supports mono and stereo Opus")
    return length


def validate_range(path, start, end):
    duration = duration_ms(path)
    if (type(start) is not int or type(end) is not int
            or not 0 <= start < end <= duration
            or duration - (end - start) < MIN_REMAINING_MS):
        raise ValueError("Select a valid non-empty region and leave at least 0.100 seconds of audio")
    return duration


def editor_directory(store, kind, user, track_id):
    from common import user_name
    user_name(user)
    if not track_id or Path(track_id).name != track_id or track_id in {".", ".."}:
        raise ValueError("Invalid audio-edit track path")
    root = store.path.parent / "audio-editor" / kind
    path = root / user / track_id
    if path.resolve() != path.absolute():
        raise ValueError("Invalid audio-edit state path")
    return path


def backup_path(store, track, operation):
    if not OPERATION.fullmatch(operation):
        raise ValueError("Invalid audio-edit operation")
    path = editor_directory(store, "backups", track["user_id"], track["id"]) / (operation + ".opus")
    if path.is_symlink():
        raise ValueError("Invalid audio-edit backup path")
    return path


def purge_track_files(store, user, track_id):
    """The ordinary deletion/purge journal also removes this track's copies."""
    if store.one("SELECT 1 FROM tracks WHERE id=? AND user_id=?", (track_id, user)):
        return  # Never clean a logical track that survived the deletion.
    for kind in ("backups", "work", "previews"):
        path = editor_directory(store, kind, user, track_id)
        if path.is_dir():
            shutil.rmtree(path)


def latest_cut(con, track):
    row = con.execute("""SELECT r.operation_id,r.result FROM operation_receipts r
        WHERE r.user_id=? AND r.target_track_id=? AND r.action='AUDIO_EDIT'
          AND r.finalized_at IS NOT NULL AND json_extract(r.result,'$.asset_id')=?
          AND NOT EXISTS (SELECT 1 FROM operation_receipts u WHERE u.user_id=r.user_id
            AND u.target_track_id=r.target_track_id AND u.action='AUDIO_EDIT_UNDO'
            AND u.finalized_at IS NOT NULL AND json_extract(u.result,'$.undo_of')=r.operation_id)
        ORDER BY r.rowid DESC LIMIT 1""",
        (track["user_id"], track["id"], track["current_asset_id"])).fetchone()
    return {"operation": row["operation_id"], **json.loads(row["result"])} if row else None


def context(store, track_id, user):
    track = get_track(store, track_id, user)
    with store.db() as con:
        cut = latest_cut(con, track)
    result = {"track_id": track_id, "title": track["matched_title"] or track["title"],
              "revision": revision(track), "state": track["operation_state"],
              "working": track["operation_kind"] == "AUDIO_EDIT" and track["operation_state"] in ACTIVE,
              "can_retry": track["operation_kind"] == "AUDIO_EDIT" and track["operation_state"] in {"FAILED", "STOPPED"},
              "error": track["operation_error"], "editable": False, "can_undo": False,
              "last_cut": {k: cut[k] for k in ("start_ms", "end_ms")} if cut else None}
    if editable(track):
        try:
            path = source_path(track)
            verify_stat(track, path)
            result.update(duration_ms=duration_ms(path), editable=True,
                          can_undo=bool(cut and backup_path(store, track, cut["operation"]).is_file()))
        except (ValueError, OSError) as exc:
            result["error"] = str(exc)
    return result


def reviewed_track(store, track_id, user, token):
    track = get_track(store, track_id, user)
    if not editable(track) or revision(track) != token:
        raise ValueError("Track changed or is busy; reopen the audio editor")
    path = source_path(track)
    verify_stat(track, path)
    return track, path


def queue(store, track_id, user, token, *, start_ms=None, end_ms=None, undo=False):
    # Check the on-disk duration without holding the SQLite write lock, then
    # compare the exact reviewed revision again in the enqueue transaction.
    track, path = reviewed_track(store, track_id, user, token)
    if not undo:
        validate_range(path, start_ms, end_ms)
    with store.db() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(TRACK_SELECT + " WHERE t.id=? AND t.user_id=?", (track_id, user)).fetchone()
        if not row or not editable(dict(row)) or revision(row) != token:
            raise ValueError("Track changed; reopen the audio editor")
        if (store.path.parent / "staging" / track_id / "apply-request.json").exists():
            raise ValueError("Finish the interrupted metadata application first")
        if con.execute("SELECT 1 FROM jobs WHERE kind='track' AND target=? AND state IN ('PENDING','RUNNING')",
                       (track_id,)).fetchone():
            raise ValueError("Finish the existing track operation first")
        payload = {"mode": "audio_edit", "operation": uuid.uuid4().hex,
                   "asset_id": row["current_asset_id"], "revision": token,
                   "before": row["asset_sha"], "start_ms": start_ms, "end_ms": end_ms}
        if undo:
            cut = latest_cut(con, row)
            if not cut or not backup_path(store, row, cut["operation"]).is_file():
                raise ValueError("No recoverable cut for this audio asset")
            payload["undo_of"] = cut["operation"]
        if not store.enqueue("track", track_id, user, payload, con=con):
            raise ValueError("Track already has an active operation")
        con.execute("""UPDATE tracks SET operation_state='QUEUED',operation_kind='AUDIO_EDIT',
            operation_error=NULL,updated_at=? WHERE id=?""", (utcnow(), track_id))
    return {"message": "Undo queued" if undo else "Audio cut queued"}


def read_tags(path):
    return {key.lower(): list(values) for key, values in OggOpus(path).items()}


def timed_tags(tags):
    return {key: values for key, values in tags.items()
            if key.startswith("chapter") or key in {"cuesheet", "cue_sheet", "syncedlyrics", "synced_lyrics"}
            or ("lyric" in key and any(ENHANCED_TIME.search(v) for v in values))}


def remap_lrc(value, start, end):
    # Ordinary LRC supports multiple leading timestamps on a single line.
    # Do not publish misleading timing for word-timed/offset formats.
    if re.search(r"<\d+:\d+|\[offset:\s*[+-]?[1-9]\d*\]", value, re.I):
        raise ValueError("Unsupported enhanced or offset lyrics")
    lines = []
    for line in value.splitlines():
        matches = []
        rest = line
        while (match := LRC_TIME.match(rest)):
            matches.append(match)
            rest = rest[match.end():]
        if ENHANCED_TIME.search(rest):
            raise ValueError("Unsupported lyric timestamp")
        if not matches:
            if line.strip() and not re.fullmatch(r"\[[A-Za-z][A-Za-z0-9_]*:.*\]", line.strip()):
                raise ValueError("Unsupported mixed timed lyric format")
            lines.append(line)
            continue
        stamps = []
        for match in matches:
            fraction = (match[3] or "").ljust(3, "0")
            ms = (int(match[1]) * 60 + int(match[2])) * 1000 + int(fraction)
            if start <= ms < end:
                continue
            if ms >= end:
                ms -= end - start
            minute, rem = divmod(ms, 60000)
            second, millis = divmod(rem, 1000)
            stamps.append(f"[{minute:02d}:{second:02d}.{millis:03d}]")
        if stamps:
            lines.append("".join(stamps) + rest)
    if not any(LRC_TIME.match(line) for line in lines):
        return None
    return "\n".join(lines)


def cut_timing(tags, start, end):
    result, warnings = {}, []
    for key, values in timed_tags(tags).items():
        if "lyric" in key:
            shifted = []
            for value in values:
                if not ENHANCED_TIME.search(value) and key not in {"syncedlyrics", "synced_lyrics"}:
                    shifted.append(value)  # Plain lyrics sharing a tag are still descriptive.
                    continue
                try:
                    updated = remap_lrc(value, start, end)
                    if updated is not None:
                        shifted.append(updated)
                except ValueError:
                    warnings.append("Unsupported synchronized lyrics removed from edited copy; original preserved in undo backup")
            if shifted:
                result[key] = shifted
        else:
            warnings.append("Old chapter/cue timing removed from edited copy; original preserved in undo backup")
    return result, list(dict.fromkeys(warnings))


def write_tags(path, tags, timing):
    # Preserve the exact METADATA_BLOCK_PICTURE strings, IDs, discovery/source
    # comments, ratings and other descriptive fields. Only timing and stale
    # acoustic/loudness data are replaced.
    audio = OggOpus(path)
    original_timing = timed_tags(tags)
    audio.clear()
    for key, values in tags.items():
        if key in original_timing or key in ACOUSTIC_TAGS or key in LOUDNESS_TAGS or key in {"length", "duration", "tlen"}:
            continue
        audio[key] = values
    for key, values in timing.items():
        audio[key] = values
    audio.save()


async def packet_hash(path):
    output = await run_process(["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0",
        "-c:a", "copy", "-f", "hash", "-hash", "sha256", "-"], lambda *_: None, timeout=180)
    digest = output.strip().removeprefix("SHA256=")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
        raise ValueError("Could not verify encoded audio packets")
    return digest.lower()


async def encode_cut(source, dest, start, end, duration, report):
    # Decoding at Opus's 48kHz clock gives millisecond selection accuracy.
    # Interior cuts require decoding/re-encoding; stream-copy at arbitrary
    # timestamps cannot guarantee an exact splice or correct Ogg granules.
    s, e = start * 48, end * 48
    if start == 0:
        graph = f"[0:a:0]atrim=start_sample={e},asetpts=PTS-STARTPTS[out]"
    elif end == duration:
        graph = f"[0:a:0]atrim=end_sample={s},asetpts=PTS-STARTPTS[out]"
    else:
        graph = ("[0:a:0]asplit=2[a][b];"
                 f"[a]atrim=end_sample={s},asetpts=PTS-STARTPTS[left];"
                 f"[b]atrim=start_sample={e},asetpts=PTS-STARTPTS[right];"
                 "[left][right]concat=n=2:v=0:a=1[out]")
    channels = OggOpus(source).info.channels
    await run_process(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", source,
        "-filter_complex", graph, "-map", "[out]", "-map_metadata", "-1", "-map_chapters", "-1",
        "-c:a", "libopus", "-ar", "48000", "-ac", str(channels), "-b:a", "192k" if channels == 2 else "96k",
        "-vbr", "on", "-application", "audio", "-compression_level", "10", "-threads", "1",
        "-f", "opus", dest], report, timeout=1800)
    expected = duration - (end - start)
    # Ogg duration is rounded to ms, including end trimming; tolerate only
    # rounding error, not missing/duplicated frames at a splice.
    if abs(duration_ms(dest) - expected) > 2:
        raise ValueError("Edited duration does not match the reviewed selection")


def commit(store, track, manifest, operation, stat, beets_id):
    with store.db() as con:
        con.execute("BEGIN IMMEDIATE")
        current = con.execute(TRACK_SELECT + " WHERE t.id=? AND t.user_id=?",
                              (track["id"], track["user_id"])).fetchone()
        if (not current or current["current_asset_id"] != manifest["asset_id"]
                or current["asset_sha"] not in {manifest["before"], manifest["after"]}
                or current["file_path"] != manifest["path"]):
            raise ValueError("Current asset changed during audio publication")
        con.execute("""UPDATE assets SET sha256=?,size_bytes=?,mtime_ns=? WHERE id=? AND state='CURRENT'""",
                    (manifest["after"], stat.st_size, stat.st_mtime_ns, manifest["asset_id"]))
        # An inference already reading the old verified snapshot is harmless:
        # its revision guards reject stale publication. Seed only this track
        # again, and keep the shared packet-keyed acoustic cache intact.
        con.execute("DELETE FROM audio_analysis_tracks WHERE track_id=? AND user_id=?",
                    (track["id"], track["user_id"]))
        con.execute("""UPDATE tracks SET beets_id=COALESCE(?,beets_id),operation_state='IDLE',
            operation_kind=NULL,operation_error=NULL,updated_at=? WHERE id=?""",
            (beets_id, utcnow(), track["id"]))
        from audio_tags import REPAIRABLE_ISSUES
        loudness = [value for value in REPAIRABLE_ISSUES if value.startswith("LOUDNESS_")]
        marks = ",".join("?" for _ in loudness)
        con.execute(f"UPDATE integrity_issues SET resolved_at=? WHERE track_id=? AND resolved_at IS NULL AND kind IN ({marks})",
                    (utcnow(), track["id"], *loudness))
        result = {k: manifest[k] for k in ("asset_id", "before", "after", "packet_before", "packet_after",
            "start_ms", "end_ms", "duration_before_ms", "duration_after_ms", "warnings")}
        result.update(kind="AUDIO_EDIT", target_id=track["id"], undo_of=manifest.get("undo_of"))
        store._record_receipt_locked(con, operation, track["user_id"], track["id"], track["id"],
            "AUDIO_EDIT_UNDO" if manifest.get("undo_of") else "AUDIO_EDIT", result, finalized=True)


async def process(pipeline, job):
    store = pipeline.store
    payload = json.loads(job["payload"])
    operation = payload["operation"]
    if not OPERATION.fullmatch(operation):
        raise ValueError("Invalid audio-edit operation")
    directory = editor_directory(store, "work", job["user_id"], job["target"]) / operation
    manifest_path = directory / "publication.json"
    receipt = store.operation_receipt(operation)
    if receipt and receipt["finalized_at"]:
        store.execute("""UPDATE tracks SET operation_state='IDLE',operation_kind=NULL,operation_error=NULL,
            updated_at=? WHERE id=? AND user_id=? AND operation_kind='AUDIO_EDIT'""",
            (utcnow(), job["target"], job["user_id"]))
        shutil.rmtree(directory, ignore_errors=True)
        return
    track = get_track(store, job["target"], job["user_id"])
    path = source_path(track)
    if track["current_asset_id"] != payload["asset_id"]:
        raise ValueError("Audio asset changed; review the cut again")
    staged = directory / "edited.opus"
    source = directory / "original.opus"
    published = False
    try:
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text())
            if manifest["asset_id"] != track["current_asset_id"] or manifest["path"] != str(path):
                raise ValueError("Audio changed during an interrupted edit")
        else:
            if revision(track) != payload["revision"]:
                raise ValueError("Audio changed since the selection was reviewed")
            if await asyncio.to_thread(sha256_file, path) != payload["before"]:
                raise ValueError("Audio changed externally; verify it before editing")
            directory.mkdir(parents=True, exist_ok=True)
            await finish_file_mutation(atomic_copy, path, source)
            if await asyncio.to_thread(sha256_file, source) != payload["before"]:
                raise ValueError("Audio changed while preparing the original")
            original_duration = duration_ms(source)
            original_packets = await packet_hash(source)
            tags = await asyncio.to_thread(read_tags, source)
            undo_of = payload.get("undo_of")
            if undo_of:
                with store.db() as con:
                    previous = latest_cut(con, track)
                if (not previous or previous["operation"] != undo_of
                        or previous["packet_after"] != original_packets):
                    raise ValueError("Audio was replaced after this cut; undo would overwrite different audio")
                backup = backup_path(store, track, undo_of)
                if not backup.is_file() or await asyncio.to_thread(sha256_file, backup) != previous["before"]:
                    raise ValueError("Undo backup is missing or corrupt")
                backup_tags = await asyncio.to_thread(read_tags, backup)
                expected_timing, _ = cut_timing(backup_tags, previous["start_ms"], previous["end_ms"])
                timing_keys = set(timed_tags(backup_tags)) | set(timed_tags(tags))
                if {k: tags[k] for k in timing_keys if k in tags} != expected_timing:
                    raise ValueError("Timed lyrics or chapters changed after the cut; original backup retained")
                await finish_file_mutation(atomic_copy, backup, staged)
                timing, warnings = timed_tags(backup_tags), []
                start, end = previous["start_ms"], previous["end_ms"]
            else:
                start, end = payload["start_ms"], payload["end_ms"]
                validate_range(source, start, end)
                timing, warnings = cut_timing(tags, start, end)
                await encode_cut(source, staged, start, end, original_duration, pipeline.report(job))
            pipeline.checkpoint(job)
            await finish_file_mutation(write_tags, staged, tags, timing)
            # Reuse the pinned existing R128/true-peak policy, but never let
            # Beets rewrite descriptive tags on the staged audio.
            await pipeline.bridge(job, track, directory, "audio_edit_loudness", path=str(staged))
            after_packets = await packet_hash(staged)
            if undo_of and after_packets != previous["packet_before"]:
                raise ValueError("Undo did not reproduce the original encoded audio")
            if not undo_of and after_packets == original_packets:
                raise ValueError("Audio cut did not change encoded audio")
            os.utime(staged, None)
            with staged.open("rb") as stream:
                os.fsync(stream.fileno())
            manifest = {"asset_id": track["current_asset_id"], "path": str(path),
                "before": payload["before"], "after": await asyncio.to_thread(sha256_file, staged),
                "packet_before": original_packets, "packet_after": after_packets,
                "duration_before_ms": original_duration, "duration_after_ms": duration_ms(staged),
                "start_ms": start, "end_ms": end, "undo_of": undo_of, "warnings": warnings}
            # For a cut, persist the exact pre-edit bytes before the journal
            # makes a swap possible. Undo itself does not create another cut.
            if not undo_of:
                backup = backup_path(store, track, operation)
                backup.parent.mkdir(parents=True, exist_ok=True)
                if not backup.exists():
                    await finish_file_mutation(atomic_copy, source, backup)
                if await asyncio.to_thread(sha256_file, backup) != manifest["before"]:
                    raise ValueError("Could not verify recoverable original audio backup")
            atomic_json(manifest_path, manifest)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        pipeline.checkpoint(job, "applying")
        actual = await asyncio.to_thread(sha256_file, path)
        swap = swap_phase(actual, manifest["before"], manifest["after"])
        published = swap == SwapPhase.PUBLISHED
        if swap == SwapPhase.CONFLICT:
            raise ValueError("Audio changed while editing; no file was overwritten")
        if not manifest.get("undo_of"):
            backup = backup_path(store, track, operation)
            if not backup.is_file() or await asyncio.to_thread(sha256_file, backup) != manifest["before"]:
                raise ValueError("The original audio backup could not be verified")
        if swap == SwapPhase.STAGED:
            if not staged.is_file() or await asyncio.to_thread(sha256_file, staged) != manifest["after"]:
                raise ValueError("Staged audio changed; original retained")
            # Mark as potentially published even if the final fsync raises.
            published = True
            await finish_file_mutation(atomic_copy, staged, path)
        elif swap == SwapPhase.PUBLISHED:
            published = True
        refreshed = await pipeline.bridge(job, track, directory, "artwork_refresh", path=str(path))
        if await asyncio.to_thread(sha256_file, path) != manifest["after"]:
            raise ValueError("Edited audio changed during Beets synchronization")
        commit(store, track, manifest, operation, path.stat(), refreshed.get("beets_id"))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if published:
            # Leave the track reserved until the journaled file and DB
            # agree. A retry finishes synchronization, never cuts twice.
            try:
                if await asyncio.to_thread(sha256_file, path) == manifest["before"]:
                    published = False
            except OSError:
                pass
            if published:
                raise DeferredOperation("Finishing edited-audio publication: " + str(exc)) from exc
        raise
    shutil.rmtree(directory, ignore_errors=True)
    for warning in manifest["warnings"]:
        pipeline.report(job)("WARNING", warning)
    pipeline.report(job)("INFO", "Audio edit undone; original encoded packets restored" if manifest.get("undo_of")
        else f"Removed {manifest['end_ms'] - manifest['start_ms']} ms of audio; same track, artwork, recording and permanent path retained")
