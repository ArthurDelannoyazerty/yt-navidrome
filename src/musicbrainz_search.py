"""Interactive MusicBrainz search, independent of automatic fingerprint matching.

Public metadata is cached briefly. All network attempts use the same persistent
host limiter as beets; the browser's 500 ms debounce is not a server rate limit.
"""
from __future__ import annotations

import asyncio
import copy
import os
import re
import time
import uuid
from collections import OrderedDict

import requests

from http_policy import (ApiDeferred, HttpPolicy, MusicBrainzPriority,
                         MUSICBRAINZ_BACKGROUND, MUSICBRAINZ_INTERACTIVE,
                         musicbrainz_priority)
from state_machines import CACHE, cache_state
from metadata_hints import clean_search_text, normalized_words
from localized_names import preferred_english_name

API_ROOT = "https://musicbrainz.org/ws/2/"
PAGE_SIZE = 20
USER_AGENT = "Music-Ingestor/0.4 (+https://github.com/ArthurDelannoyazerty/yt-navidrome)"
_SPECIAL = re.compile(r'([+\-!(){}\[\]^"~*?:\\/|&])')


def terms(value: str) -> str:
    """Literal user words, not arbitrary Lucene syntax or field injection."""
    words = value.split()
    # Quoted individual terms preserve AND/OR/NOT as names, not operators.
    return " AND ".join('"' + _SPECIAL.sub(r"\\\1", word) + '"' for word in words)


def query_for(entity: str, title: str, artist: str, artist_id: str | None) -> str:
    if entity not in {"recording", "artist"}:
        raise ValueError("Search recordings or artists")
    if max(len(title), len(artist)) > 200:
        raise ValueError("Search fields must contain at most 200 characters")
    if entity == "artist":
        if len(artist.strip()) < 2:
            raise ValueError("Enter at least two characters for the artist")
        return f"artist:({terms(artist)})"
    filters = []
    if title.strip():
        filters.append(f"recording:({terms(title)})")
    if artist_id:
        filters.append("arid:" + str(uuid.UUID(artist_id)))
    elif artist.strip():
        filters.append(f"artist:({terms(artist)})")
    if not artist_id and len(title.strip()) + len(artist.strip()) < 2:
        raise ValueError("Enter a song title or artist (at least two characters)")
    return " AND ".join(filters)


def valid_id(value) -> str | None:
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def artist_credit(values) -> str:
    return "".join(
        (value.get("name") or value.get("artist", {}).get("name") or "") + (value.get("joinphrase") or "")
        for value in values or [] if isinstance(value, dict)
    )[:1000]



def aliases(values) -> list[dict]:
    return [{"name": str(v.get("name") or "")[:200], "sort_name": str(v.get("sort-name") or "")[:200],
             "locale": v.get("locale"), "primary": bool(v.get("primary")), "type": v.get("type")}
            for v in (values or [])[:30] if isinstance(v, dict) and v.get("name")]


def artist_details(values) -> list[dict]:
    results = []
    for value in values or []:
        if not isinstance(value, dict):
            continue
        artist = value.get("artist") or {}
        if identity := valid_id(artist.get("id")):
            results.append({"id": identity, "name": str(artist.get("name") or value.get("name") or "")[:200],
                            "preferred_name": preferred_english_name(artist, field="name"),
                            "credited_name": str(value.get("name") or artist.get("name") or "")[:200],
                            "sort_name": str(artist.get("sort-name") or "")[:200],
                            "aliases": aliases(artist.get("aliases"))})
    return results

