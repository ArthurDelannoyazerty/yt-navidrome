"""Automatic genres, soundtrack context and portable analysis tags.

MusicBrainz describes the approved recording and its *selected* album. Audio
models describe the sound; neither an artist's soundtrack credit nor a model's
"cinematic" prediction establishes that a song comes from a game or film.
Unknown context therefore stays unknown, rather than becoming "normal".

The small public metadata cache shares the catalogue database and HTTP limiter.
It is independent of audio fingerprints, so network retries do not require new
inference. No user rating or other listening history is read or written here.
"""
from __future__ import annotations

import json
import math
import re
import time
import unicodedata
from datetime import datetime

from http_policy import (ApiDeferred, MUSICBRAINZ_BACKGROUND,
                         MusicBrainzPriority, musicbrainz_priority)
from musicbrainz_search import valid_id

METADATA_VERSION = "musicbrainz-genres-context-v1"
CACHE_TTL_SECONDS = 90 * 86400
CONTEXT_LABELS = {
    "anime": "Anime",
    "video-game": "Video Game Soundtrack",
    "film": "Film Soundtrack",
    "soundtrack": "Soundtrack",
}
MANAGED_TAGS = frozenset({
    "BPM", "INITIALKEY", "KEY", "GENRE", "MOOD", "ENERGY",
    "DANCEABILITY", "INSTRUMENTALNESS", "SOUNDTRACK_CONTEXT",
    "INGESTOR_GENRE_SOURCE",
})

