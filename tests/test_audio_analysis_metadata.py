import json
import math
import time
from threading import Event

import pytest

from audio_analysis_metadata import (AudioMetadata, MANAGED_TAGS, classify_metadata,
                                     make_tags)
from catalogue import Catalogue
from http_policy import (ApiDeferred, HttpPolicy, MUSICBRAINZ_BACKGROUND,
                         MUSICBRAINZ_INTERACTIVE, MusicBrainzPriority,
                         musicbrainz_priority)

REC = "11111111-1111-4111-8111-111111111111"
REL = "22222222-2222-4222-8222-222222222222"
GROUP = "33333333-3333-4333-8333-333333333333"
ARTIST = "44444444-4444-4444-8444-444444444444"
WRONG = "55555555-5555-4555-8555-555555555555"


def tagged(identity, *, genres=(), tags=(), **values):
    def entries(items):
        return [item if isinstance(item, dict) else {"name": item, "count": 1}
                for item in items]
    return {"id": identity, "genres": entries(genres), "tags": entries(tags), **values}


@pytest.mark.parametrize("tag,context,label", [
    ("anime", "anime", "Anime"), ("anison", "anime", "Anime"),
    ("video game music", "video-game", "Video Game Soundtrack"),
    ("video-game soundtrack", "video-game", "Video Game Soundtrack"),
    ("film score", "film", "Film Soundtrack"),
    ("original soundtrack", "soundtrack", "Soundtrack"),
])
def test_context_labels_are_added_to_filterable_genres(tag, context, label):
    result = classify_metadata(tagged(REC, genres=["j-pop"], tags=[tag]))
    assert result["genres"] == ["j-pop", label]
    assert result["contexts"] == [context]
    assert result["context_status"] == "identified"
    assert result["provenance"]["contexts"][0]["entity_id"] == REC


def test_unknown_does_not_mean_normal_or_guess_anime_from_japanese_music():
    result = classify_metadata(tagged(REC, genres=["j-pop"], tags=["japanese", "seen live"]))
    assert result["genres"] == ["j-pop"]
    assert result["contexts"] == []
    assert result["context_status"] == "unknown"


def test_only_positive_supported_genres_are_used_and_votes_are_ranked():
    result = classify_metadata(tagged(REC, genres=[
        {"name": "pop", "count": -3}, {"name": "rock", "count": 20},
        {"name": "ambient", "count": 1}, {"name": "alternative rock", "count": 10},
    ], tags=["seen live", "favorite", "female vocals", "anime evil"] ))
    assert result["genres"] == ["rock", "alternative rock"]
    assert result["contexts"] == []


def test_retracted_soundtrack_tags_are_not_context_evidence():
    result = classify_metadata(tagged(REC, tags=[{"name": "anime", "count": -1},
                                               {"name": "film score", "count": 0}]))
    assert result["contexts"] == []


def test_artist_soundtrack_credit_never_classifies_all_songs_as_soundtracks():
    result = classify_metadata(tagged(REC), artists=[
        tagged(ARTIST, genres=["electronic", "video game music", "film score"], tags=["anime"]),
    ])
    assert result["genres"] == ["electronic"]
    assert result["contexts"] == []
    assert result["provenance"]["genres"][0]["source"] == "musicbrainz-artist-fallback"


def test_recording_appearance_on_unassigned_soundtrack_is_ignored():
    result = classify_metadata(tagged(REC, genres=["rock"], releases=[
        tagged(WRONG, title="Original Game Soundtrack", tags=["video game music"]),
    ]), release=tagged(REL, title="Ordinary album"),
        release_group=tagged(GROUP, title="Ordinary album"))
    assert result["genres"] == ["rock"]
    assert result["contexts"] == []


def test_recording_styles_win_and_assigned_album_context_remains_searchable():
    result = classify_metadata(tagged(REC, genres=["jazz"]),
        release=tagged(REL, genres=["electronic"], title="DELTARUNE Chapter 2: Original Game Soundtrack"),
        release_group=tagged(GROUP, **{"secondary-types": ["Soundtrack"]}))
    assert result["genres"] == ["jazz", "Video Game Soundtrack"]
    assert result["contexts"] == ["video-game"]
    assert result["provenance"]["genres"][0]["entity_id"] == REC
    assert any(e["source"] == "musicbrainz-title-marker" for e in result["provenance"]["contexts"])


