"""Language approvals are exact, user-scoped name changes, not whole retags."""
import copy
import json
import sqlite3

import pytest

from language_review_proposals import build_proposals, member_for_change, review_row


def row(track_id, *, user="alice", tags=None, diffs=(), native=None, mbid="recording",
        credits=None):
    return {
        "track": {"id": track_id, "user_id": user, "current_asset_id": len(track_id),
                  "mbid": mbid, "release_id": "release" if mbid else None},
        "tags": tags or {}, "changes": {"display_diffs": list(diffs)},
        "native": native or {}, "artist_credits": credits or {},
    }


def diff(field, before, after):
    return {"field": field, "before": before, "after": after}


def member_fields(proposal):
    return {member["track_id"]: member["fields"] for member in proposal["members"]}


def test_artist_change_reaches_all_exact_names_and_keeps_other_fields():
    rows = [
        row("one", tags={"TITLE": ["原曲"], "ARTIST": ["植松伸夫"],
                         "ALBUM": ["作品集"], "ALBUMARTIST": ["植松伸夫"],
                         "MUSICBRAINZ_TRACKID": ["recording"], "BPM": ["120"]},
            diffs=[diff("TITLE", "原曲", "Original Song"),
                   diff("ARTIST", "植松伸夫", "Nobuo Uematsu"),
                   diff("ALBUM", "作品集", "Collection")],
            native={"ORIGINALTITLE": ["原曲"], "ORIGINALARTIST": ["植松伸夫"],
                    "ORIGINALALBUM": ["作品集"], "ORIGINALALBUMARTIST": ["植松伸夫"]}),
        row("two", tags={"ARTIST": ["Other"], "ALBUMARTIST": ["植松伸夫"],
                         "ALBUM": ["作品集"], "TITLE": ["Another Song"]}),
        row("source", mbid=None, tags={"ARTIST": ["植松伸夫"], "ALBUM": ["作品集"]}),
        row("substring", tags={"ARTIST": ["植松伸夫楽団"], "ALBUM": ["作品集 (Live)"]}),
        row("other-user", user="bob", tags={"ARTIST": ["植松伸夫"], "ALBUM": ["作品集"]}),
    ]
    snapshot = copy.deepcopy(rows)
    proposals = {proposal["kind"]: proposal for proposal in build_proposals(rows)}
    artist = member_fields(proposals["artist"])
    assert set(artist) == {"one", "two", "source"}
    assert set(artist["one"]) == {"ARTIST", "ALBUMARTIST", "ORIGINALARTIST", "ORIGINALALBUMARTIST"}
    assert artist["one"]["ARTIST"] == {"before": ["植松伸夫"], "after": ["Nobuo Uematsu"]}
    assert artist["source"] == {"ARTIST": {"before": ["植松伸夫"], "after": ["Nobuo Uematsu"]}}
    assert set(member_fields(proposals["album"])) == {"one", "two", "source"}
    assert set(member_fields(proposals["title"])) == {"one"}
    assert rows == snapshot


def test_titles_are_individual_even_when_names_and_recording_ids_match():
    rows = [row(name, tags={"TITLE": ["夢"]}, diffs=[diff("TITLE", "夢", "Dream")])
            for name in ("one", "two")]
    proposals = build_proposals(rows)
    assert len(proposals) == 2
    assert [proposal["members"][0]["track_id"] for proposal in proposals] == ["one", "two"]
    assert all(len(proposal["members"]) == 1 for proposal in proposals)


def test_artist_multivalue_fields_preserve_every_unrelated_value():
    rows = [row("one", tags={"ARTIST": ["Ann", "Anna", "B"],
                             "ARTISTS": ["B", "Ann", "Ann"],
                             "ALBUMARTIST": ["Ann"], "ALBUMARTISTS": ["Anna", "Ann"]},
                diffs=[diff("ARTIST", "Ann", "Anne")])]
    fields = build_proposals(rows)[0]["members"][0]["fields"]
    assert fields["ARTIST"]["after"] == ["Anne", "Anna", "B"]
    assert fields["ARTISTS"]["after"] == ["B", "Anne", "Anne"]
    assert fields["ALBUMARTIST"]["after"] == ["Anne"]
    assert fields["ALBUMARTISTS"]["after"] == ["Anna", "Anne"]


