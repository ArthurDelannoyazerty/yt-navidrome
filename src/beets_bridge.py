"""Isolated adapter around the pinned beets APIs used by the web workflow."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace

from audio_tags import loudness_values, write_loudness_tags
from localized_names import native_names, apply_to_opus, POLICY_TAG
from source_metadata import clear_descriptive_tags, clear_release_tags, identification_hints
from metadata_hints import evidence_for_candidate, search_hints
from common import LIBRARY, ROOT, STATE, atomic_copy, sha256_file, atomic_json, music_comment, canonical_source_urls, user_name
from http_policy import ApiDeferred, HttpPolicy
from store import Store


class Bridge:
    def __init__(self, user: str, *, local_only=False):
        import beets
        from beets import config, plugins
        from beets.library import Library

        if beets.__version__ != "2.14.1":
            raise RuntimeError(
                f"This adapter requires beets 2.14.1; found {beets.__version__}"
            )
        self.store = Store()
        self.http = HttpPolicy(
            self.store,
            lambda level, text: print(
                f"{level} {text}", file=sys.stderr, flush=True
            ),
        )
        if not local_only:
            self.http.install()
        user_name(user)
        directory = (LIBRARY / user).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        dbdir = STATE / "beets" / user
        dbdir.mkdir(parents=True, exist_ok=True)
        config.read(user=False)
        config.set_file(os.getenv("BEETS_CONFIG", str(ROOT.parent / "beets.yaml")))
        config["directory"] = str(directory)
        config["library"] = str(dbdir / "library.db")
        config["statefile"] = str(dbdir / "state.pickle")
        # The flat music directory is not an album artwork directory. Enforce
        # exact remote release lookup even with a custom beets config.
        config["fetchart"]["sources"] = [{"coverart": "release"}]
        config["fetchart"]["maxwidth"] = 1200
        config["fetchart"]["auto"] = False
        config["embedart"]["auto"] = False
        if not local_only:
            plugins.load_plugins()
            self.plugins = {plugin.name: plugin for plugin in plugins.find_plugins()}
            expected = set(config["plugins"].as_str_seq())
            if missing := expected - self.plugins.keys():
                raise RuntimeError(
                    f"Required beets plugins did not load: {', '.join(sorted(missing))}"
                )
            import acoustid
            acoustid.set_base_url("https://api.acoustid.org/v2/")
        self.lib = Library(str(dbdir / "library.db"), directory=str(directory))
        if not local_only:
            plugins.send("library_opened", lib=self.lib)
        self.directory = directory

    @staticmethod
    def seed(item, title):
        artist, delimiter, song = title.partition(" - ")
        if not item.title:
            item.title = song if delimiter else title
        if delimiter and not item.artist and item.title in {song, title}:
            item.artist = artist
            item.artists = [artist]

    def find_existing(self, track):
        from beets.dbcore.query import MatchQuery

        item = self.lib.get_item(track["beets_id"]) if track.get("beets_id") else None
        if item:
            owner = item.get("pipeline_id")
            recorded = track.get("file_path")
            if (owner and owner != track["id"]) or (
                not owner and recorded
                and Path(os.fsdecode(item.path)).resolve() != Path(recorded).resolve()
            ):
                item = None
        return item or self.lib.items(
            MatchQuery("pipeline_id", track["id"], fast=False)
        ).get()

    @staticmethod
    def write_discovery_tags(path: str | Path, value: str | None, source_urls=()):
        """Write both common Opus spellings; MediaFile alone uses DESCRIPTION."""
        from mutagen.oggopus import OggOpus

        comment = music_comment(value, source_urls)
        audio = OggOpus(str(path))
        audio["COMMENT"] = [comment]
        audio["DESCRIPTION"] = [comment]
        audio.save()
        return comment

    def source_urls(self, track):
        if "source_urls" in track:
            return canonical_source_urls(track["source_urls"])
        origins = self.store.origins_for_track(track["id"], track["user_id"]) if hasattr(self, "store") else []
        return canonical_source_urls([origin["url"] for origin in origins] + [track.get("source_url", "")])

    def delete(self, track, *, delete_file=True):
        item = self.find_existing(track)
        if not item:
            return {"removed": False}
        candidate = Path(os.fsdecode(item.path)).resolve()
        if not candidate.is_relative_to(self.directory):
            raise ValueError(
                "Refusing to delete a beets item outside this user's library"
            )
        self.detach_album_art(item.get_album())
        item.remove(delete=delete_file and candidate.is_file(), with_album=True)
        return {"removed": True}

    def audit_many(self, tracks: list[dict]):
        result = {}
        for track in tracks:
            item = self.find_existing(track)
            result[track["id"]] = {
                "found": bool(item),
                "path": os.fsdecode(item.path) if item else None,
                "beets_id": item.id if item else None,
            }
        return result

    def publish_temporary(self, track, path, source):
        """Publish a listenable copy using only local tags and loudness analysis.

        Keep the pristine candidate for fingerprinting and approval revalidation.
        A stable per-track path makes interrupted publication safe to retry.
        """
        from beets.library import Item
        from mutagen.oggopus import OggOpus

        staged = Path(path).with_name("waiting-for-approval.opus")
        shutil.copy2(path, staged)
        clear_descriptive_tags(staged, source)
        audio = OggOpus(staged)
        audio["album"] = ["Waiting for approval"]
        audio["albumartist"] = ["Various Artists"]
        audio["compilation"] = ["1"]
        # Source release dates/positions describe a different album.
        for key in ("date", "originaldate", "tracknumber", "tracktotal", "discnumber", "disctotal"):
            audio.pop(key, None)
        audio.save()
        loudness = self.measure_loudness(Item.from_path(str(staged)))
        self.write_discovery_tags(staged, track.get("discovered_at"), self.source_urls(track))
        write_loudness_tags(staged, loudness)
        # Publish unapproved and approved audio in the *same* stable slot.
        # Only the embedded album tags reflect approval state. A preserved
        # download in STATE/staging remains the immutable review candidate.
        slot = self.directory / "audio" / f"{track['id']}.opus"
        destination = slot.resolve()
        if not destination.is_relative_to(self.directory) or slot.is_symlink():
            raise ValueError("Temporary destination is outside this library")
        item = self.find_existing(track)
        if slot.exists():
            # Crash-safe retry: an already-written candidate may be identical,
            # or the destination must belong to this very track. Never trample
            # a different file with a coincidentally reused track id.
            if not slot.is_file() or (
                (not item or Path(os.fsdecode(item.path)).resolve() != destination)
                and sha256_file(slot) != sha256_file(staged)
            ):
                raise ValueError("Stable audio slot contains unexpected data")
        destination.parent.mkdir(parents=True, exist_ok=True)
        atomic_copy(staged, destination)
        if item:
            item.path = os.fsencode(destination)
            item.read()
        else:
            item = Item.from_path(str(destination))
            item.add(self.lib)
        item.pipeline_id = track["id"]
        item.pipeline_complete = "no"
        item.store()
        return self.result(item)

    def identify(self, path, title, hints=None):
        from beets import config, plugins
        from beets.autotag import Recommendation, Source, tag_item
        from beets.importer import SingletonImportTask
        from beets.library import Item

        item = Item.from_path(str(path))
        self.seed(item, title)
        seeded_from_source = hints is not None
        hints = hints or search_hints({"source_title": title,
            "tags": {"title": [item.title or title], "artist": [item.artist] if item.artist else []},
            "basis": "original_download_tags"})
        # Hints affect only the in-memory lookup. Never rewrite retained/source tags.
        if hints.get("title"):
            item.title = hints["title"]
        if hints.get("artist") or seeded_from_source:
            item.artist = hints.get("artist") or ""
            item.artists = [item.artist] if item.artist else []
        # Never let an embedded, previously assigned MBID short-circuit a fresh
        # candidate search. Fingerprinting and title/artist search start anew.
        ignored_mbid = item.mb_trackid or None
        for field in ("mb_trackid", "mb_albumid", "mb_artistid", "mb_albumartistid",
                      "mb_releasegroupid", "mb_releasetrackid", "acoustid_id", "acoustid_fingerprint"):
            setattr(item, field, "")
        item.mb_artistids = []
        item.mb_albumartistids = []
        seed = {"title": item.title, "artist": item.artist, "length_seconds": item.length,
                "ignored_embedded_mbid": ignored_mbid, "raw_source_title": title,
                "artist_hint_basis": hints.get("artist_basis", "unknown"),
                "artist_id_hint": hints.get("artist_id"), "version_clues": hints.get("version_clues", [])}
        task = SingletonImportTask(None, item)
        session = SimpleNamespace(config=config["import"])
        plugins.send("import_task_start", session=session, task=task)
        candidates, recommendation = tag_item(Source.from_item(item))
        self.raise_if_deferred()
        if self.http.failures:
            raise RuntimeError("; ".join(self.http.failures))
        plugins.send("import_task_apply", session=session, task=task)
        from beetsplug import chroma
        fingerprint_matches = getattr(chroma, "_matches", {}).get(item.path)
        fingerprint_ids = set(fingerprint_matches[0]) if fingerprint_matches else set()
        choices = [
            {
                "title": candidate.info.title,
                "artist": candidate.info.artist or "",
                "album": candidate.info.album or "",
                "mbid": candidate.info.track_id,
                "similarity": round(100 * (1 - float(candidate.distance)), 1),
                "match_score": round(100 * (1 - float(candidate.distance)), 1),
                "evidence": {**evidence_for_candidate(item, candidate, title),
                             "fingerprint_support": candidate.info.track_id in fingerprint_ids if fingerprint_ids else None},
                "description": candidate.disambig_string,
                "tags": candidate.info.item_data,
                "kind": "candidate",
            }
            for candidate in candidates
        ]
        fingerprint = {
            key: item.get(key)
            for key in ("acoustid_id", "acoustid_fingerprint")
            if item.get(key)
        }
        for choice in choices:
            choice["tags"].update(fingerprint)
        return {
            "choices": choices,
            "automatic": recommendation == Recommendation.strong,
            "recommendation": recommendation.name,
            "diagnostics": {"search_seed": seed,
                            "fingerprint_generated": bool(item.get("acoustid_fingerprint")),
                            "acoustid_id_present": bool(item.get("acoustid_id")),
                            "candidate_count": len(choices),
                            "fingerprint_status": "matched_recordings" if fingerprint_ids else
                                "no_usable_recording_link" if item.get("acoustid_id") else
                                "no_usable_lookup_match" if item.get("acoustid_fingerprint") else "not_generated",
                            "fingerprint_recording_ids": sorted(fingerprint_ids),
                            "top_score_gap": round(choices[0]["match_score"] - choices[1]["match_score"], 1) if len(choices) > 1 else None,
                            "score_note": "Weighted beets match score, not probability",
                            "search_hints": hints},
        }

    def raise_if_deferred(self):
        if self.http.deferred_failures:
            raise ApiDeferred(
                "; ".join(self.http.deferred_failures),
                retry_at=self.http.deferred_until or None,
            )

    def metadata_for_recording(self, recording_id: str):
        mb = self.plugins["musicbrainz"]
        info = mb.track_for_id(recording_id)
        self.raise_if_deferred()
        if not info:
            raise ValueError("MusicBrainz recording was not found")
        return {
            "title": info.title,
            "artist": info.artist or "",
            "album": info.album or "",
            "mbid": info.track_id,
            "similarity": 100.0,
            "description": "Current confirmed identity",
            "tags": info.item_data,
            "kind": "current",
        }

    def release_metadata(self, recording_id, explicit_release=None):
        """Enrich a confirmed recording only with a release containing that MBID.

        MusicBrainz's release browse results are associations, not a guarantee
        that beets will expose the recording in its filtered album track list
        (e.g. video/data tracks). Never fail an import just because the earliest
        *automatically* chosen edition cannot be used for enrichment.
        """
        mb = self.plugins["musicbrainz"]

        def compatible_release(release_id):
            album = mb.album_for_id(release_id)
            # A provider cooldown must still defer the entire operation; it is
            # not evidence that the recording has no matching release.
            self.raise_if_deferred()
            if not album:
                return None
            for track in album.tracks:
                if str(track.track_id).lower() == str(recording_id).lower():
                    return album, track.merge_with_album(album)
            return None

        if explicit_release:
            matched = compatible_release(explicit_release)
            if matched is None:
                raise ValueError(
                    f"MusicBrainz release {explicit_release} is missing or does not "
                    f"contain recording {recording_id} in its usable tracks. "
                    "Select another edition or choose automatic release selection."
                )
            return matched

        releases, offset = [], 0
        while True:
            data = mb.mb_api.get_json(
                mb.mb_api.api_root + "/release",
                params={"recording": recording_id, "limit": 100, "offset": offset},
            )
            self.raise_if_deferred()
            page = data.get("releases", [])
            releases.extend(page)
            offset += len(page)
            if offset >= data.get("release_count", offset) or not page:
                break
        official = sorted(
            (release for release in releases
             if release.get("status") == "Official" and release.get("id")),
            key=lambda release: (release.get("date") or "9999", release["id"]),
        )
        # A popular recording can occur on hundreds of compilations. Keep the
        # lookup bounded instead of holding the ingestion worker for minutes.
        max_lookups = 5
        for release in official[:max_lookups]:
            matched = compatible_release(release["id"])
            if matched is not None:
                return matched
            print(
                f"WARNING MusicBrainz release {release['id']} does not expose "
                f"recording {recording_id}; checking another official edition",
                file=sys.stderr,
            )
        if official:
            print(
                f"WARNING No usable official MusicBrainz release found for recording "
                f"{recording_id} among {min(len(official), max_lookups)} checked; "
                "saving the confirmed recording without album/date enrichment",
                file=sys.stderr,
            )
        return None, None

    def canonical_names(self, recording_id: str, release_id: str | None = None):
        """Fetch MusicBrainz's canonical names alongside preferred aliases."""
        from musicbrainz_search import valid_id

        recording_id = valid_id(recording_id)
        release_id = valid_id(release_id) if release_id else None
        if not recording_id:
            raise ValueError("A confirmed recording ID is required for localization")
        mb = self.plugins["musicbrainz"]
        recording = mb.mb_api.get_json(
            mb.mb_api.api_root + "/recording/" + recording_id,
            params={"inc": "artist-credits"},
        )
        self.raise_if_deferred()
        if not isinstance(recording, dict) or recording.get("id") != recording_id or not recording.get("title"):
            raise ValueError("MusicBrainz canonical recording response is invalid")
        release = None
        if release_id:
            release = mb.mb_api.get_json(
                mb.mb_api.api_root + "/release/" + release_id,
                params={"inc": "artist-credits"},
            )
            self.raise_if_deferred()
            if not isinstance(release, dict) or release.get("id") != release_id or not release.get("title"):
                raise ValueError("MusicBrainz canonical release response is invalid")
        return native_names(recording, release)

    def localize_existing(self, track, path):
        """Retag a staged copy without changing identity, album edition, or audio."""
        if not track.get("mbid") or track.get("metadata_edited"):
            raise ValueError("Only confirmed, unedited MusicBrainz recordings can be localized in bulk")
        mb = self.plugins["musicbrainz"]
        info = mb.track_for_id(track["mbid"])
        self.raise_if_deferred()
        if not info or str(info.track_id).lower() != track["mbid"].lower():
            raise ValueError("MusicBrainz recording identity changed during localization")
        album = None
        if track.get("release_id"):
            album, merged = self.release_metadata(track["mbid"], track["release_id"])
            # release_metadata() already verifies exact recording membership.
            # Its merged metadata is a beets item-data dict, not a TrackInfo.
            if album is None or merged is None:
                raise ValueError("Confirmed release no longer contains this recording")
        native = self.canonical_names(track["mbid"], track.get("release_id"))
        display = {"title": info.title, "artist": info.artist}
        # The same read-only resolver used by Approval/Language review picks
        # English titles on verified official releases. Beets' TrackInfo is
        # often only the original CJK recording name; don't silently undo an
        # English proposal when the actual reversible tag job executes.
        from catalogue import Catalogue
        from localized_names import preferred_recording_title
        try:
            with Catalogue(self.store).db() as con:
                row = con.execute(
                    "SELECT data FROM entities WHERE kind='recording' AND id=?",
                    (track["mbid"],),
                ).fetchone()
                if row:
                    recording = json.loads(row["data"])
                    chosen = preferred_recording_title(
                        con, track["mbid"], recording,
                        assigned_release_id=track.get("release_id"),
                    )
                    if chosen["source"] != "canonical":
                        display["title"] = chosen["title"]
        except sqlite3.OperationalError as exc:
            # Standalone Beets invocations may not have the optional Catalogue
            # initialized. Preserve the pre-existing Beets metadata behavior
            # without masking disk errors or malformed database schemas.
            if "no such table: entities" not in str(exc):
                raise
        if album is not None:
            display["album"] = album.album
            display["albumartist"] = (getattr(album, "albumartist", None)
                                      or getattr(album, "artist", None) or "")
        return apply_to_opus(path, display, native, include_album=album is not None)

    def measure_loudness(self, item):
        """Force fresh true-peak analysis, including when source gain tags exist.

        The pinned R128Task intentionally drops peak data. The regular task can
        measure both without storing a conflicting conventional gain tag.
        """
        from beetsplug.replaygain import PeakMethod, RgTask

        plugin = self.plugins["replaygain"]
        if plugin.backend_name != "ffmpeg":
            raise ValueError("This pipeline requires the ffmpeg ReplayGain backend")
        task = RgTask([item], None, 84, PeakMethod.true, "ffmpeg", plugin._log)
        task = plugin.backend_instance.compute_track_gain(task)
        if not task.track_gains or len(task.track_gains) != 1:
            raise ValueError("ReplayGain produced no track measurement")
        measured = task.track_gains[0]
        values = loudness_values(measured.gain, measured.peak)
        item.r128_track_gain = values["r128_track_gain"] / 256.0
        item.rg_track_gain = None
        item.rg_track_peak = values["replaygain_track_peak"]
        item.r128_album_gain = None
        item.rg_album_gain = None
        item.rg_album_peak = None
        return values

    def repair_file(self, track, path):
        """Only touch the staged copy; no identify, download, move or DB writes."""
        from beets.library import Item

        item = Item.from_path(str(path))
        values = self.measure_loudness(item)
        item.write()
        self.write_discovery_tags(path, track.get("discovered_at"), self.source_urls(track))
        write_loudness_tags(path, values)
        return {"file_path": str(path), "loudness": values}

    def refresh_album_item(self, track, path):
        """Update beets metadata from an album-only tag change, never moving files."""
        from beets.dbcore.query import MatchQuery
        from beets.library import Item
        candidate = Path(path).resolve()
        if not candidate.is_relative_to(self.directory) or not candidate.is_file():
            raise ValueError("Refusing album metadata refresh outside the user library")
        item = self.find_existing(track)
        if item:
            item.path = os.fsencode(candidate)
            item.read()
        else:
            item = Item.from_path(str(candidate))
            item.pipeline_id = track["id"]
            item.add(self.lib)
        if item.mb_albumid:
            other = self.lib.albums(MatchQuery("mb_albumid", item.mb_albumid)).get()
            if other:
                item.album_id = other.id
                item.store()
            else:
                item.album_id = None
                item.store()
                self.lib.add_album([item])
        else:
            item.album_id = None
            item.store()
        return self.result(item)

    def refresh_item(self, track):
        from beets.library import Item

        path = Path(track["file_path"]).resolve()
        if not path.is_relative_to(self.directory) or not path.is_file():
            raise ValueError("Current audio is missing or outside this user's library")
        item = self.find_existing(track)
        if item:
            item.path = os.fsencode(path)
            item.read()
            item.store()
        else:
            item = Item.from_path(str(path))
            item.pipeline_id = track["id"]
            item.add(self.lib)
        return self.result(item)

    def fetch_release_cover(self, release):
        """Fetch exact-release CAA bytes, never reuse album.artpath."""
        from artwork import MAX_BYTES
        target = SimpleNamespace(mb_albumid=release, mb_releasegroupid="",
                                 album=release, albumartist="")
        candidate = self.plugins["fetchart"].art_for_album(target, [], local_only=False)
        if not candidate or not candidate.path:
            return None
        # The enforced CAA source returns a temporary download. Never use an
        # existing Beets artpath or look at files in the published library.
        path = Path(os.fsdecode(candidate.path))
        if path.resolve().is_relative_to(self.directory):
            raise ValueError("Refusing shared library artwork as a release cover")
        try:
            with path.open("rb") as stream:
                return stream.read(MAX_BYTES + 1)
        finally:
            path.unlink(missing_ok=True)

    @staticmethod
    def detach_album_art(album):
        """Old album rows may reference the same shared sidecar. Retain bytes."""
        if album and album.artpath:
            album.artpath = None
            album.store(inherit=False)

    def finalize(self, track, path, selected, *, mode="apply", overrides=None,
                 operation=None):
        from beets.dbcore.query import MatchQuery
        from beets.library import Item

        overrides = overrides or {}
        existing = self.find_existing(track)
        if mode == "comment":
            if not existing:
                existing = Item.from_path(str(path))
                existing.pipeline_id = track["id"]
                existing.add(self.lib)
            if Path(os.fsdecode(existing.path)).resolve() != Path(path).resolve():
                raise ValueError("Beets path differs from the current asset; audit before changing tags")
            # A discovery-only update must not rewrite unrelated tags from the
            # beets row (including empty legacy identity/album/lyrics fields).
            existing.comments = music_comment(track.get("discovered_at"), self.source_urls(track))
            self.write_discovery_tags(os.fsdecode(existing.path), track.get("discovered_at"), self.source_urls(track))
            existing.store()
            return self.result(existing)

        source_reset = bool(selected and selected.get("kind") == "source")
        replace_identity = bool(selected and not selected.get("asis"))
        # Beets' Item.move() disambiguates an occupied destination by appending
        # ".1", ".2", etc. That breaks Navidrome's path-based continuity when
        # an existing recording is reapproved. Explicitly publish into the
        # immutable per-track slot instead. Never overwrite an unrelated file.
        slot = self.directory / "audio" / f"{track['id']}.opus"
        final_destination = slot.resolve()
        if not final_destination.is_relative_to(self.directory) or slot.is_symlink():
            raise ValueError("Stable audio destination is outside this user's library")
        if slot.exists():
            old_path = track.get("file_path")
            if not slot.is_file() or not old_path or Path(old_path).resolve() != final_destination:
                raise ValueError(
                    "Stable audio destination is already occupied by a different asset; "
                    "do not create a numbered audio path"
                )
        if replace_identity:
            # Clear stale art, lyrics, artists and IDs on the candidate, not the
            # still-playing active file. Reload the beets row to avoid old tags
            # leaking back into the replacement.
            clear_descriptive_tags(path, selected.get("source") if source_reset else None)
        item = existing or Item.from_path(str(path))
        item.path = os.fsencode(str(Path(path).resolve()))
        if replace_identity:
            item.album_id = None
            # Reset cached/legacy writable fields too; a read alone can leave
            # alias/flexible tag values on a reused beets item.
            item.clear()
            item.read()
        if source_reset or not replace_identity:
            self.seed(item, selected["source"]["source_title"] if source_reset else track["title"])
        album_info = None
        release_warning = None
        if replace_identity and not source_reset:
            for field in (
                "album", "albumartist", "mb_albumid", "mb_releasegroupid",
                "mb_releasetrackid",
            ):
                item[field] = ""
            for field in (
                "year", "month", "day", "original_year", "original_month",
                "original_day", "track", "tracktotal", "disc", "disctotal",
            ):
                item[field] = 0
            item.albumartists = []
            item.album_id = None
            item.lyrics = ""
            item.update(selected["tags"])
            recording = selected.get("mbid") or item.mb_trackid
            if recording:
                # A recording is not an album. Never silently select the oldest
                # official release (which may be a preview or compilation).
                exact_release = overrides.get("release_id")
                if not exact_release and recording == track.get("mbid"):
                    exact_release = track.get("release_id")
                album_info, data = self.release_metadata(recording, exact_release) if exact_release else (None, None)
                if data:
                    item.update(data)
                else:
                    # The recording identity is independent of release metadata.
                    # A candidate's embedded album ID/date must not survive when
                    # no official release containing this recording was resolved.
                    for field in ("album", "mb_albumid", "mb_releasegroupid", "mb_releasetrackid"):
                        item[field] = ""
                    for field in ("year", "month", "day", "original_year", "original_month", "original_day"):
                        item[field] = 0
                    if exact_release:
                        release_warning = (
                            "The selected MusicBrainz release did not yield usable release metadata; "
                            "recording identity was preserved without album tags."
                        )
                        print(f"WARNING {release_warning}", file=sys.stderr)

        if overrides.get("album") is not None and overrides["album"] != item.album:
            item.mb_albumid = ""
            item.mb_releasegroupid = ""
            item.album_id = None
        for key in ("artist", "title", "album"):
            if overrides.get(key) is not None:
                setattr(item, key, overrides[key])
        if overrides.get("artist") is not None:
            item.albumartist = overrides["artist"]
            item.artists = [overrides["artist"]]
            item.albumartists = [overrides["artist"]]

        if track.get("discovered_at"):
            item.comments = music_comment(track["discovered_at"], self.source_urls(track))
        item.pipeline_id = track["id"]
        item.source_url = track.get("source_url", "")
        item.discovered_at = track.get("discovered_at") or ""
        item.pipeline_operation = operation or ""
        item.pipeline_complete = "no"
        # Analyze before any persistent beets mutation. Failure must not activate
        # audio with absent or stale gain values.
        loudness = self.measure_loudness(item)
        if not item.id:
            item.add(self.lib)

        album = None
        if item.mb_albumid and item.album:
            album = self.lib.albums(MatchQuery("mb_albumid", item.mb_albumid)).get()
            if album:
                item.album_id = album.id
                item.store()
            else:
                album = self.lib.add_album([item])
        elif not item.mb_albumid:
            item.album_id = None

        # Resolve canonical names before touching the published audio.
        native = (self.canonical_names(item.mb_trackid, item.mb_albumid or None)
                  if replace_identity and not source_reset and item.mb_trackid else None)
        item.write()
        item.store()
        final_destination.parent.mkdir(parents=True, exist_ok=True)
        # The reviewed candidate lives on the state disk, which can differ
        # from the music filesystem. atomic_copy stages on the destination
        # filesystem and replaces the stable path atomically, with no ".1"
        # fallback. The caller keeps the old bytes/DB in its rollback backup.
        if Path(path).resolve() != final_destination:
            atomic_copy(Path(path), final_destination)
        item.path = os.fsencode(final_destination)
        item.store()
        final_path = final_destination
        if not final_path.is_file():
            raise RuntimeError("beets did not produce a final audio file")
        warnings: list[str] = []
        if release_warning:
            warnings.append(release_warning)

        def optional(label, action):
            try:
                action()
            except Exception as exc:
                warnings.append(f"{label}: {exc}")
                print(f"ERROR {label}: {exc}", file=sys.stderr)

        # Clear the old album's reference without deleting any shared file.
        # All new covers live in the independent release cache and Opus tags.
        self.detach_album_art(album)

        if not source_reset:
            optional("Lyrics", lambda: self.plugins["lyrics"].add_item_lyrics(item, True))
        # Beets/MediaFile may emit empty identity fields while writing a reused
        # item. A source reset has an explicit allowlist, so enforce it after the
        # last beets write as well, then synchronize the DB from the final file.
        if source_reset:
            clear_descriptive_tags(final_path, selected["source"])
        elif replace_identity and not source_reset and not item.mb_albumid:
            # No album was chosen. Never reuse unverified candidate edition tags.
            # Do not let beets republish an incompatible edition's raw tags.
            clear_release_tags(final_path, overrides.get("album"))
        artwork_result = None
        from artwork import Artwork
        service = Artwork(self.store)
        artwork_track = {**track, "id": track.get("artwork_track_id", track["id"]),
                         "mbid": item.mb_trackid or None, "release_id": item.mb_albumid or None}
        try:
            artwork_result = service.apply(artwork_track, final_path, source_reset=source_reset,
                                           release_fetcher=self.fetch_release_cover)
            warnings.extend(artwork_result.get("warnings", []))
        except Exception as exc:
            preference = service.preference(artwork_track)
            if preference and preference["mode"] == "manual":
                raise ValueError("Pinned artwork could not be restored; existing audio was retained. Repair the artwork selection before retrying.") from exc
            warnings.append(f"Track artwork: {exc}")
        # Plugins may write the file again, so force the raw compatibility tags last.
        self.write_discovery_tags(final_path, track.get("discovered_at"), self.source_urls(track))
        write_loudness_tags(final_path, loudness)
        if native is not None:
            apply_to_opus(final_path, {"title": item.title, "artist": item.artist,
                                       "album": item.album, "albumartist": item.albumartist}, native,
                          include_album=bool(item.mb_albumid),
                          clear_unassigned_album=not bool(item.mb_albumid))
        elif source_reset:
            # Source reset must also drop the prior localization marker.
            from mutagen.oggopus import OggOpus
            audio = OggOpus(str(final_path))
            audio.pop(POLICY_TAG, None)
            audio.save()
        if source_reset or (replace_identity and not item.mb_albumid):
            # Synchronize beets with the actual Opus fields after selective tag
            # cleanup, including normal recording-only approval (no release).
            # Otherwise a later beets write can resurrect the cleared edition.
            item.read()
        item.pipeline_artwork = json.dumps(artwork_result) if artwork_result else ""
        item.pipeline_complete = "yes"
        item.store()
        warnings.extend(self.http.failures)
        if not item.year:
            warnings.append("Release date is unknown; no discovery/upload date was substituted")
        if not item.lyrics and not source_reset:
            warnings.append("No lyrics were available from the configured lyrics source")
        if not item.get("r128_track_gain") and item.get("r128_track_gain") != 0:
            warnings.append("No R128 track gain was stored; inspect ReplayGain logs")
        return self.result(item) | {"warnings": warnings}

    @staticmethod
    def result(item):
        return {
            "file_path": os.fsdecode(item.path),
            "beets_id": item.id,
            "matched_title": f"{item.artist} - {item.title}" if item.artist else item.title,
            "mbid": item.mb_trackid or None,
            "release_id": item.mb_albumid or None,
            "artwork": json.loads(item.get("pipeline_artwork") or "null"),
        }


