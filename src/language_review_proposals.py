"""Build field-scoped Language proposals from a snapshot of approved tags.

``review_row`` only reads the local MusicBrainz cache. ``build_proposals`` is
pure: the caller supplies the complete eligible library for each user, and the
result contains exact before/after tag lists for each affected file. Approval
of one artist never approves that recording's title or album at the same time.
"""
from __future__ import annotations

import json
from collections import defaultdict

from language_filter import meaningful_name_change
from language_jobs import _classify
from localized_names import artist_credit, preferred_english_name


ARTIST_FIELDS = ("ARTIST", "ALBUMARTIST", "ARTISTS", "ALBUMARTISTS")
ORIGINAL_FIELDS = {
    "TITLE": "ORIGINALTITLE", "ARTIST": "ORIGINALARTIST",
    "ARTISTS": "ORIGINALARTIST", "ALBUM": "ORIGINALALBUM",
    "ALBUMARTIST": "ORIGINALALBUMARTIST", "ALBUMARTISTS": "ORIGINALALBUMARTIST",
}


def _tags(tags):
    """Normalize keys, while keeping the complete, exact file tag values."""
    return {str(key).upper(): ([str(value)] if isinstance(value, str)
                              else [str(part) for part in value])
            for key, value in (tags or {}).items() if value is not None}


def _entity(con, kind, entity_id):
    if not entity_id:
        return None
    row = con.execute("SELECT data FROM entities WHERE kind=? AND id=?",
                      (kind, entity_id)).fetchone()
    try:
        value = json.loads(row["data"]) if row else None
        return value if isinstance(value, dict) else None
    except (ValueError, TypeError):
        return None


def _credit_model(con, credits):
    """Known artist names and their joinphrases, never guessed string splits."""
    if not isinstance(credits, list):
        return []
    model = []
    for credit in credits:
        if isinstance(credit, str):
            model.append({"literal": credit})
            continue
        if not isinstance(credit, dict):
            return []
        artist = credit.get("artist") or {}
        if not isinstance(artist, dict):
            return []
        name = str(credit.get("name") or artist.get("name") or "")
        if not name:
            return []
        cached = _entity(con, "artist", artist.get("id")) or {}
        try:
            english = preferred_english_name(cached, field="name")
        except (ValueError, TypeError, AttributeError):
            english = ""
        # Match the existing English-first credited-name policy. A different
        # legal/canonical name alone is not permission to replace a credit.
        target = english if english and english != cached.get("name") else name
        aliases = {name, target, str(artist.get("name") or ""),
                   str(cached.get("name") or "")}
        alias_rows = cached.get("aliases") or []
        if not isinstance(alias_rows, list):
            alias_rows = []
        aliases.update(str(alias.get("name") or "")
                       for alias in alias_rows
                       if isinstance(alias, dict))
        model.append({"name": name, "after": target,
                      "joinphrase": str(credit.get("joinphrase") or ""),
                      "aliases": sorted(aliases - {""})})
    return model


def _render(parts, *, replacement=None, preferred=False):
    text = []
    for part in parts:
        if "literal" in part:
            text.append(str(part["literal"]))
            continue
        name = str(part.get("name") or "")
        if replacement and name == replacement[0]:
            name = replacement[1]
        elif preferred:
            name = str(part.get("after") or name)
        text.extend((name, str(part.get("joinphrase") or "")))
    return "".join(text)


def _match_credit(value, model):
    """Return verified segments only if the existing value has one parsing.

    Known credited/native/alias names can be mixed in an already partly
    localized file. Separators must still match the MusicBrainz credit exactly.
    Ambiguous or unfamiliar formatting falls back to whole-value matching.
    """
    if not model:
        return None
    core = value.strip()
    solutions = []

    def visit(index, offset, parts):
        if len(solutions) > 1:
            return
        if index == len(model):
            if offset == len(core):
                solutions.append(parts)
            return
        part = model[index]
        if "literal" in part:
            literal = part["literal"]
            if core.startswith(literal, offset):
                visit(index + 1, offset + len(literal), parts + [{"literal": literal}])
            return
        joinphrase = part["joinphrase"]
        for name in part["aliases"]:
            fragment = name + joinphrase
            if core.startswith(fragment, offset):
                visit(index + 1, offset + len(fragment), parts + [{
                    "name": name, "after": part["after"], "joinphrase": joinphrase,
                }])

    visit(0, 0, [])
    if len(solutions) != 1:
        return None
    parts = solutions[0]
    prefix = value[:len(value) - len(value.lstrip())]
    suffix = value[len(value.rstrip()):]
    if prefix:
        parts.insert(0, {"literal": prefix})
    if suffix:
        parts.append({"literal": suffix})
    return parts if _render(parts) == value else None