def test_verified_collaboration_renames_only_one_artist_and_keeps_joinphrase():
    credit = [{"name": "植松伸夫", "after": "Nobuo Uematsu", "joinphrase": " feat. "},
              {"name": "光田康典", "after": "Yasunori Mitsuda", "joinphrase": ""}]
    before = "植松伸夫 feat. 光田康典"
    rows = [row("one", tags={"ARTIST": [before], "TITLE": ["原曲"]},
                credits={"ARTIST": [{"before": before, "parts": credit}]},
                diffs=[diff("ARTIST", before, "Nobuo Uematsu feat. Yasunori Mitsuda")]),
            row("solo", tags={"ARTIST": ["植松伸夫"]}),
            row("unknown-credit", tags={"ARTIST": ["植松伸夫 & Someone else"]})]
    proposals = {proposal["before"]: proposal for proposal in build_proposals(rows)}
    assert set(proposals) == {"植松伸夫", "光田康典"}
    first = member_fields(proposals["植松伸夫"])
    assert set(first) == {"one", "solo"}
    assert first["one"] == {"ARTIST": {"before": [before], "after": ["Nobuo Uematsu feat. 光田康典"]}}
    second = member_fields(proposals["光田康典"])
    assert second["one"]["ARTIST"]["after"] == ["植松伸夫 feat. Yasunori Mitsuda"]


@pytest.mark.parametrize("field,kind", [("ARTIST", "artist"), ("ALBUM", "album")])
def test_conflicting_targets_are_reported_without_picking_a_winner(field, kind):
    rows = [row("one", tags={field: ["原名"]}, diffs=[diff(field, "原名", "First Name")]),
            row("two", tags={field: ["原名"]}, diffs=[diff(field, "原名", "Second Name")])]
    conflicts = []
    assert build_proposals(rows, conflicts=conflicts) == []
    assert conflicts == [{"user_id": "alice", "kind": kind, "before": "原名",
                          "after": ["First Name", "Second Name"]}]
    assert build_proposals(list(reversed(rows))) == []


def test_target_conflicts_do_not_cross_users_or_artist_album_namespaces():
    rows = [row("one", tags={"ARTIST": ["原名"], "ALBUM": ["原名"]},
                diffs=[diff("ARTIST", "原名", "Artist Name"), diff("ALBUM", "原名", "Album Name")]),
            row("two", user="bob", tags={"ARTIST": ["原名"]},
                diffs=[diff("ARTIST", "原名", "Another Artist")])]
    proposals = build_proposals(rows)
    assert len(proposals) == 3
    assert {(p["user_id"], p["kind"], p["after"]) for p in proposals} == {
        ("alice", "artist", "Artist Name"), ("alice", "album", "Album Name"),
        ("bob", "artist", "Another Artist"),
    }
    assert all(len(proposal["members"]) == 1 for proposal in proposals)


def test_native_tags_are_changed_only_with_the_corresponding_display_field():
    tags = {"TITLE": ["夢"], "ARTIST": ["作曲家"], "ALBUM": ["作品"],
            "ORIGINALTITLE": ["夢"], "ORIGINALALBUM": ["Previous Album"],
            "INGESTOR_LANGUAGE_POLICY": ["english-first-v1"]}
    rows = [row("one", tags=tags, diffs=[diff("ARTIST", "作曲家", "Composer")],
                native={"ORIGINALTITLE": ["Dream canonical"],
                        "ORIGINALARTIST": ["作曲家"], "ORIGINALALBUM": ["作品"]})]
    fields = build_proposals(rows)[0]["members"][0]["fields"]
    assert fields == {"ARTIST": {"before": ["作曲家"], "after": ["Composer"]},
                      "ORIGINALARTIST": {"before": [], "after": ["作曲家"]}}


def test_default_filter_omits_cosmetic_and_english_to_native_fallbacks():
    rows = [row("one", tags={"ARTIST": ["LORN"], "TITLE": ["The Sunlands"]},
                diffs=[diff("ARTIST", "LORN", "Lorn"),
                       diff("TITLE", "The Sunlands", "サンランド地方")]),
            row("two", tags={"ARTIST": ["A & B"]},
                diffs=[diff("ARTIST", "A & B", "B feat. A")])]
    assert build_proposals(rows) == []


def test_missing_names_do_not_group_unrelated_albums_or_artists():
    rows = [row("one", diffs=[diff("TITLE", "", "Song"),
                               diff("ARTIST", "", "Composer"),
                               diff("ALBUM", "", "Collection")]),
            row("two")]
    proposals = build_proposals(rows)
    assert len(proposals) == 1
    assert proposals[0]["kind"] == "title"
    assert member_fields(proposals[0]) == {"one": {"TITLE": {"before": [], "after": ["Song"]}}}


