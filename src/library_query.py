"""Shared, literal search/filter clauses for local music."""

import re

MAX_LOCAL_QUERY = 2048


def source_identity(query: str):
    """Normalize a supported single-track URL/URI without contacting providers.

    Provider IDs are case-sensitive. Playlist context and share parameters
    are ignored by the same parser used for source import.
    """
    from providers import parse_source

    query = query.strip()
    if not query:
        return None
    if query.lower().startswith(("youtube.com/", "www.youtube.com/", "m.youtube.com/",
                                 "music.youtube.com/", "youtu.be/", "open.spotify.com/")):
        query = "https://" + query
    if not query.lower().startswith(("http://", "https://", "spotify:")):
        return None
    try:
        ref = parse_source(query)
    except ValueError:
        return None
    if ref.is_playlist:
        return None
    return ref.provider, ref.key.split(":", 1)[1]


def track_search_clause(query: str):
    """Return a parameterized predicate for the tracks alias t."""
    identity = source_identity(query)
    if identity:
        # All associations count, including disabled and historical URLs on
        # a manually merged track. Do not fuzzy-match case-sensitive IDs.
        return ("""EXISTS (SELECT 1 FROM track_origins so
                    WHERE so.track_id=t.id AND so.user_id=t.user_id
                    AND so.provider=? AND so.media_key=? COLLATE BINARY)""", list(identity))
    search = query.strip()
    escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    # Ordinary text must not match arbitrary fragments of video IDs or URLs
    # (e.g. a song named 00000). Only a complete raw provider ID can extend
    # title/channel matching to the source identity.
    origin_clause = "so.title LIKE ? ESCAPE '\\' OR COALESCE(so.channel,'') LIKE ? ESCAPE '\\'"
    params = [pattern] * 4
    provider = ("youtube" if re.fullmatch(r"[A-Za-z0-9_-]{11}", search)
                else "spotify" if re.fullmatch(r"[A-Za-z0-9]{22}", search)
                else None)
    if provider:
        origin_clause += " OR (so.provider=? AND so.media_key=? COLLATE BINARY)"
        params.extend((provider, search))
    return (
        "(t.title LIKE ? ESCAPE '\\' OR COALESCE(t.matched_title,'') LIKE ? ESCAPE '\\' "
        "OR EXISTS(SELECT 1 FROM track_origins so WHERE so.track_id=t.id AND so.user_id=t.user_id AND "
        "(" + origin_clause + ")))",
        params,
    )


def track_where(user: str, status: str = "ALL", query: str = ""):
    clauses, params = ["t.user_id=?"], [user]
    search = query.strip()
    if search:
        clause, values = track_search_clause(search)
        clauses.append(clause)
        params.extend(values)
    filters = {
        "AVAILABLE": "t.health='AVAILABLE'",
        "MISSING": "t.health='MISSING'",
        "UNAVAILABLE": "t.health='UNAVAILABLE'",
        "WORKING": "t.operation_state IN ('QUEUED','RUNNING','DEFERRED')",
        "QUEUED": "t.operation_state='QUEUED'",
        "RUNNING": "t.operation_state='RUNNING'",
        "DEFERRED": "t.operation_state='DEFERRED'",
        "NEEDS_APPROVAL": "t.operation_state='NEEDS_APPROVAL'",
        "FAILED": "t.operation_state='FAILED'",
        "STOPPED": "t.operation_state='STOPPED'",
        "ATTENTION": "(t.health='MISSING' OR t.operation_state IN ('FAILED','STOPPED'))",
        "UNMATCHED": "(t.mbid IS NULL OR t.mbid='')",
        "SOURCE_METADATA": "t.metadata_source='source'",
        "MANUAL_METADATA": "t.metadata_edited=1",
        "UNKNOWN_METADATA": "t.metadata_source='unknown'",
        "SOURCE_YOUTUBE": "EXISTS(SELECT 1 FROM track_origins o WHERE o.track_id=t.id AND o.provider='youtube' AND o.is_discovery=1)",
        "SOURCE_SPOTIFY": "EXISTS(SELECT 1 FROM track_origins o WHERE o.track_id=t.id AND o.provider='spotify' AND o.is_discovery=1)",
        "NEEDS_AUDIO": (
            "t.current_asset_id IS NULL AND EXISTS(SELECT 1 FROM track_origins o "
            "WHERE o.track_id=t.id AND o.provider='spotify') AND NOT EXISTS("
            "SELECT 1 FROM track_origins o WHERE o.track_id=t.id AND o.downloadable=1 AND o.download_enabled=1)"
        ),
        "INTEGRITY": "EXISTS(SELECT 1 FROM integrity_issues i WHERE i.track_id=t.id AND i.resolved_at IS NULL)",
    }
    if status != "ALL":
        if status not in filters:
            raise ValueError("Unknown track filter")
        clauses.append(filters[status])
    return " AND ".join(clauses), params
