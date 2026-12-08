"""Bounded album pages and reusable, library-scoped family construction."""
from __future__ import annotations

import json
import uuid

from fastapi.testclient import TestClient

from album_clusters import AlbumClusters
from album_management import AlbumManager
from catalogue import Catalogue
from common import utcnow
from main import create_app


def seed_families(db, count=137, *, user="admin", extra_recordings=0):
    """Only metadata is needed: album browsing must never open audio files."""
    if user != "admin":
        db.add_user(user)
    catalogue = Catalogue(db)
    catalogue.init()
    manager = AlbumManager(db, catalogue)
    manager.init()
    clusters = AlbumClusters(manager)
    clusters.init()
    now = utcnow()
    families, tracks = [], []
    with db.db() as local, catalogue.db() as public:
        for index in range(count):
            gid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{user}/family/{index}"))
            rid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{user}/edition/{index}"))
            families.append(gid)
            title = f"Album {index:04}"
            catalogue.ingest(public, "release", {
                "id": rid, "title": title, "status": "Official",
                "release-group": {"id": gid, "title": title},
            })
            recording_rows = []
            for position in range(1, 3 if index < extra_recordings else 2):
                tid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{user}/track/{index}/{position}"))
                rec = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{user}/recording/{index}/{position}"))
                tracks.append(tid)
                local.execute("""INSERT INTO tracks(id,user_id,title,discovery_basis,
                    health,operation_state,mbid,file_path,created_at,updated_at)
                    VALUES (?, ?, ?, 'first_seen', 'AVAILABLE', 'IDLE', ?, ?, ?, ?)""",
                    (tid, user, f"Song {index:04}-{position}", rec, f"/library/{user}/{tid}.opus", now, now))
                asset = local.execute("""INSERT INTO assets(track_id,path,state,created_at)
                    VALUES (?,?,'CURRENT',?)""", (tid, f"/library/{user}/{tid}.opus", now)).lastrowid
                local.execute("UPDATE tracks SET current_asset_id=? WHERE id=?", (asset, tid))
                recording_rows.append({"position": position,
                    "recording": {"id": rec, "title": f"Song {index:04}-{position}"}})
            catalogue._store_release_tracks(public, {"id": rid,
                "media": [{"position": 1, "tracks": recording_rows}]})
    return clusters, families, tracks


class DeferredTasks:
    def add_task(self, *args, **kwargs):
        pass


def test_family_api_pages_bound_transfer_filter_globally_and_locate_deep_links(db):
    clusters, families, tracks = seed_families(db)
    _, guest_families, _ = seed_families(db, 2, user="guest")
    app = create_app(db, start_workers=False)
    with TestClient(app) as client:
        def page(**params):
            response = client.get("/api/albums/clusters", params={"user_id": "admin", **params})
            assert response.status_code == 200, response.text
            return response.json()

        first, second, last = page(), page(offset=60), page(offset=120)
        assert [len(row["clusters"]) for row in (first, second, last)] == [60, 60, 17]
        assert [row["offset"] for row in (first, second, last)] == [0, 60, 120]
        assert [row["has_more"] for row in (first, second, last)] == [True, True, False]
        assert [row["id"] for chunk in (first, second, last)
                for row in chunk["clusters"]] == families
        assert first["total_tracks"] == first["total_clusters"] == 137
        assert second["detail"]["id"] == families[60]
        assert page(offset=99999)["offset"] == 120
        focused = page(focus_id=families[129])
        assert focused["offset"] == 120
        assert focused["detail"]["id"] == families[129]
        assert families[129] in {row["id"] for row in focused["clusters"]}
        # Legacy track bookmarks still locate their family beyond page one.
        assert page(focus_id=tracks[129])["detail"]["id"] == families[129]
        filtered = page(q="Song 0129")
        assert filtered["total_clusters"] == 1
        assert filtered["clusters"][0]["id"] == families[129]
        assert filtered["offset"] == 0
        assert not page(q="no-such-recording")["clusters"]
        assert not page(q="no-such-recording")["has_more"]
        guest = page(user_id="guest")
        assert [row["id"] for row in guest["clusters"]] == guest_families
        assert client.get("/api/albums/clusters", params={"user_id": "admin", "limit": 201}).status_code == 422
        assert client.get("/api/albums/clusters", params={"user_id": "admin", "offset": -1}).status_code == 422


def test_paging_and_focused_details_reuse_prepared_groups_but_refresh_rebuilds(db, monkeypatch):
    clusters, families, tracks = seed_families(db, 7)
    original = clusters._group
    builds = []

    def counted(*args):
        builds.append(1)
        return original(*args)

    monkeypatch.setattr(clusters, "_group", counted)
    params = {"limit": 3, "use_cache": True, "background_tasks": DeferredTasks()}
    first = clusters.list("admin", **params)
    first["clusters"][0]["title"] = "Caller mutation"
    first["detail"]["tracks"][0]["display_title"] = "Caller mutation"
    timing = {}
    second = clusters.list("admin", offset=3, timing=timing, **params)
    focused = clusters.list("admin", focus_id=families[6], detail_only=True, **params)
    assert len(builds) == 1, "Changing pages/editions must not rebuild every family"
    assert timing["grouping"] == 0.0
    assert second["offset"] == 3
    assert focused["clusters"] == [] and focused["offset"] == 6
    assert focused["detail"]["id"] == families[6]
    assert clusters.list("admin", **params)["clusters"][0]["title"] == "Album 0000"
    assert clusters.list("admin", **params)["detail"]["tracks"][0]["display_title"] == "Song 0000-1"
    clusters.list("admin", force_refresh=True, **params)
    assert len(builds) == 2
    clusters.toggle_lock("admin", tracks[0], True)
    locked = clusters.list("admin", focus_id=families[0], **params)
    assert len(builds) == 3
    assert locked["detail"]["tracks"][0]["locked"] is True


def test_family_metadata_reads_omit_heavy_payloads_without_losing_aliases(db):
    clusters, families, tracks = seed_families(db, 1)
    with clusters.catalogue.db() as con:
        release = con.execute("SELECT id,data FROM entities WHERE kind='release'").fetchone()
        full = json.loads(release["data"])
        full.update(aliases=[{"name": "English edition", "locale": "en", "primary": True}],
                    media=[{"tracks": [{"irrelevant": "x" * 10000}]}],
                    relations=[{"unused": "y" * 10000}])
        con.execute("UPDATE entities SET data=? WHERE kind='release' AND id=?",
                    (json.dumps(full), release["id"]))
    metadata = clusters._catalogue_data(clusters._local_tracks("admin", True))
    slim = metadata[2][release["id"]]
    assert "media" not in slim and "relations" not in slim
    assert slim["aliases"][0]["name"] == "English edition"
    page = clusters.list("admin", limit=1, background_tasks=DeferredTasks())
    assert page["detail"]["releases"][0]["name"] == "English edition"
    assert page["detail"]["releases"][0]["matched_track_ids"] == tracks