def normalize(data: dict, entity: str, page: int) -> dict:
    plural = "recordings" if entity == "recording" else "artists"
    raw = data.get(plural)
    if not isinstance(raw, list) or not isinstance(data.get("count"), int):
        raise ValueError("MusicBrainz returned an invalid search response")
    items = []
    for value in raw[:PAGE_SIZE]:
        if not isinstance(value, dict) or not (identity := valid_id(value.get("id"))):
            continue
        item = {"id": identity, "score": value.get("score"),
                "disambiguation": str(value.get("disambiguation") or "")[:1000]}
        if entity == "artist":
            item.update(name=str(value.get("name") or "Unknown artist")[:1000],
                        preferred_name=preferred_english_name(value, field="name"),
                        country=value.get("country"), type=value.get("type"),
                        sort_name=str(value.get("sort-name") or "")[:200], aliases=aliases(value.get("aliases")))
        else:
            releases = []
            for release in (value.get("releases") or [])[:20]:
                if rid := valid_id(release.get("id")):
                    releases.append({"id": rid, "title": str(release.get("title") or "Untitled")[:1000],
                                     "preferred_title": preferred_english_name(release),
                                     "date": release.get("date"), "country": release.get("country"),
                                     "status": release.get("status")})
            credited = artist_details(value.get("artist-credit"))
            english_artist = "".join(
                (artist["preferred_name"] if artist.get("preferred_name") != artist.get("name")
                 else artist.get("credited_name") or artist["name"]) +
                str(raw.get("joinphrase") or "")
                for artist, raw in zip(credited, [v for v in value.get("artist-credit") or [] if isinstance(v, dict)])
            )[:1000]
            item.update(title=str(value.get("title") or "Unknown title")[:1000],
                        preferred_title=preferred_english_name(value),
                        artist=artist_credit(value.get("artist-credit")),
                        preferred_artist=english_artist or artist_credit(value.get("artist-credit")),
                        artists=credited,
                        length_ms=value.get("length"), first_release_date=value.get("first-release-date"),
                        releases=releases)
        items.append(item)
    return {"items": items, "total": max(0, data["count"]), "page": page, "limit": PAGE_SIZE,
            "entity": entity, "score_note": "Text-search relevance, not audio-match confidence"}


