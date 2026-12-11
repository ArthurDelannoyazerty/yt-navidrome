"""Real beets/ffmpeg integration with fixture metadata and no remote traffic."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_config_keeps_native_match_thresholds():
    config = yaml.safe_load((ROOT / "beets.yaml").read_text())
    assert "match" not in config
    assert config["original_date"] is True
    assert config["languages"] == ["en"]
    assert config["lyrics"]["synced"] is True
    assert config["lyrics"]["sources"] == ["lrclib"]
    assert config["fetchart"]["sources"] == [{"coverart": "release"}]


@pytest.mark.parametrize("user", ["admin", "guest"])
def test_real_beets_adapter_and_raw_discovery_tags(environment, db, user, tmp_path):
    if not importlib.util.find_spec("beets"):
        if os.getenv("REQUIRE_BEETS") == "1":
            pytest.fail("CI must install the pinned beets and configured plugins")
        pytest.skip("beets is not installed in this execution environment")
    assert shutil.which("ffmpeg"), "ffmpeg is required for the integration smoke test"

    audio = tmp_path / f"fixture-{user}.opus"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "sine=frequency=440:duration=4", "-c:a", "libopus", str(audio),
        ],
        check=True,
    )

    script = r'''
import os, sys
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from mediafile import MediaFile
from mutagen.oggopus import OggOpus
from beets.autotag import AlbumInfo, TrackInfo, Distance, TrackMatch, Proposal
from beets.autotag.match import _recommendation
from beets.library import Item
from beets.util.lyrics import Lyrics
from beets_bridge import Bridge

user, path = sys.argv[1], Path(sys.argv[2])
b = Bridge(user)

def no_network(*args, **kwargs):
    raise AssertionError("Integration test unexpectedly attempted a network request")

with patch("requests.sessions.Session.send", no_network):
    fixture_track = TrackInfo(
        title="Fixture Song",
        artists=["Fixture Artist"],
        track_id="11111111-1111-4111-8111-111111111111",
        data_source="MusicBrainz",
        index=1,
        medium=1,
        medium_index=1,
    )
    fixture_album = AlbumInfo(
        tracks=[fixture_track],
        album="Real Artist Album",
        artists=["Fixture Artist"],
        album_id="22222222-2222-4222-8222-222222222222",
        year=2004,
        month=5,
        day=6,
        original_year=1999,
        original_month=3,
        original_day=4,
        data_source="MusicBrainz",
    )

    # Verify our web adapter preserves beets' own recommendation behavior.
    item = Item.from_path(str(path))
    for penalty in (0.01, 0.25):
        distance = Distance()
        distance.add("track_title", penalty)
        match = TrackMatch(distance, fixture_track, item)
        proposal = Proposal([match], _recommendation([match]))
        with patch("beets.autotag.tag_item", return_value=proposal), patch("beets.plugins.send"):
            identified = b.identify(path, "Fixture Artist - Fixture Song")
        assert identified["recommendation"] == proposal.recommendation.name
        assert identified["automatic"] == (proposal.recommendation.name == "strong")
        assert identified["choices"][0]["similarity"] == round((1 - penalty) * 100, 1)

    cover = path.with_suffix(".jpg")
    Image.new("RGB", (64, 64), (10, 20, 30)).save(cover)
    b.release_metadata = lambda *args, **kwargs: (
        fixture_album,
        fixture_track.merge_with_album(fixture_album),
    )
    # MusicBrainz canonical spellings are obtained separately from beets'
    # English-preferred display data. No network is used in this fixture.
    b.canonical_names = lambda recording, release=None: {
        "title": "原曲の題名", "artist": "原作家",
        "album": "元のアルバム" if release else "",
    }
    fetched = []
    def fetch_fixture(album, *args, **kwargs):
        assert album.mb_albumid == fixture_album.album_id
        assert album.mb_releasegroupid == ""
        fetched.append(album.mb_albumid)
        downloaded = cover.with_name("downloaded-" + cover.name)
        copyfile(cover, downloaded)
        return SimpleNamespace(path=os.fsencode(downloaded))
    b.plugins["fetchart"].art_for_album = fetch_fixture
    b.plugins["lyrics"].find_lyrics = lambda *args, **kwargs: Lyrics(
        "[00:00.000]This is a test song\n[00:02.000]These words have timing",
        "lrclib",
        "https://example.test/fixture",
        language="EN",
    )

    track = {
        "id": "fixture-" + user,
        "user_id": user,
        "title": "Fixture Artist - Fixture Song",
        "source_url": "https://example.test/track",
        "discovered_at": "2021-04-17T21:36:42Z",
    }
    b.store.execute("""INSERT INTO tracks(id,user_id,title,discovery_basis,created_at,updated_at)
        VALUES (?,?,?,'first_seen','2026-01-01','2026-01-01')""",
        (track["id"], user, track["title"]))
    selected = {
        "mbid": fixture_track.track_id,
        "tags": fixture_track.item_data,
    }
    # Album metadata now requires an explicitly approved edition; recording approval alone
    # deliberately leaves release-specific dates and album tags unresolved.
    result = b.finalize(track, path, selected, operation="test-operation",
                        overrides={"release_id": fixture_album.album_id})
    final = Path(result["file_path"])
    assert final.is_relative_to(Path(os.environ["NAVIDROME_LIB_DIR"]) / user)

    tags = MediaFile(str(final))
    raw = OggOpus(final)
    expected = "Discovery Date: 2021-04-17--21-36-42 UTC"
    assert tags.year == 1999 and tags.month == 3 and tags.day == 4
    assert tags.album == "Real Artist Album"
    assert raw["originaltitle"] == ["原曲の題名"]
    assert raw["originalartist"] == ["原作家"]
    assert raw["originalalbum"] == ["元のアルバム"]
    assert raw["ingestor_language_policy"] == ["english-first-v1"]
    assert tags.comments == expected
    assert raw["comment"] == [expected]
    assert raw["description"] == [expected]
    assert "[00:02.000]" in tags.lyrics
    assert tags.images, "Artwork was not embedded"
    from artwork import Artwork, embedded, RELEASE_COVER
    service = Artwork(b.store)
    art = service.owned(result["artwork"]["candidate_id"], track)
    assert art["source_type"] == RELEASE_COVER and art["release_id"] == fixture_album.album_id
    assert fetched == [fixture_album.album_id]
    assert not list(final.parent.glob("cover.*"))
    expected_cover = embedded(final)
    # Simulate the legacy collision: another album overwrote the common path.
    legacy_cover = final.parent / "cover.jpg"
    Image.new("RGB", (64, 64), (220, 10, 10)).save(legacy_cover)
    old_art = legacy_cover.read_bytes()
    album_row = b.find_existing(track).get_album()
    album_row.artpath = os.fsencode(legacy_cover)
    album_row.store(inherit=False)
    assert tags.r128_track_gain is not None
    assert not final.with_suffix(".lrc").exists()

    # Reapproving an existing recording must never let beets rename its
    # occupied permanent path to audio/<track-id>.1.opus. This was observed
    # in production after the move-only stable-path migration.
    track["beets_id"] = result["beets_id"]
    track["file_path"] = str(final)
    candidate = path.with_name("reapprove-" + user + ".opus")
    copyfile(final, candidate)
    replacement = b.finalize(track, candidate, selected,
                             operation="test-reapproval",
                             overrides={"release_id": fixture_album.album_id})
    assert replacement["file_path"] == str(final)
    assert final.exists() and not final.with_name(final.stem + ".1.opus").exists()
    assert Path(b.find_existing(track).path.decode()) == final
    assert embedded(final) == expected_cover
    assert fetched == [fixture_album.album_id], "The exact release cache must be reused"
    assert not b.find_existing(track).get_album().artpath
    assert legacy_cover.read_bytes() == old_art, "Do not delete an existing sidecar during approval"

    # A second unrelated release shares the audio directory but not its art.
    first_album, first_track, first_cover = fixture_album, fixture_track, cover
    fixture_track = TrackInfo(title="Other song", artists=["Other artist"],
        track_id="33333333-3333-4333-8333-333333333333",
        data_source="MusicBrainz", index=1, medium=1, medium_index=1)
    fixture_album = AlbumInfo(tracks=[fixture_track], album="Other release",
        artists=["Other artist"], album_id="44444444-4444-4444-8444-444444444444",
        data_source="MusicBrainz")
    cover = path.with_name("other-cover-" + user + ".jpg")
    Image.new("RGB", (64, 64), (10, 180, 90)).save(cover)
    other_track = {**track, "id": "other-" + user, "title": "Other song",
                   "beets_id": None, "file_path": None}
    b.store.execute("""INSERT INTO tracks(id,user_id,title,discovery_basis,created_at,updated_at)
        VALUES (?,?,?,'first_seen','2026-01-01','2026-01-01')""",
        (other_track["id"], user, other_track["title"]))
    other_input = path.with_name("other-audio-" + user + ".opus")
    copyfile(final, other_input)
    other_result = b.finalize(other_track, other_input,
        {"mbid": fixture_track.track_id, "tags": fixture_track.item_data},
        operation="other-approval", overrides={"release_id": fixture_album.album_id})
    other_path = Path(other_result["file_path"])
    assert other_path.parent == final.parent and other_path != final
    assert embedded(other_path) and embedded(other_path) != expected_cover
    assert embedded(final) == expected_cover
    assert fetched == [first_album.album_id, fixture_album.album_id]
    assert not b.find_existing(other_track).get_album().artpath
    assert legacy_cover.read_bytes() == old_art
    fixture_album, fixture_track, cover = first_album, first_track, first_cover

    # Library-wide language pass only touches a staged copy; no audio
    # download, identity reassignment, or random album selection.
    track["mbid"] = fixture_track.track_id
    track["release_id"] = fixture_album.album_id
    track["metadata_edited"] = 0
    b.plugins["musicbrainz"].track_for_id = lambda mbid: fixture_track
    localized_copy = path.with_name("language-" + user + ".opus")
    copyfile(final, localized_copy)
    localized = b.localize_existing(track, localized_copy)
    local_tags = OggOpus(localized_copy)
    assert localized["title"] == "Fixture Song"
    assert local_tags["originaltitle"] == ["原曲の題名"]
    assert local_tags["originalartist"] == ["原作家"]
    assert local_tags["originalalbum"] == ["元のアルバム"]
    assert local_tags["musicbrainz_trackid"] == [fixture_track.track_id]
    assert local_tags["musicbrainz_albumid"] == [fixture_album.album_id]
    assert final.exists() and localized_copy.exists()
    localized_copy.unlink()

    # A different or unregistered asset must not be allowed to overwrite an
    # occupied slot; it must fail instead of allocating a numbered path.
    invalid = {**track, "file_path": None}
    try:
        b.finalize(invalid, candidate, selected, operation="test-collision")
    except ValueError as error:
        assert "Stable audio destination is already occupied" in str(error)
    else:
        raise AssertionError("Unowned audio destination was overwritten")

    # Updating discovery history must preserve all music metadata and both raw tags.
    track["discovered_at"] = "2019-01-02T03:04:05Z"
    b.finalize(track, final, None, mode="comment")
    tags = MediaFile(str(final))
    raw = OggOpus(final)
    expected = "Discovery Date: 2019-01-02--03-04-05 UTC"
    assert tags.year == 1999 and tags.album == "Real Artist Album"
    assert tags.comments == expected
    assert raw["comment"] == [expected]
    assert raw["description"] == [expected]
    assert "[00:02.000]" in tags.lyrics

    audit = b.audit_many([track])
    assert audit[track["id"]]["found"] is True
    assert Path(audit[track["id"]]["path"]) == final

    removed = b.delete(track)
    assert removed["removed"] is True
    assert not final.exists()
    assert b.find_existing(track) is None

print("Real beets adapter integration passed")
'''
    env = os.environ | {"PYTHONPATH": str(ROOT / "src")}
    result = subprocess.run(
        [sys.executable, "-c", script, user, str(audio)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