_CONTEXT_ALIASES = {
    "anime": {"anime", "anime music", "anime soundtrack", "anime ost",
              "anison", "anisong", "アニメ", "アニソン", "アニメソング"},
    "video-game": {"video game", "video game music", "video game soundtrack",
                   "video game ost", "video game score", "videogame music",
                   "videogame soundtrack", "game soundtrack", "game ost",
                   "computer game music", "vgm", "ゲーム音楽",
                   "musique de jeu vidéo", "musique de jeux vidéo"},
    "film": {"film score", "movie score", "film soundtrack", "movie soundtrack",
             "motion picture soundtrack", "film music", "movie music", "film ost",
             "movie ost", "bande originale de film"},
    "soundtrack": {"soundtrack", "original soundtrack", "ost", "score",
                   "television soundtrack", "tv soundtrack", "tv score",
                   "television music", "bande originale"},
}
_TITLE_CONTEXTS = {
    "anime": re.compile(r"\banime\s+(?:original\s+)?(?:soundtrack|ost|opening|ending|theme)\b"
                        r"|\b(?:opening|ending|theme)\s+(?:from|for)\s+(?:the\s+)?anime\b"
                        r"|TV\s*アニメ|アニメ[^\n]{0,80}(?:主題歌|サウンドトラック)", re.I),
    "video-game": re.compile(r"\bvideo\s*game\s+(?:original\s+)?(?:soundtrack|score|music|ost)\b"
                             r"|\boriginal\s+game\s+soundtrack\b"
                             r"|\bsoundtrack\s+(?:from|for)\s+(?:the\s+)?video\s*game\b", re.I),
    "film": re.compile(r"\b(?:original\s+)?motion\s+picture\s+(?:soundtrack|score)\b"
                       r"|\boriginal\s+film\s+(?:soundtrack|score)\b"
                       r"|\b(?:music|soundtrack|score)\s+(?:from|for)\s+(?:the\s+)?(?:film|movie)\b", re.I),
    "soundtrack": re.compile(r"\bsoundtrack\b|\bost\b|サウンドトラック", re.I),
}
_INCLUDES = {
    "recording": "genres+tags+artist-credits+work-rels",
    "release": "genres+tags+release-groups+artist-credits",
    "release-group": "genres+tags+url-rels",
    "artist": "genres+tags",
}
_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS audio_analysis_metadata_cache (
 kind TEXT NOT NULL, entity_id TEXT NOT NULL, data TEXT NOT NULL,
 checked_at REAL NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
 error TEXT, PRIMARY KEY(kind,entity_id)
);
"""


def _text(value, maximum=100):
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKC", value)
    if any(ord(c) < 32 for c in value):
        return ""
    value = value.strip()
    return value if 0 < len(value) <= maximum else ""


def _context_name(value):
    return re.sub(r"\s+", " ", _text(value).casefold().replace("-", " "))


def _context_for(value):
    name = _context_name(value)
    return next((kind for kind, names in _CONTEXT_ALIASES.items() if name in names), None)


def _votes(value):
    try:
        return max(0, int(value.get("count", 1)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _styles(entity):
    """Use supported genres, never arbitrary folk tags such as 'seen live'."""
    votes = {}
    for item in entity.get("genres") or []:
        if not isinstance(item, dict):
            continue
        name, count = _text(item.get("name")).casefold(), _votes(item)
        if name and count > 0 and not _context_for(name):
            votes[name] = max(votes.get(name, 0), count)
    # Keep strong genres where votes exist; sparse one-vote entries still work.
    cutoff = max(1, math.ceil(max(votes.values(), default=0) * 0.2))
    return [name for name, count in sorted(votes.items(), key=lambda x: (-x[1], x[0]))
            if count >= cutoff][:6]


def _compilation(entity):
    return any(str(value).casefold() == "compilation"
               for value in (entity.get("secondary-types") or []))


def classify_metadata(recording, *, release=None, release_group=None, artists=(),
                      acoustic_genres=()):
    """Classify already scoped entities, without I/O or source-title guessing.

    Only the explicitly assigned release/group may be supplied. Recording
    ``releases`` lists are intentionally ignored. Context labels are also added
    to GENRE so existing Navidrome/Feishin genre filters can find soundtracks.
    Album styles do not spill across a known compilation; acoustic style is a
    safer fallback there. Artist fallback is limited to one credited artist.
    """
    entities = [("recording", recording or {}), ("release", release or {}),
                ("release-group", release_group or {})]
    contexts, context_evidence = set(), []

    def evidence(context, kind, entity, source, value):
        contexts.add(context)
        context_evidence.append({"context": context, "source": source,
                                 "entity_kind": kind, "entity_id": entity.get("id"),
                                 "evidence": str(value)[:200]})

    for kind, entity in entities:
        for field in ("genres", "tags"):
            for item in entity.get(field) or []:
                if isinstance(item, dict) and _votes(item) > 0:
                    context = _context_for(item.get("name"))
                    if context:
                        evidence(context, kind, entity, "musicbrainz-" + field,
                                 item["name"])
        for subtype in entity.get("secondary-types") or []:
            if str(subtype).casefold() == "soundtrack":
                evidence("soundtrack", kind, entity, "musicbrainz-type", subtype)
        title = _text(entity.get("title"), 2000)
        for context, pattern in _TITLE_CONTEXTS.items():
            if match := pattern.search(title):
                evidence(context, kind, entity, "musicbrainz-title-marker", match[0])
        for relation in entity.get("relations") or []:
            if not isinstance(relation, dict):
                continue
            # IMDb includes TV and games, and VGMdb includes anime. Neither is
            # evidence of a particular media category. Release-group IMDb links
            # explicitly mean the release group is a soundtrack.
            if (kind == "release-group" and relation.get("target-type") == "url"
                    and str(relation.get("type", "")).casefold() == "imdb"):
                evidence("soundtrack", kind, entity, "musicbrainz-relationship", "imdb")
            work = relation.get("work") or {}
            if (kind == "recording" and relation.get("target-type") == "work"
                    and isinstance(work, dict) and str(work.get("type")).casefold() == "soundtrack"):
                evidence("soundtrack", "work", work, "musicbrainz-type", "Soundtrack")

    if contexts - {"soundtrack"}:
        contexts.discard("soundtrack")
    context_values = [value for value in CONTEXT_LABELS if value in contexts]
    genres, genre_evidence = [], []
    is_compilation = _compilation(release or {}) or _compilation(release_group or {})
    for kind, entity in entities:
        if kind != "recording" and is_compilation:
            continue
        styles = _styles(entity)
        if styles:
            genres = styles
            genre_evidence = [{"name": name, "source": "musicbrainz-" + kind,
                               "entity_kind": kind, "entity_id": entity.get("id")}
                              for name in styles]
            break
    if not genres:
        for item in acoustic_genres or []:
            name = _text(item if isinstance(item, str) else item.get("name")
                         if isinstance(item, dict) else None).casefold()
            # Acoustic soundtrack/cinematic scores are not origin evidence.
            if name and not _context_for(name) and name not in genres:
                genres.append(name)
                genre_evidence.append({"name": name, "source": "audio-model"})
            if len(genres) == 3:
                break
    artists = [artist for artist in artists if isinstance(artist, dict)]
    if not genres and len(artists) == 1:
        artist = artists[0]
        # MusicBrainz's special Various Artists entity is never a style source.
        if artist.get("id") != "89ad4ac3-39f7-470e-963a-56509c546377":
            genres = _styles(artist)
            genre_evidence = [{"name": name, "source": "musicbrainz-artist-fallback",
                               "entity_kind": "artist", "entity_id": artist.get("id")}
                              for name in genres]
    genres += [CONTEXT_LABELS[value] for value in context_values]
    return {"genres": genres, "contexts": context_values,
            "context_status": "identified" if context_values else "unknown",
            "provenance": {"genres": genre_evidence, "contexts": context_evidence}}


class AudioMetadata:
    """Synchronous helper; run in a worker thread, never the API event loop."""

    def __init__(self, catalogue):
        self.catalogue = catalogue
        self._initialized = False

    def init(self):
        with self.catalogue.db() as con:
            con.executescript(_CACHE_SCHEMA)
        self._initialized = True

    def _save(self, kind, identity, data, checked_at, retry_at=0, error=None):
        with self.catalogue.db() as con:
            con.execute("""INSERT INTO audio_analysis_metadata_cache VALUES (?,?,?,?,?,?)
                ON CONFLICT(kind,entity_id) DO UPDATE SET data=excluded.data,
                checked_at=excluded.checked_at,retry_at=excluded.retry_at,error=excluded.error""",
                (kind, identity, json.dumps(data, ensure_ascii=False), checked_at, retry_at, error))

    def _lookup(self, kind, identity, errors, *, stop=None):
        if not (identity := valid_id(identity)):
            return {}
        now = time.time()
        with self.catalogue.db() as con:
            cached = con.execute("SELECT * FROM audio_analysis_metadata_cache WHERE kind=? AND entity_id=?",
                                 (kind, identity)).fetchone()
            public = con.execute("SELECT data,fetched_at FROM entities WHERE kind=? AND id=?",
                                 (kind, identity)).fetchone()
        data, checked_at = (json.loads(cached["data"]), cached["checked_at"]) if cached else ({}, 0)
        if cached and cached["error"] and cached["retry_at"] > now:
            errors.append({"kind": kind, "id": identity, "message": cached["error"],
                           "retry_at": cached["retry_at"]})
            return data
        if cached and not cached["error"] and checked_at > now - CACHE_TTL_SECONDS:
            return data
        if not cached and public:
            candidate = json.loads(public["data"])
            required = {"genres", "tags"}
            if kind == "recording":
                required.add("artist-credit")
            elif kind == "release":
                required.add("release-group")
            try:
                public_at = datetime.fromisoformat(public["fetched_at"].replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError, AttributeError):
                public_at = 0
            data = candidate
            if required <= candidate.keys() and public_at > now - CACHE_TTL_SECONDS:
                self._save(kind, identity, data, public_at)
                return data
        # Once the provider defers one call, use what is cached and let the next
        # durable pass resume. Never turn one offline job into many HTTP waits.
        if errors or (stop is not None and stop.is_set()):
            errors.append({"kind": kind, "id": identity,
                           "message": "Metadata lookup deferred" if errors else "Worker stopped",
                           "retry_at": max([now + 30] + [e["retry_at"] for e in errors])})
            return data
        try:
            with musicbrainz_priority(MusicBrainzPriority(MUSICBRAINZ_BACKGROUND)):
                fetched = self.catalogue.request("/" + kind + "/" + identity,
                                                 {"inc": _INCLUDES[kind]})
            if not isinstance(fetched, dict) or valid_id(fetched.get("id")) != identity:
                raise ValueError("MusicBrainz returned the wrong entity")
            data = {**data, **fetched}
            # An explicitly requested empty field is authoritative too: don't
            # resurrect a retracted genre from a previous cached response.
            for field in ("genres", "tags"):
                data[field] = fetched.get(field) or []
            if kind in {"recording", "release-group"}:
                data["relations"] = fetched.get("relations") or []
            if kind in {"recording", "release"}:
                data["artist-credit"] = fetched.get("artist-credit") or []
            if kind == "release":
                data["release-group"] = fetched.get("release-group") or {}
            with self.catalogue.db() as con:
                self.catalogue.ingest(con, kind, data)
            self._save(kind, identity, data, now)
            return data
        except (ApiDeferred, LookupError, ValueError) as exc:
            retry_at = max(now + 30, float(getattr(exc, "retry_at", None) or
                                          now + (7 * 86400 if isinstance(exc, LookupError) else 300)))
            message = str(exc)[:500]
            self._save(kind, identity, data, checked_at, retry_at, message)
            errors.append({"kind": kind, "id": identity, "message": message, "retry_at": retry_at})
            return data

    def enrich(self, track, *, acoustic_genres=(), stop=None):
        # A user can explicitly approve source metadata without assigning a
        # MusicBrainz identity. Local inference still works, but source titles
        # are not substituted for an approved recording's provenance.
        if not track.get("mbid"):
            result = classify_metadata({}, acoustic_genres=acoustic_genres)
            result.update(metadata_version=METADATA_VERSION, metadata_errors=[],
                          metadata_status="complete", metadata_lookup="no-approved-recording")
            return result
        if not self._initialized:
            self.init()
        if not valid_id(track.get("mbid")):
            raise ValueError("Audio metadata requires an approved MusicBrainz recording ID")
        if track.get("release_id") and not valid_id(track["release_id"]):
            raise ValueError("Assigned MusicBrainz release ID is invalid")
        errors = []
        recording = self._lookup("recording", track["mbid"], errors, stop=stop)
        release, group = {}, {}
        if track.get("release_id"):
            release = self._lookup("release", track["release_id"], errors, stop=stop)
            group_id = (release.get("release-group") or {}).get("id")
            if group_id:
                group = self._lookup("release-group", group_id, errors, stop=stop)
        result = classify_metadata(recording, release=release, release_group=group,
                                   acoustic_genres=acoustic_genres)
        # Acoustic/recording/album styles avoid irrelevant artist-wide fallback
        # requests. Only a single credited artist can provide a safe fallback.
        if not result["provenance"]["genres"]:
            identities = {valid_id(credit["artist"].get("id"))
                          for credit in recording.get("artist-credit") or []
                          if isinstance(credit, dict) and isinstance(credit.get("artist"), dict)} - {None}
            if len(identities) == 1:
                identity = next(iter(identities))
                if identity != "89ad4ac3-39f7-470e-963a-56509c546377":
                    artist = self._lookup("artist", identity, errors, stop=stop)
                    result = classify_metadata(recording, release=release, release_group=group,
                                               artists=[artist], acoustic_genres=acoustic_genres)
        result.update(metadata_version=METADATA_VERSION, metadata_errors=errors,
                      metadata_status=("partial" if recording or release or group else "unavailable")
                      if errors else "complete")
        return result


def _finite(value, minimum, maximum):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) and minimum <= number <= maximum else None


def make_tags(analysis):
    """Allowlisted multivalue Opus tags. Clear MANAGED_TAGS before applying.

    Energy, danceability and instrumentalness are model scores in [0, 1], not
    measurements of volume or guarantees about an individual recording.
    Unknown/invalid values are omitted; they never become zero placeholders.
    """
    result = {}
    bpm = _finite(analysis.get("bpm"), 1, 1000)
    if bpm is not None:
        result["BPM"] = [f"{bpm:.3f}".rstrip("0").rstrip(".")]
    key = _text(analysis.get("key"), 20)
    match = re.fullmatch(r"([A-Ga-g])([#b♯♭]?)(?:\s+(major|minor)|([mM]?))", key)
    if match:
        note, accidental, mode, short = match.groups()
        key = note.upper() + accidental.replace("♯", "#").replace("♭", "b")
        result["INITIALKEY"] = [key + ("m" if mode == "minor" or short == "m" else "")]
    for field, tag in (("energy", "ENERGY"), ("danceability", "DANCEABILITY"),
                       ("instrumental", "INSTRUMENTALNESS")):
        if (value := _finite(analysis.get(field), 0, 1)) is not None:
            result[tag] = [f"{value:.6f}".rstrip("0").rstrip(".")]
    for field, tag in (("genres", "GENRE"), ("moods", "MOOD")):
        values = []
        raw_values = analysis.get(field) or []
        if not isinstance(raw_values, (list, tuple)):
            continue
        for raw in raw_values:
            if (value := _text(raw)) and value.casefold() not in {x.casefold() for x in values}:
                values.append(value)
            if len(values) >= 12:
                break
        if values:
            result[tag] = values
    contexts = [value for value in CONTEXT_LABELS if value in (analysis.get("contexts") or [])]
    if contexts:
        result["SOUNDTRACK_CONTEXT"] = contexts
    provenance = analysis.get("provenance") or {}
    provenance = provenance.get("metadata", provenance)
    sources = sorted({_text(item.get("source")) for item in provenance.get("genres", [])
                      if isinstance(item, dict) and _text(item.get("source"))})
    if sources:
        result["INGESTOR_GENRE_SOURCE"] = sources
    return result