class MusicBrainzSearch:
    def __init__(self, store):
        self.store = store
        self.cache: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
        self.pending: dict[tuple, asyncio.Task] = {}
        self.pending_priority: dict[tuple, MusicBrainzPriority] = {}
        self.prefetch = None  # Set by create_app after catalogue initialization.

    def request(self, entity: str, query: str, page: int) -> dict:
        policy = HttpPolicy(self.store)
        with requests.Session() as session:
            prepared = session.prepare_request(requests.Request(
                "GET", API_ROOT + entity,
                params={"query": query, "fmt": "json", "limit": PAGE_SIZE, "offset": (page - 1) * PAGE_SIZE},
                headers={"User-Agent": os.getenv("HTTP_USER_AGENT") or USER_AGENT, "Accept": "application/json"},
            ))
            response = policy.send(requests.sessions.Session.send, session, prepared,
                                   timeout=(5, 15), allow_redirects=False)
            try:
                if response.status_code != 200:
                    raise ApiDeferred(f"MusicBrainz search returned HTTP {response.status_code}", retry_at=time.time() + 60)
                return normalize(response.json(), entity, page)
            finally:
                response.close()

    def request_releases(self, recording_id: str, page: int) -> dict:
        """Browse actual releases for a recording; search snippets are incomplete."""
        policy = HttpPolicy(self.store)
        with requests.Session() as session:
            prepared = session.prepare_request(requests.Request(
                "GET", API_ROOT + "release",
                params={"recording": recording_id, "fmt": "json", "limit": 100, "offset": (page - 1) * 100},
                headers={"User-Agent": os.getenv("HTTP_USER_AGENT") or USER_AGENT, "Accept": "application/json"},
            ))
            response = policy.send(requests.sessions.Session.send, session, prepared,
                                   timeout=(5, 15), allow_redirects=False)
            try:
                if response.status_code != 200:
                    raise ApiDeferred(f"MusicBrainz releases returned HTTP {response.status_code}",
                                      retry_at=time.time() + 60)
                data = response.json()
                raw = data.get("releases")
                if not isinstance(raw, list):
                    raise ValueError("MusicBrainz returned an invalid release list")
                releases = []
                for release in raw:
                    if not isinstance(release, dict):
                        continue
                    if rid := valid_id(release.get("id")):
                        releases.append({"id": rid, "title": str(release.get("title") or "Untitled")[:1000],
                                         "date": release.get("date"), "country": release.get("country"),
                                         "status": release.get("status"),
                                         "language": (release.get("text-representation") or {}).get("language")})
                return {"recording_id": recording_id, "releases": releases,
                        "page": page, "total": max(0, int(data.get("release-count",
                            data.get("release_count", len(releases)))))}
            finally:
                response.close()

    def request_official_release_tracklist(self, release_id: str) -> dict:
        """Fetch one English-language *official* release, for exact track IDs.

        This is a bounded, background Approval request. Only a completely
        verified release response is eligible for the shared Catalogue cache;
        a Romanized or unrelated release must never be treated as English.
        """
        from localized_names import english_release_language

        identity = valid_id(release_id)
        if identity != release_id:
            raise ValueError("Invalid MusicBrainz release ID")
        policy = HttpPolicy(self.store)
        with requests.Session() as session:
            prepared = session.prepare_request(requests.Request(
                "GET", API_ROOT + "release/" + identity,
                params={"fmt": "json", "inc": "recordings+artist-credits+release-groups"},
                headers={"User-Agent": os.getenv("HTTP_USER_AGENT") or USER_AGENT,
                         "Accept": "application/json"},
            ))
            response = policy.send(requests.sessions.Session.send, session, prepared,
                                   timeout=(5, 15), allow_redirects=False)
            try:
                if response.status_code == 404:
                    raise ValueError("MusicBrainz release was not found")
                if response.status_code != 200:
                    raise ApiDeferred(
                        f"MusicBrainz official release lookup returned HTTP {response.status_code}",
                        retry_at=time.time() + 60,
                    )
                value = response.json()
                if valid_id(value.get("id")) != identity:
                    raise ValueError("MusicBrainz returned an unrelated release")
                language = (value.get("text-representation") or {}).get("language")
                if (str(value.get("status") or "").casefold() != "official"
                        or not english_release_language(language)):
                    return {"id": identity, "accepted": False}
                if not isinstance(value.get("media"), list):
                    raise ValueError("MusicBrainz English release has no complete tracklist")
                return {"id": identity, "accepted": True, "release": value}
            finally:
                response.close()

    def request_pseudo_release_titles(self, release_id: str) -> dict:
        """Fetch exact recording IDs and translated track titles from one pseudo-release.

        A track's name on a pseudo-release is NOT a recording alias. Use only
        exact recording MBIDs in its tracklist, never a fuzzy title/artist match.
        """
        identity = valid_id(release_id)
        if identity != release_id:
            raise ValueError("Invalid MusicBrainz pseudo-release ID")
        policy = HttpPolicy(self.store)
        with requests.Session() as session:
            prepared = session.prepare_request(requests.Request(
                "GET", API_ROOT + "release/" + identity,
                params={"fmt": "json", "inc": "recordings"},
                headers={"User-Agent": os.getenv("HTTP_USER_AGENT") or USER_AGENT,
                         "Accept": "application/json"},
            ))
            response = policy.send(requests.sessions.Session.send, session, prepared,
                                   timeout=(5, 15), allow_redirects=False)
            try:
                if response.status_code == 404:
                    raise ValueError("MusicBrainz pseudo-release was not found")
                if response.status_code != 200:
                    raise ApiDeferred(
                        f"MusicBrainz pseudo-release lookup returned HTTP {response.status_code}",
                        retry_at=time.time() + 60,
                    )
                value = response.json()
                if valid_id(value.get("id")) != identity:
                    raise ValueError("MusicBrainz returned a different release identity")
                if str(value.get("status") or "").casefold() != "pseudo-release":
                    return {"id": identity, "status": "not-pseudo", "titles": []}
                language = str((value.get("text-representation") or {}).get("language") or "").lower()
                titles = []
                seen = set()
                for medium in value.get("media") or []:
                    for track in medium.get("tracks") or []:
                        recording = track.get("recording") or {}
                        rid = valid_id(recording.get("id"))
                        title = str(track.get("title") or "")[:1000].strip()
                        if not rid or not title or (rid, title) in seen:
                            continue
                        seen.add((rid, title))
                        titles.append({"recording_id": rid, "title": title, "language": language})
                return {"id": identity, "status": "pseudo-release", "titles": titles}
            finally:
                response.close()

    async def releases(self, recording_id: str, page: int = 1) -> dict:
        identity = valid_id(recording_id)
        if not identity:
            raise ValueError("Invalid MusicBrainz recording ID")
        if type(page) is not int or not 1 <= page <= 20:
            raise ValueError("Release page must be between 1 and 20")
        return await self._cached(("releases", identity, page),
                                  lambda: self.request_releases(identity, page))

    def request_artist(self, artist_id: str) -> dict:
        """Resolve IDs server-side before storing an explicitly confirmed alias."""
        policy = HttpPolicy(self.store)
        with requests.Session() as session:
            prepared = session.prepare_request(requests.Request(
                "GET", API_ROOT + "artist/" + artist_id, params={"fmt": "json", "inc": "aliases"},
                headers={"User-Agent": os.getenv("HTTP_USER_AGENT") or USER_AGENT, "Accept": "application/json"},
            ))
            response = policy.send(requests.sessions.Session.send, session, prepared,
                                   timeout=(5, 15), allow_redirects=False)
            try:
                if response.status_code == 404:
                    raise ValueError("MusicBrainz artist was not found")
                if response.status_code != 200:
                    raise ApiDeferred(f"MusicBrainz artist lookup returned HTTP {response.status_code}", retry_at=time.time() + 60)
                value = response.json()
                if valid_id(value.get("id")) != artist_id or not value.get("name"):
                    raise ValueError("MusicBrainz returned an invalid artist")
                return {"id": artist_id, "name": str(value["name"])[:200], "aliases": aliases(value.get("aliases"))}
            finally:
                response.close()

    async def _cached(self, key, request, *, interactive=True):
        cached = self.cache.get(key)
        phase = cache_state(cached, key in self.pending, time.monotonic())
        if phase == "FRESH":
            self.cache.move_to_end(key)
            return copy.deepcopy(cached[1])
        if phase != "FETCHING":
            CACHE.send(phase, "fetch")
            # Background cache warming cannot consume the live search budget.
            # Both lanes remain bounded and identical lookups still coalesce.
            pending_count = (sum(priority.value == MUSICBRAINZ_INTERACTIVE
                                 for priority in self.pending_priority.values())
                             if interactive else len(self.pending))
            if pending_count >= 4:
                raise ApiDeferred("MusicBrainz search is busy; retry shortly", retry_at=time.time() + 2)
            priority = MusicBrainzPriority(
                MUSICBRAINZ_INTERACTIVE if interactive else MUSICBRAINZ_BACKGROUND)

            async def fetch():
                try:
                    with musicbrainz_priority(priority):
                        result = await asyncio.to_thread(request)
                    CACHE.send("FETCHING", "resolve")
                    self.cache[key] = (time.monotonic() + 120, result)
                    self.cache.move_to_end(key)
                    while len(self.cache) > 128:
                        self.cache.popitem(last=False)
                    return result
                except BaseException:
                    CACHE.send("FETCHING", "fail_stale" if cached else "fail_empty")
                    raise
                finally:
                    self.pending.pop(key, None)
                    self.pending_priority.pop(key, None)

            task = asyncio.create_task(fetch())
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            self.pending[key] = task
            self.pending_priority[key] = priority
        else:
            task = self.pending[key]
            priority = self.pending_priority[key]
            if interactive and priority.value != MUSICBRAINZ_INTERACTIVE:
                await asyncio.to_thread(priority.promote, self.store)
        return copy.deepcopy(await asyncio.shield(task))

    def request_recording_names(self, recording_id):
        """Exact MusicBrainz original/English names for a Beets candidate.

        Unlike free-text search, these names belong to one immutable recording
        MBID and cannot accidentally change an approval's selected identity.
        """
        policy = HttpPolicy(self.store)
        with requests.Session() as session:
            request = requests.Request(
                "GET", API_ROOT + "recording/" + recording_id,
                params={"fmt": "json", "inc": "aliases+artist-credits"},
                headers={"User-Agent": os.getenv("HTTP_USER_AGENT") or USER_AGENT,
                         "Accept": "application/json"},
            )
            prepared = session.prepare_request(request)
            response = policy.send(requests.sessions.Session.send, session, prepared,
                                   timeout=(5, 15), allow_redirects=False)
            try:
                if response.status_code == 404:
                    raise ValueError("Recording was not found on MusicBrainz")
                if response.status_code != 200:
                    raise ApiDeferred(
                        f"MusicBrainz recording lookup returned HTTP {response.status_code}",
                        retry_at=time.time() + 60,
                    )
                value = response.json()
                if (valid_id(value.get("id")) != recording_id or not value.get("title")):
                    raise ValueError("MusicBrainz returned an invalid recording identity")
                native = str(value["title"])[:1000]
                english = preferred_english_name(value)
                credits = []
                for piece in value.get("artist-credit") or []:
                    if not isinstance(piece, dict):
                        continue
                    credit_artist = piece.get("artist") or {}
                    credits.append({
                        "id": valid_id(credit_artist.get("id")),
                        "name": str(piece.get("name") or credit_artist.get("name") or "")[:200],
                        "joinphrase": str(piece.get("joinphrase") or ""),
                    })
                return {"id": recording_id, "title": native,
                        "preferred_title": english if english != native else None,
                        "artist": artist_credit(value.get("artist-credit")),
                        "artist_credits": credits}
            finally:
                response.close()

    async def recording_names(self, recording_id):
        identity = valid_id(recording_id)
        if not identity:
            raise ValueError("Invalid MusicBrainz recording ID")
        result = await self._cached(
            ("recording_names", identity, 0),
            lambda: self.request_recording_names(identity))
        credits = result.pop("artist_credits", [])
        english = []
        has_alias = False
        # A lookup's embedded credits usually omit artist aliases, so resolve
        # the exact credited artist MBIDs separately, with the same limiter.
        for piece in credits[:4]:
            alias = None
            if piece["id"]:
                try:
                    artist = await self.artist(piece["id"])
                    preferred = preferred_english_name(artist, field="name")
                    if preferred != artist.get("name"):
                        alias = preferred
                except (ApiDeferred, ValueError, LookupError):
                    pass
            if alias:
                has_alias = True
            english.append((alias or piece["name"]) + piece["joinphrase"])
        preferred_artist = "".join(english)[:1000]
        result["preferred_artist"] = preferred_artist if has_alias else None
        return result

    async def artist(self, artist_id):
        identity = valid_id(artist_id)
        if not identity:
            raise ValueError("Invalid MusicBrainz artist ID")
        return await self._cached(("artist_lookup", identity, 0), lambda: self.request_artist(identity))

    async def search(self, entity="recording", title="", artist="", artist_id=None, page=1,
                     *, bypass_prefetch=False, background=False):
        if type(page) is not int or not 1 <= page <= 100:
            raise ValueError("Search page must be between 1 and 100")
        # Validate raw inputs before normalization so a long request cannot evade limits.
        query_for(entity, title.strip(), artist.strip(), artist_id)
        if self.prefetch is not None and not bypass_prefetch:
            cached = self.prefetch.cached_search(entity, title, artist, artist_id, page)
            if cached is not None:
                return cached
        title, artist = normalized_words(title), normalized_words(artist)
        variants = [("exact", title, artist)]
        cleaned = clean_search_text(title)
        if entity == "recording" and cleaned and cleaned != title:
            variants.append(("cleaned", cleaned, artist))
        if entity == "recording" and cleaned and artist and not artist_id:
            variants.append(("title_only", cleaned, ""))
        tried, seen = [], set()
        for strategy, actual_title, actual_artist in variants:
            query = query_for(entity, actual_title, actual_artist, artist_id)
            if query in seen:
                continue
            seen.add(query)
            # Always determine fallback from the first page. Pagination therefore
            # cannot silently drop an artist just because a later page is empty.
            key = (entity, query, 1)
            result = await self._cached(key, lambda q=query: self.request(entity, q, 1),
                                        interactive=not background)
            tried.append(strategy)
            if result.get("items") or result.get("total", 0) > 0:
                break
        if page != 1:
            result = await self._cached((entity, query, page), lambda: self.request(entity, query, page),
                                        interactive=not background)
        result["query_used"] = {"title": actual_title, "artist": actual_artist, "artist_id": artist_id}
        result["query_strategy"] = strategy
        result["fallbacks_tried"] = tried
        result["query_note"] = ("No results with the artist constraint; showing title-only results. Verify the artist."
                                if strategy == "title_only" else
                                "Video-only decorations were removed from the search, not from your metadata."
                                if strategy == "cleaned" else "")
        if self.prefetch is not None and not bypass_prefetch:
            self.prefetch.remember_search(entity, title, artist, artist_id, page, result)
        return result
