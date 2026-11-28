"""Native local URL lookups use all stored origins and exact provider IDs."""
import uuid

import pytest
from fastapi.testclient import TestClient

from main import create_app
from test_reliability import active_track


def add_origin(db, track, provider, key, url, enabled=0):
    now = "2022-03-04T00:00:00Z"
    db.execute("""INSERT INTO track_origins(id,track_id,user_id,provider,media_key,url,title,
                first_seen_at,last_seen_at,download_enabled) VALUES (?,?,?,?,?,?,?,?,?,?)""",
               (str(uuid.uuid4()), track["id"], track["user_id"], provider, key, url,
                "Unrelated upload title", now, now, enabled))


@pytest.fixture
def linked(db, track, environment):
    current, _, _ = active_track(db, track, environment)
    db.update("tracks", current["id"], operation_state="IDLE", operation_kind=None)
    add_origin(db, current, "youtube", "AbC_def-G12",
               "https://www.youtube.com/watch?v=AbC_def-G12")
    add_origin(db, current, "spotify", "AbC1234567890123456789",
               "https://open.spotify.com/track/AbC1234567890123456789")
    return current


@pytest.mark.parametrize("query", [
    "https://www.youtube.com/watch?v=AbC_def-G12",
    "https://youtu.be/AbC_def-G12?si=shared",
    "https://music.youtube.com/watch?list=PLcontext&v=AbC_def-G12",
    "https://www.youtube.com/shorts/AbC_def-G12",
    "youtube.com/watch?v=AbC_def-G12&t=10",
    "https://www.youtube.com/watch?si=" + "a"*250 + "&v=AbC_def-G12",
    "https://open.spotify.com/intl-fr/track/AbC1234567890123456789?si=shared",
    "spotify:track:AbC1234567890123456789",
    "AbC_def-G12",
    "AbC1234567890123456789",
])
def test_url_search_shared_by_local_music_and_pickers(db, linked, query):
    track_id = linked["id"]
    with TestClient(create_app(db, start_workers=False)) as client:
        params = {"user_id": "admin", "q": query, "status": "ALL"}
        tracks = client.get("/api/tracks", params=params)
        assert tracks.status_code == 200, tracks.text
        assert [row["id"] for row in tracks.json()["tracks"]] == [track_id]
        review = client.get("/api/review/queue", params=params).json()
        assert review["ids"] == [track_id]
        assert any(o["media_key"] == "AbC_def-G12" for o in review["tracks"][0]["origins"])
        spotify = client.get("/api/spotify/candidates", params=params).json()
        assert [row["id"] for row in spotify["items"]] == [track_id]
        guest = client.get("/api/tracks", params={**params, "user_id": "guest"}).json()
        assert not guest["tracks"]


@pytest.mark.parametrize("query", [
    "https://youtu.be/abc_def-G12",  # Video IDs are case-sensitive.
    "https://youtu.be/AbCXdef-G12",  # Underscore must not be a wildcard.
    "https://youtu.be/unknown1234",
    "abc_def-G12",                 # Raw IDs are also case-sensitive.
    "def-G12",                     # Ordinary text does not match URL fragments.
    "%",                           # Preserve literal title search.
])
def test_url_search_does_not_return_unrelated_tracks(db, linked, query):
    assert db.dashboard_tracks("admin", 1, 50, query=query)["tracks"] == []


def test_album_and_catalogue_url_lookup_is_local_and_respects_scope(db, environment, monkeypatch):
    from album_clusters import AlbumClusters
    from album_workspace import AlbumWorkspace
    from test_catalogue_album import (
        ARTIST, RECORDING_1, RECORDING_2, RELEASE_A, add_audio_track, setup_catalogue,
    )

    catalogue, albums = setup_catalogue(db)
    first, _, _ = add_audio_track(db, environment, RECORDING_1)
    second, _, _ = add_audio_track(db, environment, RECORDING_2, user="guest")
    for user, identity in (("admin", first), ("guest", second)):
        add_origin(db, db.owned("tracks", identity, user), "youtube", "AbC_def-G12",
                   "https://www.youtube.com/watch?v=AbC_def-G12")
    def no_remote(*args, **kwargs):
        pytest.fail("A local source URL lookup must not query MusicBrainz")
    monkeypatch.setattr(catalogue, "request", no_remote)
    url = "https://youtu.be/AbC_def-G12?si=share"
    items = catalogue.search("recording", url, user_id="admin", remote=True)["items"]
    assert {row["id"] for row in items} == {RECORDING_1}
    items = catalogue.search("recording", url, user_id="guest")["items"]
    assert {row["id"] for row in items} == {RECORDING_2}
    assert RELEASE_A in {row["id"] for row in catalogue.search("release", url, user_id="admin")["items"]}
    assert ARTIST in {row["id"] for row in catalogue.search("artist", url, user_id="admin")["items"]}
    graph = catalogue.graph("admin", kinds=["recording"], query=url)
    assert {row["id"] for row in graph["nodes"]} == {"recording:" + RECORDING_1}
    workspace = AlbumWorkspace(albums)
    workspace.init()
    assert [row["id"] for row in workspace.tracks("admin", include_assigned=True, query=url)["items"]] == [first]
    clusters = AlbumClusters(albums)
    clusters.init()
    result = clusters.list("admin", include_assigned=True, query=url)
    assert result["clusters"]
    assert {row["id"] for row in result["detail"]["tracks"]} == {first}
    missing = "https://youtu.be/abc_def-G12"
    assert catalogue.search("recording", missing, user_id="admin")["items"] == []
    assert catalogue.graph("admin", kinds=["recording"], query=missing)["nodes"] == []
    assert clusters.list("admin", include_assigned=True, query=missing)["clusters"] == []