def review_row(con, track, tags):
    """Prepare one builder row using approved tags and cached MB identities.

    Source-approved files without an MBID generate no suggestions themselves,
    but remain eligible for same-name propagation from another recording.
    ``artist_credits`` is private builder evidence: each entry pairs an exact
    file tag value with verified named segments and literal joinphrases.
    """
    track = dict(track)
    tags = _tags(tags)
    result = {"track": track, "tags": tags, "changes": {},
              "native": {}, "artist_credits": {}}
    if not track.get("mbid"):
        return result
    defaults = {"matched_title": None, "release_id": None, **track}
    result["changes"] = _classify(con, defaults, tags)
    recording = _entity(con, "recording", track["mbid"])
    release = _entity(con, "release", track.get("release_id"))
    if not recording:
        return result
    native = result["native"]
    if recording.get("title"):
        native["ORIGINALTITLE"] = [str(recording["title"]).strip()[:1000]]
    def native_credit(entity):
        try:
            return artist_credit(entity)
        except (ValueError, TypeError, AttributeError):
            return ""

    recording_credit = native_credit(recording)
    if recording_credit:
        native["ORIGINALARTIST"] = [recording_credit]
    if release:
        if release.get("title"):
            native["ORIGINALALBUM"] = [str(release["title"]).strip()[:1000]]
        release_credit = native_credit(release)
        if release_credit:
            native["ORIGINALALBUMARTIST"] = [release_credit]

    for fields, entity in ((("ARTIST", "ARTISTS"), recording),
                           (("ALBUMARTIST", "ALBUMARTISTS"), release)):
        model = _credit_model(con, (entity or {}).get("artist-credit"))
        if not model:
            continue
        for field in fields:
            evidence = []
            for value in tags.get(field, []):
                parts = _match_credit(value, model)
                if parts is None:
                    # Individual multivalue artist tags contain one artist,
                    # without the joined recording/album credit's separators.
                    matches = [part for part in model if "name" in part
                               and value in part["aliases"]]
                    targets = {part["after"] for part in matches}
                    if len(targets) == 1:
                        parts = [{"name": value, "after": next(iter(targets)),
                                  "joinphrase": ""}]
                if parts is not None:
                    evidence.append({"before": value, "parts": parts})
            if evidence:
                result["artist_credits"][field] = evidence
    return result


def _meaningful(field, before, after):
    return bool(after and before != after and meaningful_name_change({
        "display_diffs": [{"field": field, "before": before, "after": after}],
    }))


def _credits(row):
    """Discard unverified segment hints, including malformed caller input."""
    verified = {}
    for field, entries in row.get("artist_credits", {}).items():
        field = str(field).upper()
        if field not in ARTIST_FIELDS:
            continue
        for entry in entries:
            value, parts = entry.get("before"), entry.get("parts")
            if (isinstance(value, str) and isinstance(parts, list)
                    and all(isinstance(part, dict) for part in parts)
                    and value in row["tags"].get(field, [])
                    and _render(parts) == value):
                verified[field, value] = parts
    return verified


def _prepare_row(original):
    row = {**original, "track": dict(original["track"]),
           "tags": _tags(original.get("tags")),
           "native": _tags(original.get("native"))}
    row["credits"] = _credits(row)
    return row


def _member_for_change(row, *, kind, before, after):
    track, tags = row["track"], row["tags"]
    fields = {}
    field_names = ARTIST_FIELDS if kind == "artist" else (kind.upper(),)
    for field in field_names:
        old = tags.get(field, [])
        new = []
        for value in old:
            if value == before:
                new.append(after)
            elif kind == "artist" and (field, value) in row["credits"]:
                new.append(_render(row["credits"][field, value],
                                   replacement=(before, after)))
            else:
                new.append(value)
        if kind == "title" and not old and not before:
            new = [after]
        if old == new:
            continue
        fields[field] = {"before": old[:], "after": new}
        original_field = ORIGINAL_FIELDS[field]
        native = row["native"].get(original_field)
        previous = tags.get(original_field, [])
        if native and previous != native:
            fields[original_field] = {"before": previous[:], "after": native[:]}
    if not fields:
        return None
    return {"track_id": str(track["id"]),
            "asset_id": track.get("current_asset_id"),
            "mbid": track.get("mbid"),
            "release_id": track.get("release_id"),
            "fields": fields}