def test_generic_ost_and_imdb_do_not_mean_film_or_video_game():
    result = classify_metadata(tagged(REC), release_group=tagged(GROUP, title="The Game OST",
        relations=[{"target-type": "url", "type": "imdb", "url": {"resource": "https://imdb.com/title/tt123"}}]))
    assert result["contexts"] == ["soundtrack"]
    assert result["genres"] == ["Soundtrack"]


def test_instrumental_cinematic_or_soundtrack_prediction_is_not_origin_evidence():
    result = classify_metadata(tagged(REC), acoustic_genres=["soundtrack", "classical"])
    assert result["genres"] == ["classical"]
    assert result["contexts"] == []
    assert result["provenance"]["genres"][0]["source"] == "audio-model"


def test_compilation_styles_do_not_spill_to_every_recording():
    result = classify_metadata(tagged(REC), release=tagged(REL, genres=["pop"]),
        release_group=tagged(GROUP, genres=["rock"], **{"secondary-types": ["Compilation", "Soundtrack"]}),
        acoustic_genres=["jazz"])
    assert result["genres"] == ["jazz", "Soundtrack"]


def test_group_styles_precede_acoustic_and_artist_fallback():
    result = classify_metadata(tagged(REC), release_group=tagged(GROUP, genres=["ambient"]),
        acoustic_genres=["electronic"], artists=[tagged(ARTIST, genres=["rock"])])
    assert result["genres"] == ["ambient"]


def test_collaborating_artists_and_various_artists_cannot_invent_track_style():
    result = classify_metadata(tagged(REC), artists=[tagged(ARTIST, genres=["rock"]),
                                                      tagged(WRONG, genres=["jazz"])])
    assert result["genres"] == []
    result = classify_metadata(tagged(REC), artists=[tagged(
        "89ad4ac3-39f7-470e-963a-56509c546377", genres=["rock"])])
    assert result["genres"] == []


@pytest.fixture
def metadata(db):
    catalogue = Catalogue(db)
    catalogue.init()
    return AudioMetadata(catalogue)


def test_enrichment_uses_cached_results_and_only_assigned_album(metadata, monkeypatch):
    calls = []
    data = {
        "/recording/" + REC: tagged(REC, genres=["rock"], releases=[tagged(WRONG, tags=["anime"])],
                                   **{"artist-credit": [{"artist": {"id": ARTIST}}]}),
        "/release/" + REL: tagged(REL, **{"release-group": {"id": GROUP}}),
        "/release-group/" + GROUP: tagged(GROUP, tags=["video game music"]),
    }
    def request(endpoint, params):
        calls.append(endpoint)
        assert "genres" in params["inc"] and "tags" in params["inc"]
        assert "ratings" not in params["inc"]
        return data[endpoint]
    monkeypatch.setattr(metadata.catalogue, "request", request)
    track = {"mbid": REC, "release_id": REL}
    first = metadata.enrich(track)
    second = metadata.enrich(track)
    assert first == second
    assert first["genres"] == ["rock", "Video Game Soundtrack"]
    assert first["metadata_status"] == "complete"
    assert calls == list(data)
    assert all(WRONG not in value for value in calls)
    with metadata.catalogue.db() as con:
        assert con.execute("SELECT COUNT(*) FROM entities").fetchone()[0] >= 3


def test_existing_complete_catalogue_metadata_avoids_network(metadata, monkeypatch):
    with metadata.catalogue.db() as con:
        metadata.catalogue.ingest(con, "recording", tagged(REC, genres=["jazz"], **{"artist-credit": []}))
    monkeypatch.setattr(metadata.catalogue, "request", lambda *a: pytest.fail("must reuse catalogue"))
    result = metadata.enrich({"mbid": REC})
    assert result["genres"] == ["jazz"]
    assert result["metadata_status"] == "complete"


def test_requests_remain_background_even_inside_interactive_context(metadata, db, monkeypatch):
    def request(endpoint, params):
        assert HttpPolicy(db).musicbrainz_priority.value == MUSICBRAINZ_BACKGROUND
        return tagged(REC, genres=["jazz"], **{"artist-credit": []})
    monkeypatch.setattr(metadata.catalogue, "request", request)
    priority = MusicBrainzPriority(MUSICBRAINZ_INTERACTIVE)
    with musicbrainz_priority(priority):
        result = metadata.enrich({"mbid": REC})
        assert HttpPolicy(db).musicbrainz_priority is priority
    assert result["genres"] == ["jazz"]