def test_lowercase_tag_keys_keep_exact_whitespace_and_proposals_are_stable():
    rows = [row("two", tags={"artist": [" 原名 "]}),
            row("one", tags={"artist": [" 原名 "]},
                diffs=[diff("ARTIST", "原名", "English Name")])]
    forward = build_proposals(rows)
    assert forward == build_proposals(list(reversed(rows)))
    assert forward[0]["before"] == " 原名 "
    assert all(member["fields"]["ARTIST"]["before"] == [" 原名 "]
               for member in forward[0]["members"])


@pytest.fixture
def cache():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE entities(kind TEXT, id TEXT, data TEXT);
        CREATE TABLE release_tracks(release_id TEXT, medium INTEGER,
          position INTEGER, recording_id TEXT, title TEXT);
    """)
    yield con
    con.close()


def put(con, kind, entity_id, value):
    con.execute("INSERT INTO entities VALUES (?,?,?)", (kind, entity_id, json.dumps(value)))


@pytest.fixture
def credit_cache(cache):
    put(cache, "artist", "artist-a", {"name": "植松伸夫", "aliases": [
        {"name": "Nobuo Uematsu", "locale": "en", "primary": True}]})
    put(cache, "artist", "artist-b", {"name": "光田康典", "aliases": [
        {"name": "Yasunori Mitsuda", "locale": "en"}]})
    credit = [{"name": "植松伸夫", "artist": {"id": "artist-a", "name": "植松伸夫"},
               "joinphrase": " & "},
              {"name": "光田康典", "artist": {"id": "artist-b", "name": "光田康典"}}]
    put(cache, "recording", "recording", {"title": "夢", "artist-credit": credit,
        "aliases": [{"name": "Dream", "locale": "en"}]})
    put(cache, "release", "release", {"title": "作品", "artist-credit": credit,
        "aliases": [{"name": "Collection", "locale": "en"}]})
    return cache


def test_cached_credit_aliases_create_separate_artist_proposals_and_native_tags(credit_cache):
    track = row("one")["track"]
    tags = {"TITLE": ["夢"], "ARTIST": ["植松伸夫 & 光田康典"],
            "ARTISTS": ["植松伸夫", "光田康典"], "ALBUM": ["作品"],
            "ALBUMARTIST": ["植松伸夫 & 光田康典"]}
    prepared = review_row(credit_cache, track, tags)
    proposals = build_proposals([prepared])
    assert len(proposals) == 4
    artist = next(p for p in proposals if p["kind"] == "artist" and p["before"] == "植松伸夫")
    fields = artist["members"][0]["fields"]
    assert fields["ARTIST"]["after"] == ["Nobuo Uematsu & 光田康典"]
    assert fields["ARTISTS"]["after"] == ["Nobuo Uematsu", "光田康典"]
    assert fields["ALBUMARTIST"]["after"] == ["Nobuo Uematsu & 光田康典"]
    assert fields["ORIGINALARTIST"]["after"] == ["植松伸夫 & 光田康典"]
    assert fields["ORIGINALALBUMARTIST"]["after"] == ["植松伸夫 & 光田康典"]
    assert "TITLE" not in fields and "ALBUM" not in fields


def test_rescan_rebases_second_collaborator_without_reapproving_the_first(credit_cache):
    track = row("one")["track"]
    tags = {"TITLE": ["Dream"], "ALBUM": ["Collection"],
            "ARTIST": ["植松伸夫 & 光田康典"], "ARTISTS": ["植松伸夫", "光田康典"]}
    initial = build_proposals([review_row(credit_cache, track, tags)])
    first = next(proposal for proposal in initial if proposal["before"] == "植松伸夫")
    for field, change in first["members"][0]["fields"].items():
        tags[field] = change["after"][:]
    updated = build_proposals([review_row(credit_cache, track, tags)])
    assert len(updated) == 1
    assert updated[0]["before"] == "光田康典"
    assert updated[0]["after"] == "Yasunori Mitsuda"
    fields = updated[0]["members"][0]["fields"]
    assert fields["ARTIST"] == {"before": ["Nobuo Uematsu & 光田康典"],
                                 "after": ["Nobuo Uematsu & Yasunori Mitsuda"]}
    assert "ORIGINALARTIST" not in fields


def test_multivalue_artist_is_not_replaced_by_a_joined_credit(credit_cache):
    track = row("one")["track"]
    tags = {"TITLE": ["Dream"], "ALBUM": ["Collection"],
            "ARTIST": ["植松伸夫", "光田康典"]}
    proposals = build_proposals([review_row(credit_cache, track, tags)])
    assert len(proposals) == 2
    first = next(proposal for proposal in proposals if proposal["before"] == "植松伸夫")
    assert first["after"] == "Nobuo Uematsu"
    assert first["members"][0]["fields"]["ARTIST"]["after"] == ["Nobuo Uematsu", "光田康典"]


def test_malformed_cached_credits_do_not_abort_the_library_scan(cache):
    put(cache, "recording", "recording", {"title": "Song", "artist-credit": [{"artist": "invalid"}]})
    prepared = review_row(cache, row("one")["track"], {"ARTIST": ["A"], "TITLE": ["Song"]})
    assert build_proposals([prepared]) == []


def test_source_approved_row_needs_no_cache_and_participates_in_group(cache):
    source = row("source", mbid=None, tags={"artist": ["作曲家"]})
    prepared = review_row(cache, source["track"], source["tags"])
    assert prepared["changes"] == {} and prepared["native"] == {}
    assert build_proposals([prepared]) == []
    known = row("known", tags={"ARTIST": ["作曲家"]},
                diffs=[diff("ARTIST", "作曲家", "Composer")])
    assert set(member_fields(build_proposals([prepared, known])[0])) == {"known", "source"}


def test_unverified_credit_segments_cannot_replace_substrings():
    rows = [row("one", tags={"ARTIST": ["Ann"], "TITLE": ["Ann"]},
                diffs=[diff("ARTIST", "Ann", "Anne")]),
            row("two", tags={"ARTIST": ["Anna & Bob"]},
                credits={"ARTIST": [{"before": "Anna & Bob", "parts": [
                    {"name": "Ann", "after": "Anne", "joinphrase": " & Bob"},
                ]}]})]
    proposals = build_proposals(rows)
    assert len(proposals) == 1
    assert member_fields(proposals[0]) == {"one": {"ARTIST": {"before": ["Ann"], "after": ["Anne"]}}}


def test_fixed_member_rebases_after_another_artist_without_changing_approved_target(credit_cache):
    track = row("one")["track"]
    # Artist A is already applied. B's cache now suggests a different name,
    # which must not replace the target that the user previously approved.
    credit_cache.execute("UPDATE entities SET data=? WHERE kind='artist' AND id='artist-b'", (
        json.dumps({"name": "光田康典", "aliases": [{"name": "Different Cached Name", "locale": "en"}]}),
    ))
    tags = {"ARTIST": ["Nobuo Uematsu & 光田康典"],
            "ARTISTS": ["Nobuo Uematsu", "光田康典"],
            "TITLE": ["Unchanged"], "ALBUM": ["Unchanged"],
            "ORIGINALARTIST": ["植松伸夫 & 光田康典"]}
    prepared = review_row(credit_cache, track, tags)
    member = member_for_change(prepared, kind="artist", before="光田康典", after="Yasunori Mitsuda")
    assert member["fields"] == {
        "ARTIST": {"before": ["Nobuo Uematsu & 光田康典"],
                   "after": ["Nobuo Uematsu & Yasunori Mitsuda"]},
        "ARTISTS": {"before": ["Nobuo Uematsu", "光田康典"],
                    "after": ["Nobuo Uematsu", "Yasunori Mitsuda"]},
    }


def test_fixed_member_accepts_source_only_exact_matches_without_metadata(cache):
    source = row("source", mbid=None, tags={"ARTIST": ["作曲家"],
                                           "ALBUMARTIST": ["作曲家"], "TITLE": ["Original Title"]})
    prepared = review_row(cache, source["track"], source["tags"])
    member = member_for_change(prepared, kind="artist", before="作曲家", after="Composer")
    assert member["mbid"] is None and member["release_id"] is None
    assert member["fields"] == {
        "ARTIST": {"before": ["作曲家"], "after": ["Composer"]},
        "ALBUMARTIST": {"before": ["作曲家"], "after": ["Composer"]},
    }


@pytest.mark.parametrize("kind,field", [("artist", "ARTIST"), ("album", "ALBUM"), ("title", "TITLE")])
def test_fixed_member_returns_none_when_intended_source_is_absent(kind, field):
    prepared = row("one", tags={field: ["Anna"]},
                   diffs=[diff(field, "Anna", "Another Cached Target")])
    assert member_for_change(prepared, kind=kind, before="Ann", after="Anne") is None