def member_for_change(row, *, kind, before, after):
    """Apply one fixed, already reviewed mapping to this row's current names.

    This pure helper does not establish that rebasing is authorized: the caller
    must prove that any differences from the approved snapshot were caused by
    other approved Language changes. It never substitutes a new cached target,
    and returns None when the intended name is no longer present. Verified
    credit segments only locate that exact name and preserve its collaborators.
    """
    if kind not in {"title", "artist", "album"}:
        raise ValueError("Invalid Language change kind")
    if not isinstance(before, str) or not isinstance(after, str):
        raise ValueError("Language change names must be strings")
    if not after or before == after or (not before and kind != "title"):
        return None
    return _member_for_change(_prepare_row(row), kind=kind, before=before, after=after)


def build_proposals(rows, *, conflicts=None):
    """Group reviewable changes and expand each exact name across its user.

    Input rows contain ``track``, exact list-valued ``tags`` and a ``changes``
    result from ``language_jobs._classify``. Optional ``native`` values contain
    canonical ORIGINAL* tags. ``review_row`` supplies these and verified artist
    credits. The caller decides which tracks are eligible before calling.

    The output is deterministic and has no IDs or persistence policy. Each
    proposal contains user_id/kind/before/after and members with track_id,
    asset_id, mbid, release_id and exact per-field before/after lists. Different
    targets for the same source name are omitted; optional ``conflicts`` is
    extended with these ambiguities so the caller can report them.
    """
    prepared = []
    name_index = defaultdict(set)
    targets = defaultdict(set)
    for original in rows:
        row = _prepare_row(original)
        track, tags = row["track"], row["tags"]
        user = str(track["user_id"])
        position = len(prepared)
        prepared.append(row)
        for field in ARTIST_FIELDS:
            for value in tags.get(field, []):
                if value:
                    name_index[user, "artist", value].add(position)
        for value in tags.get("ALBUM", []):
            if value:
                name_index[user, "album", value].add(position)
        for (field, _value), parts in row["credits"].items():
            for part in parts:
                before, after = part.get("name"), part.get("after")
                if not before:
                    continue
                name_index[user, "artist", before].add(position)
                if _meaningful("ARTIST", before, after):
                    targets[user, "artist", before, ""].add(after)

        for diff in (row.get("changes") or {}).get("display_diffs", []):
            field = str(diff.get("field") or "").upper()
            kind = ("artist" if field in ARTIST_FIELDS else
                    "title" if field == "TITLE" else
                    "album" if field == "ALBUM" else None)
            if kind is None:
                continue
            before, after = str(diff.get("before") or ""), str(diff.get("after") or "")
            values = tags.get(field, [])
            if values and values[0].strip() == before:
                before = values[0]
            if not _meaningful(field, before, after):
                continue
            if kind == "artist":
                parts = row["credits"].get((field, before))
                if parts and (len(values) > 1 or _render(parts, preferred=True).strip() == after):
                    # Separate approvals for each person, preserving every
                    # other credit's current spelling and the joinphrases.
                    continue
            if not before and kind != "title":
                # Missing names do not identify a shared artist or album.
                continue
            if kind == "title":
                key = (user, kind, before, str(track["id"]))
                name_index[key].add(position)
            else:
                key = (user, kind, before, "")
            targets[key].add(after)

    proposals = []
    for (user, kind, before, title_track), afters in sorted(targets.items()):
        if len(afters) != 1:
            if conflicts is not None:
                conflicts.append({"user_id": user, "kind": kind, "before": before,
                                  "after": sorted(afters)})
            continue
        after = next(iter(afters))
        positions = name_index[(user, kind, before, title_track) if kind == "title"
                               else (user, kind, before)]
        members = []
        for position in sorted(positions, key=lambda p: str(prepared[p]["track"]["id"])):
            member = _member_for_change(prepared[position], kind=kind,
                                        before=before, after=after)
            if member:
                members.append(member)
        if members:
            proposals.append({"user_id": user, "kind": kind, "before": before,
                              "after": after, "members": members})
    return proposals