def test_offline_pass_returns_local_style_and_defers_network_without_retries(metadata, monkeypatch):
    calls = []
    retry = time.time() + 200
    def request(endpoint, params):
        calls.append(endpoint)
        raise ApiDeferred("Provider is cooling down", retry_at=retry)
    monkeypatch.setattr(metadata.catalogue, "request", request)
    result = metadata.enrich({"mbid": REC, "release_id": REL}, acoustic_genres=["jazz"])
    assert result["genres"] == ["jazz"]
    assert result["contexts"] == []
    assert result["context_status"] == "unknown"
    assert result["metadata_status"] == "unavailable"
    assert len(result["metadata_errors"]) == 2
    assert all(e["retry_at"] >= retry for e in result["metadata_errors"])
    assert calls == ["/recording/" + REC]
    metadata.enrich({"mbid": REC}, acoustic_genres=["jazz"])
    assert calls == ["/recording/" + REC]


def test_stale_metadata_retained_during_network_failure_and_retractions_replaced(metadata, monkeypatch):
    metadata.init()
    old = tagged(REC, genres=["rock"], tags=["anime"], **{"artist-credit": []})
    metadata._save("recording", REC, old, time.time() - 100 * 86400)
    def unavailable(*args):
        raise ApiDeferred("Offline", retry_at=time.time() + 60)
    monkeypatch.setattr(metadata.catalogue, "request", unavailable)
    result = metadata.enrich({"mbid": REC})
    assert result["genres"] == ["rock", "Anime"]
    assert result["metadata_status"] == "partial"
    with metadata.catalogue.db() as con:
        con.execute("UPDATE audio_analysis_metadata_cache SET retry_at=0")
    monkeypatch.setattr(metadata.catalogue, "request", lambda *a: {"id": REC, "artist-credit": []})
    result = metadata.enrich({"mbid": REC}, acoustic_genres=["ambient"])
    assert result["genres"] == ["ambient"]
    assert result["contexts"] == []
    assert result["metadata_status"] == "complete"


def test_unknown_context_complete_is_distinct_from_provider_unavailable(metadata, monkeypatch):
    monkeypatch.setattr(metadata.catalogue, "request", lambda *a: tagged(REC, **{"artist-credit": []}))
    result = metadata.enrich({"mbid": REC})
    assert result["context_status"] == "unknown"
    assert result["metadata_status"] == "complete"
    assert result["metadata_errors"] == []


def test_wrong_returned_identity_cannot_pollute_cache(metadata, monkeypatch):
    monkeypatch.setattr(metadata.catalogue, "request", lambda *a: tagged(WRONG, genres=["rock"]))
    result = metadata.enrich({"mbid": REC})
    assert result["genres"] == []
    assert result["metadata_status"] == "unavailable"
    assert "wrong entity" in result["metadata_errors"][0]["message"]


def test_stopped_worker_does_not_start_network_request(metadata, monkeypatch):
    stop = Event()
    stop.set()
    monkeypatch.setattr(metadata.catalogue, "request", lambda *a: pytest.fail("stopped"))
    result = metadata.enrich({"mbid": REC}, stop=stop)
    assert result["metadata_status"] == "unavailable"


def test_shutdown_during_one_request_prevents_followup_requests(metadata, monkeypatch):
    stop, calls = Event(), []
    def request(endpoint, params):
        calls.append(endpoint)
        stop.set()
        return tagged(REC, genres=["jazz"], **{"artist-credit": []})
    monkeypatch.setattr(metadata.catalogue, "request", request)
    result = metadata.enrich({"mbid": REC, "release_id": REL}, stop=stop)
    assert calls == ["/recording/" + REC]
    assert result["genres"] == ["jazz"]
    assert result["metadata_status"] == "partial"


