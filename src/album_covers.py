"""Exact-edition covers. Gallery pins and missing artwork are never guessed."""
from __future__ import annotations

import io
import json
import time
import uuid

from artwork import Artwork, embedded
from common import utcnow


def preview_cover(store, release):
    from artwork_bulk import CoverSession, fetch_cover
    with CoverSession(store) as session:
        raw = Artwork(store).release_candidate({"release_id": release},
            lambda rid: fetch_cover(session, rid), preview=True)
    if raw:
        from artwork import decode
        image = decode(raw)
        image.thumbnail((220, 220))
        result = io.BytesIO()
        image.save(result, "JPEG", quality=86)
        return result.getvalue()


def plan_cover(service, track, path, payload, fetch):
    import requests
    from http_policy import ApiDeferred

    def retain(reason):
        return {"warnings": [reason], "unresolved": True}, None

    if track["release_id"] != payload["album_release"]:
        return retain("Album changed before artwork preparation")
    pref = service.preference(track)
    if pref and pref["mode"] == "manual":
        return {**pref, "warnings": ["Pinned artwork retained"]}, None
    existing = embedded(path)
    if existing and payload["album_art"] == "missing":
        return {**(pref or {"mode":"auto", "candidate_id":None, "framing":"original"}),
                "warnings": [], "retained": True}, None
    try:
        candidate = service.release_candidate(track, fetch)
        if not candidate:
            return retain("This edition has no verified cover. Existing artwork retained.")
        image = service.render(candidate)
    except ApiDeferred:
        raise
    except (ValueError, OSError, requests.RequestException) as exc:
        return retain(f"Could not load edition artwork. Existing artwork retained. {exc}")
    return {"mode": "auto", "candidate_id": candidate["id"], "framing": "original",
            "warnings": []}, None if existing == image else image


def apply_cached(store, track, staged, tags):
    """Fold a previewed cover into the album journal. Never wait for a provider here."""
    from artwork import write_front_cover
    from http_policy import ApiDeferred
    service = Artwork(store)
    release = tags["release_id"]
    # A worker download may already own the release lock. A cache-only lookup
    # returns immediately, leaving misses to the independent preparation queue.
    try:
        result, image = plan_cover(service, {**track, "release_id": release}, staged,
            {"album_art": tags["artwork_policy"], "album_release": release}, None)
    except ApiDeferred:
        return
    if result.get("unresolved"):
        return
    tags["cover_checked"] = True
    if result.get("retained") or result.get("mode") == "manual":
        return
    if image is not None:
        write_front_cover(staged, image)
    tags["previous_cover"] = service.preference(track)
    tags["applied_cover"] = result


def queue_cover(store, con, user, tid, release, policy, *, change_id=None):
    """Called under the same write lock as confirmation or album job completion."""
    track = con.execute("""SELECT * FROM tracks WHERE id=? AND user_id=? AND release_id=?
        AND operation_state='IDLE' AND health='AVAILABLE' AND current_asset_id IS NOT NULL""",
        (tid, user, release)).fetchone()
    if not track or policy not in ("auto", "missing"):
        return None
    if con.execute("""SELECT 1 FROM artwork_preferences
        WHERE track_id=? AND user_id=? AND mode='manual'""", (tid,user)).fetchone():
        return None
    if con.execute("SELECT 1 FROM album_track_locks WHERE track_id=? AND user_id=?",
                   (tid,user)).fetchone() or (store.path.parent/"staging"/tid/"apply-request.json").exists():
        return None
    payload = {"mode":"artwork", "repair_shared":True, "album_art":policy,
               "album_release":release, "album_change":change_id,
               "operation":uuid.uuid4().hex, "asset_id":track["current_asset_id"],
               "previous_state":"IDLE", "previous_kind":track["operation_kind"],
               "previous_error":track["operation_error"]}
    if not store.enqueue("track",tid,user,payload,con=con):
        return None
    job_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("""UPDATE tracks SET operation_state='QUEUED',operation_kind='ARTWORK',
                   operation_error=NULL,updated_at=? WHERE id=? AND user_id=?""",(utcnow(),tid,user))
    return job_id


COVER_PLAN = "album-covers-v1"