def main(request):
    mode = request["mode"]
    user = request.get("user") or request.get("track", {}).get("user_id")
    if mode == "album_refresh":
        return Bridge(user, local_only=True).refresh_album_item(request["track"], request["path"])
    if mode == "artwork_refresh":
        # Only read the changed file's standard tags and update the existing
        # Beets item. Do not initialize identification/artwork/lyrics plugins.
        return Bridge(user, local_only=True).refresh_item(request["track"])
    bridge = Bridge(user)
    if mode == "audio_edit_loudness":
        from beets.library import Item
        path = request["path"]
        values = bridge.measure_loudness(Item.from_path(str(path)))
        write_loudness_tags(path, values)
        return {"loudness": values}
    if mode == "audit_many":
        return bridge.audit_many(request["tracks"])
    if mode == "metadata":
        return bridge.metadata_for_recording(request["mbid"])

    track = request["track"]
    path = request.get("path", "")
    if mode in {"delete", "forget"}:
        return bridge.delete(track, delete_file=mode == "delete")
    if mode == "artwork":
        from artwork import Artwork
        return Artwork(bridge.store).apply(track, path, selection=request.get("selection"),
            framing=request.get("framing", "original"), refresh=bool(request.get("refresh")),
            release_fetcher=bridge.fetch_release_cover, repair_shared=bool(request.get("repair_shared")))
    if mode == "source_links":
        bridge.write_discovery_tags(path, track.get("discovered_at"), bridge.source_urls(track))
        return {}
    if mode == "repair":
        return bridge.repair_file(track, path)
    if mode == "refresh":
        return bridge.refresh_item(track)
    if mode == "language":
        return bridge.localize_existing(track, path)
    if mode == "inspect":
        item = bridge.find_existing(track)
        if item and item.get("pipeline_operation") == request.get("operation"):
            candidate = Path(os.fsdecode(item.path)).resolve()
            if candidate.is_file() and candidate.is_relative_to(bridge.directory):
                return {
                    "found": True,
                    "complete": item.get("pipeline_complete") == "yes",
                    **bridge.result(item),
                }
        return {"found": False}
    if mode == "identify":
        hints = track.get("search_hints")
        if hints is None and track.get("origin_id"):
            origin = bridge.store.one("SELECT * FROM track_origins WHERE id=? AND user_id=?",
                                      (track["origin_id"], track["user_id"]))
            if origin:
                hints = identification_hints(bridge.store, origin)
        if hints is None and ("source_channel" in track or "source_tags" in track):
            hints = search_hints({
                "source_title": track.get("source_title") or track["title"],
                "tags": track.get("source_tags") or {},
                "basis": track.get("source_basis") or "provider_title_only",
            }, {"channel": track.get("source_channel")})
        return bridge.identify(path, track["title"], hints)
    if mode == "temporary":
        return bridge.publish_temporary(track, path, request["source"])

    selected = request.get("selected")
    overrides = request.get("overrides", {})
    if overrides.get("mbid") or overrides.get("release_id"):
        recording_id = overrides.get("mbid") or track.get("mbid")
        if not recording_id:
            raise ValueError(
                "Specify a recording ID when assigning a release to an unmatched track"
            )
        if not selected or selected.get("asis") or selected.get("mbid") != recording_id:
            selected = bridge.metadata_for_recording(recording_id)
    return bridge.finalize(
        track,
        path,
        selected,
        mode=mode,
        overrides=overrides,
        operation=request.get("operation"),
    )


if __name__ == "__main__":
    try:
        request = json.loads(Path(sys.argv[1]).read_text())
        result = main(request)
        atomic_json(Path(sys.argv[2]), result)
    except ApiDeferred as exc:
        print(
            "WARNING DEFERRED " + json.dumps({
                "message": str(exc),
                "retry_at": getattr(exc, "retry_at", None),
            }),
            file=sys.stderr,
            flush=True,
        )
        sys.exit(75)
    except Exception:
        traceback.print_exc()
        sys.exit(1)