def test_fresh_response_clears_retracted_group_membership(metadata, monkeypatch):
    metadata.init()
    metadata._save("release", REL, tagged(REL, **{"release-group": {"id": GROUP}}),
                   time.time() - 100 * 86400)
    metadata._save("recording", REC, tagged(REC, **{"artist-credit": []}), time.time())
    calls = []
    def request(endpoint, params):
        calls.append(endpoint)
        return tagged(REL)
    monkeypatch.setattr(metadata.catalogue, "request", request)
    result = metadata.enrich({"mbid": REC, "release_id": REL})
    assert calls == ["/release/" + REL]
    assert result["contexts"] == []


def test_source_approved_audio_needs_no_musicbrainz_identity_or_network(metadata, monkeypatch):
    monkeypatch.setattr(metadata.catalogue, "request", lambda *a: pytest.fail("no recording identity"))
    result = metadata.enrich({"mbid": None, "metadata_source": "source",
                              "title": "Anime OST !!!"}, acoustic_genres=["electronic"])
    assert result["genres"] == ["electronic"]
    assert result["contexts"] == []
    assert result["metadata_status"] == "complete"
    assert result["metadata_errors"] == []
    assert result["metadata_lookup"] == "no-approved-recording"


def test_single_artist_style_fallback_is_cached_and_scoped(metadata, monkeypatch):
    calls = []
    def request(endpoint, params):
        calls.append(endpoint)
        return (tagged(REC, **{"artist-credit": [{"artist": {"id": ARTIST}}]})
                if endpoint.startswith("/recording/") else tagged(ARTIST, genres=["jazz", "soundtrack"]))
    monkeypatch.setattr(metadata.catalogue, "request", request)
    result = metadata.enrich({"mbid": REC})
    assert result["genres"] == ["jazz"]
    assert result["contexts"] == []
    assert calls == ["/recording/" + REC, "/artist/" + ARTIST]


def test_make_tags_preserves_standard_formats_without_rating_or_embeddings():
    analysis = {"bpm": 123.4567, "key": "C minor", "energy": 0.8, "danceability": 0,
                "instrumental": 1, "genres": ["j-pop", "Anime"], "moods": ["happy", "Happy"],
                "contexts": ["anime"], "rating": 5, "embeddings": [1, 2, 3],
                "provenance": {"genres": [{"source": "musicbrainz-recording"}]}}
    tags = make_tags(analysis)
    assert tags == {"BPM": ["123.457"], "INITIALKEY": ["Cm"], "ENERGY": ["0.8"],
                    "DANCEABILITY": ["0"], "INSTRUMENTALNESS": ["1"],
                    "GENRE": ["j-pop", "Anime"], "MOOD": ["happy"],
                    "SOUNDTRACK_CONTEXT": ["anime"], "INGESTOR_GENRE_SOURCE": ["musicbrainz-recording"]}
    assert set(tags) <= MANAGED_TAGS
    assert not any("RATING" in name or "EMBEDDING" in name for name in MANAGED_TAGS)
    analysis["provenance"] = {"metadata": analysis["provenance"]}
    assert make_tags(analysis) == tags


@pytest.mark.parametrize("key,expected", [("F# major", "F#"), ("Db minor", "Dbm"),
                                           ("G♭ minor", "Gbm"), ("Am", "Am"), ("C", "C")])
def test_musical_key_serialization(key, expected):
    assert make_tags({"key": key})["INITIALKEY"] == [expected]


@pytest.mark.parametrize("value", [None, "unknown", math.nan, math.inf, -0.01, 1.01, True])
def test_invalid_scores_are_omitted_instead_of_faked(value):
    assert make_tags({"energy": value, "danceability": value, "instrumental": value}) == {}


def test_unknown_bpm_key_and_unsafe_genre_text_are_omitted():
    assert make_tags({"bpm": 0, "key": "unknown", "genres": ["\nRATING=5", "x" * 101]}) == {}
    assert make_tags({"genres": "rock", "moods": {"happy": 0.9}}) == {}


def test_navidrome_custom_tag_config_is_valid_toml_and_uses_emitted_names():
    from pathlib import Path
    import tomllib
    configuration = tomllib.loads((Path(__file__).parents[1] / "docs" /
                                    "audio-analysis-navidrome.toml").read_text())
    for key in ("Energy", "Danceability", "Instrumentalness"):
        definition = configuration["Tags"][key]
        assert definition["Type"] == "float"
        assert definition["Album"] is False
        assert definition["Aliases"][0].upper() in MANAGED_TAGS