def eligible_covers(con, user):
    return {r["id"]: [r["release_id"], r["current_asset_id"], r["updated_at"]]
            for r in con.execute("""
        SELECT t.id,t.release_id,t.current_asset_id,t.updated_at FROM tracks t
        JOIN assets a ON a.id=t.current_asset_id AND a.state='CURRENT'
        LEFT JOIN artwork_preferences p ON t.id=p.track_id AND p.user_id=t.user_id
        LEFT JOIN album_track_locks l ON t.id=l.track_id AND l.user_id=t.user_id
        WHERE t.user_id=? AND t.release_id IS NOT NULL AND t.health='AVAILABLE'
          AND t.operation_state='IDLE' AND l.track_id IS NULL AND coalesce(p.mode,'')!='manual'
          AND NOT EXISTS (SELECT 1 FROM jobs j JOIN album_changes c ON c.id=j.target
                          WHERE j.kind='album' AND j.state IN ('RUNNING','PENDING') AND c.track_id=t.id)
        ORDER BY t.release_id
    """, (user,))}


def preview_library(store, user, policy):
    """Offer artwork checks for current assignments, never infer or move albums."""
    store.require_user(user)
    token = uuid.uuid4().hex
    with store.db() as con:
        entries = eligible_covers(con, user)
        con.execute("DELETE FROM album_previews WHERE release_id=? AND expires_at<?", (COVER_PLAN, time.time()))
        con.execute("INSERT INTO album_previews VALUES (?,?,?,?,?,?,NULL)",
            (token, user, COVER_PLAN, json.dumps([policy, entries]), utcnow(), time.time()+1200))
    return {"preview_token": token, "tracks": len(entries),
            "editions": len({r[0] for r in entries.values()})}


def apply_library(store, user, token):
    store.require_user(user)
    group = uuid.uuid4().hex
    queued = 0
    with store.db() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("""SELECT items FROM album_previews WHERE user_id=? AND release_id=?
            AND token=? AND consumed_at IS NULL AND expires_at>?""", (user, COVER_PLAN, token, time.time())).fetchone()
        if not row:
            raise ValueError("Artwork preview expired or already used. Review again.")
        policy, entries = json.loads(row[0])
        current = eligible_covers(con, user)
        for tid, expected in entries.items():
            if current.get(tid) != expected:
                continue
            job_id = queue_cover(store, con, user, tid, expected[0], policy)
            if job_id:
                con.execute("INSERT INTO album_steps VALUES (?,?,?,NULL,?,?,NULL)",
                            (user, group, tid, job_id, "Library artwork"))
                queued += 1
        con.execute("UPDATE album_previews SET consumed_at=?,items='[]' WHERE token=?", (utcnow(),token))
    return {"group_id": group, "queued": queued, "skipped": len(entries)-queued}


def follow_up(store, con, job):
    if json.loads(job["payload"]).get("mode") != "apply":
        return
    row = con.execute("""SELECT * FROM album_changes WHERE id=? AND user_id=? AND status='DONE'""",
                      (job["target"],job["user_id"])).fetchone()
    if not row:
        return
    tags = json.loads(row["release_tags"])
    if tags.get("cover_checked"):
        return
    policy = tags.get("artwork_policy")
    if policy in ("auto", "missing"):
        job_id = queue_cover(store,con,row["user_id"],row["track_id"],row["release_id"],
                             policy,change_id=row["id"])
        if job_id:
            con.execute("UPDATE album_steps SET job_id=? WHERE change_id=?", (job_id,row["id"]))


def link_undo(con, track, change_id, before, after):
    # Only the immediate child operation may extend an undo's file fingerprint.
    previous = con.execute("SELECT * FROM artwork_preferences WHERE user_id=? AND track_id=?",
                           (track["user_id"],track["id"])).fetchone()
    con.execute("""UPDATE album_changes SET after_sha=?,
        release_tags=json_set(release_tags,'$.previous_cover',json(?))
        WHERE user_id=? AND track_id=? AND id=? AND release_id=? AND after_sha=? AND status='DONE'""",
        (after, json.dumps(dict(previous) if previous else None), track["user_id"],track["id"],
         change_id,track["release_id"],before))


def restore_preference(con, track, change):
    tags = json.loads(change["release_tags"])
    if "previous_cover" not in tags:
        return
    if tags["previous_cover"]:
        Artwork.record(con,track,tags["previous_cover"])
    else:
        con.execute("DELETE FROM artwork_preferences WHERE user_id=? AND track_id=?",
                    (track["user_id"],track["id"]))
