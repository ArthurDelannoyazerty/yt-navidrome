"""Local audio editor regressions: exact cuts, safe undo and interrupted publication."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import uuid

import pytest
from fastapi.testclient import TestClient
from mutagen.flac import Picture
from mutagen.oggopus import OggOpus

from audio_editor import (backup_path, context, duration_ms, encode_cut, get_track,
                          packet_hash, queue, read_tags, revision, remap_lrc,
                          purge_track_files)
from audio_tags import loudness_values, write_loudness_tags
from artwork import Artwork
from common import sha256_file
from main import create_app
from pipeline import Pipeline
from runtime import DeferredOperation
from test_artwork import picture, packets
from test_catalogue_album import add_audio_track


def update_asset(db, tid, path):
    asset = db.current_asset(tid)
    stat = path.stat()
    db.update("assets", asset["id"], sha256=sha256_file(path), size_bytes=stat.st_size,
              mtime_ns=stat.st_mtime_ns)


@pytest.fixture
def editable_audio(db, environment):
    tid, path, _ = add_audio_track(db, environment, str(uuid.uuid4()))
    tags = read_tags(path)
    subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i",
                    "sine=frequency=450:sample_rate=48000:duration=5","-c:a","libopus",str(path)],check=True)
    audio = OggOpus(path)
    for k,v in tags.items():
        audio[k] = v
    cover = Picture()
    cover.type = 3; cover.mime = "image/png"; cover.data = picture()
    cover.width = cover.height = 600
    audio["metadata_block_picture"] = [base64.b64encode(cover.write()).decode("ascii")]
    audio["lyrics"] = ["[ar:Artist]\n[00:00.500]before\n[00:02.500]removed\n[00:04.500]after"]
    audio["lyrics-eng"] = ["Plain lyrics remain exactly the same"]
    audio["comment"] = ["Discovery Date: 2020-01-01\n\nSources:\nhttps://youtu.be/abcdefghijk"]
    audio["description"] = audio["comment"]
    audio["genre"] = ["Electronic"]
    audio["bpm"] = ["120"]
    audio["ingestor_audio_analysis"] = ["old"]
    audio["ingestor_audio_sha256"] = ["stale"]
    audio.save()
    write_loudness_tags(path, loudness_values(0, .5))
    update_asset(db, tid, path)
    return tid,path


def fake_worker(db, monkeypatch, *, interrupt=False):
    pipeline=Pipeline(db)
    calls=[]
    async def bridge(job, track, directory, mode, **kwargs):
        calls.append(mode)
        if mode=="audio_edit_loudness":
            write_loudness_tags(kwargs["path"],loudness_values(-1,.4))
            return {}
        assert mode=="artwork_refresh"
        if interrupt and calls.count("artwork_refresh")==1:
            raise RuntimeError("Injected interrupted Beets sync")
        return {"beets_id":123}
    async def forbidden(*args,**kwargs):
        pytest.fail("Audio editor must never download or identify music")
    monkeypatch.setattr(pipeline,"bridge",bridge)
    monkeypatch.setattr(pipeline.downloader,"download",forbidden)
    return pipeline,calls


def enqueue_cut(db,tid,start=2000,end=3000):
    return queue(db,tid,"admin",revision(get_track(db,tid,"admin")),start_ms=start,end_ms=end)


def run_queued(db,pipeline):
    job=db.claim()
    assert job and json.loads(job["payload"])["mode"]=="audio_edit"
    asyncio.run(pipeline.process_track(job))
    db.finish_job(job["id"])
    return db.operation_receipt(json.loads(job["payload"])["operation"])


@pytest.mark.parametrize("start,end",[(0,1000),(2000,3000),(4000,5000)])
def test_exact_intro_middle_and_outro_cuts(editable_audio,tmp_path,start,end):
    _,source=editable_audio
    destination=tmp_path/"cut.opus"
    asyncio.run(encode_cut(source,destination,start,end,5000,lambda *_:None))
    assert duration_ms(destination)==4000
    pcm=subprocess.check_output(["ffmpeg","-v","error","-i",str(destination),"-map","0:a:0","-f","s16le","-"])
    assert len(pcm)==4000*48*2
    assert duration_ms(source)==5000


def test_middle_cut_retains_right_audio_not_the_removed_clip(tmp_path):
    source=tmp_path/"segments.opus"; dest=tmp_path/"cut.opus"
    args=["ffmpeg","-v","error"]
    for freq in (200,400,800):
        args+=["-f","lavfi","-i",f"sine=frequency={freq}:sample_rate=48000:duration=1"]
    args+=["-filter_complex","[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]","-map","[out]","-c:a","libopus",str(source)]
    subprocess.run(args,check=True)
    asyncio.run(encode_cut(source,dest,1000,2000,3000,lambda *_:None))
    import array
    pcm=array.array("h",subprocess.check_output(["ffmpeg","-v","error","-i",str(dest),"-f","s16le","-"]))
    def frequency(offset):
        part=pcm[offset:offset+24000]
        return sum(a<=0<b for a,b in zip(part,part[1:]))*2
    assert frequency(12000)==pytest.approx(200,abs=5)
    assert frequency(60000)==pytest.approx(800,abs=5)


def test_cut_and_undo_preserve_artwork_and_identity_after_tag_update(db,editable_audio,monkeypatch):
    tid,path=editable_audio
    track=get_track(db,tid,"admin")
    old_tags=read_tags(path); original=path.read_bytes(); original_packets=packets(path)
    service=Artwork(db)
    candidate=service.cache(track,picture(),"upload","Manual cover")
    with db.db() as con:
        service.record(con,track,{"mode":"manual","candidate_id":candidate["id"],"framing":"original"})
        con.execute("""INSERT INTO audio_analysis_tracks(track_id,user_id,revision,source_sha,engine_version,state,updated_at)
            VALUES (?,?,?,?,'old','complete','2026-01-01')""",(tid,"admin","old",track["asset_sha"]))
    preference=service.preference(track)
    pipeline,calls=fake_worker(db,monkeypatch)
    enqueue_cut(db,tid)
    receipt=run_queued(db,pipeline)
    assert calls==["audio_edit_loudness","artwork_refresh"]
    assert receipt["finalized_at"] and receipt["result"]["duration_after_ms"]==4000
    assert duration_ms(path)==4000 and packets(path)!=original_packets
    assert backup_path(db,track,receipt["operation_id"]).read_bytes()==original
    after=read_tags(path)
    assert after["metadata_block_picture"]==old_tags["metadata_block_picture"]
    assert after["musicbrainz_trackid"]==old_tags["musicbrainz_trackid"]
    assert after["musicbrainz_albumid"]==old_tags["musicbrainz_albumid"]
    assert after["comment"]==old_tags["comment"] and after["description"]==old_tags["description"]
    assert after["genre"]==old_tags["genre"]
    assert after["lyrics-eng"]==old_tags["lyrics-eng"]
    assert after["lyrics"]==["[ar:Artist]\n[00:00.500]before\n[00:03.500]after"]
    assert "bpm" not in after and "ingestor_audio_analysis" not in after
    assert after["r128_track_gain"]==["-256"]
    assert service.preference(track)==preference
    assert not db.one("SELECT * FROM audio_analysis_tracks WHERE track_id=?",(tid,))
    current=get_track(db,tid,"admin")
    assert current["current_asset_id"]==track["current_asset_id"] and current["file_path"]==track["file_path"]
    assert current["mbid"]==track["mbid"] and current["release_id"]==track["release_id"]
    assert current["asset_sha"]==sha256_file(path) and current["beets_id"]==123
    assert current["operation_state"]=="IDLE"
    assert context(db,tid,"admin")["can_undo"]
    # A subsequent tag-only update must not make Undo overwrite new metadata.
    audio=OggOpus(path);audio["title"]=["New localized title"];audio.save()
    update_asset(db,tid,path)
    queue(db,tid,"admin",revision(get_track(db,tid,"admin")),undo=True)
    undone=run_queued(db,pipeline)
    assert undone["action"]=="AUDIO_EDIT_UNDO" and undone["result"]["undo_of"]==receipt["operation_id"]
    assert duration_ms(path)==5000 and packets(path)==original_packets
    restored=read_tags(path)
    assert restored["title"]==["New localized title"]
    assert restored["metadata_block_picture"]==old_tags["metadata_block_picture"]
    assert restored["lyrics"]==old_tags["lyrics"]
    assert not context(db,tid,"admin")["can_undo"]


def test_interrupted_publication_recovers_without_second_cut(db,editable_audio,monkeypatch):
    tid,path=editable_audio
    original=sha256_file(path)
    pipeline,calls=fake_worker(db,monkeypatch,interrupt=True)
    enqueue_cut(db,tid)
    job=db.claim()
    with pytest.raises(DeferredOperation,match="Finishing edited-audio publication"):
        asyncio.run(pipeline.process_track(job))
    assert duration_ms(path)==4000
    changed=sha256_file(path)
    assert changed!=original and db.current_asset(tid)["sha256"]==original
    assert db.one("SELECT stage FROM jobs WHERE id=?",(job["id"],))["stage"]=="applying"
    db.recover()
    retry=db.claim()
    assert retry["id"]==job["id"]
    asyncio.run(pipeline.process_track(retry))
    db.finish_job(retry["id"])
    assert duration_ms(path)==4000 and sha256_file(path)==changed
    assert db.current_asset(tid)["sha256"]==changed
    assert calls==["audio_edit_loudness","artwork_refresh","artwork_refresh"]


def test_stale_range_and_other_library_rejected_without_writing(db,editable_audio):
    tid,path=editable_audio
    token=revision(get_track(db,tid,"admin"))
    with pytest.raises(LookupError):
        queue(db,tid,"guest",token,start_ms=1000,end_ms=2000)
    with pytest.raises(ValueError,match="reopen"):
        queue(db,tid,"admin","0"*64,start_ms=1000,end_ms=2000)
    for start,end in [(0,5000),(3000,1000),(-1,1000),(1000,6000),(0.5,1000)]:
        with pytest.raises(ValueError):
            queue(db,tid,"admin",token,start_ms=start,end_ms=end)
    assert duration_ms(path)==5000
    enqueue_cut(db,tid)
    with pytest.raises(ValueError,match="busy"):
        queue(db,tid,"admin",token,start_ms=1000,end_ms=2000)


def test_waveform_preview_and_range_are_read_only_and_user_scoped(db,editable_audio):
    tid,path=editable_audio
    before=path.read_bytes(); mtime=path.stat().st_mtime_ns
    with TestClient(create_app(db,start_workers=False)) as client:
        listing=client.get("/api/audio-editor/tracks",params={"user_id":"admin","q":"Track"}).json()
        assert [x["id"] for x in listing["items"]]==[tid]
        base="/api/audio-editor/tracks/"+tid
        data=client.get(base,params={"user_id":"admin"}).json()
        assert data["editable"] and data["duration_ms"]==5000
        args={"user_id":"admin","revision":data["revision"]}
        wave=client.get(base+"/waveform",params=args)
        assert wave.status_code==200,wave.text
        values=base64.b64decode(wave.json()["peaks"])
        assert len(values)==1000 and wave.json()["period_ms"]==10
        assert any(values[i]<values[i+1] for i in range(0,len(values),2))
        preview=client.get(base+"/preview",params=args)
        assert preview.status_code==200
        cached=list((db.path.parent/"audio-editor"/"previews"/"admin"/tid).glob("*.opus"))
        assert len(cached)==1
        assert "metadata_block_picture" not in OggOpus(cached[0])
        assert packets(cached[0])==packets(path)
        range_response=client.get(base+"/preview",params=args,headers={"Range":"bytes=0-127"})
        assert range_response.status_code==206 and len(range_response.content)==128
        assert client.get(base+"/waveform",params={**args,"user_id":"guest"}).status_code==404
        assert client.post(base+"/cut",json={**args,"start_ms":1.5,"end_ms":1000}).status_code==422
    assert path.read_bytes()==before and path.stat().st_mtime_ns==mtime
    assert not db.rows("SELECT * FROM jobs WHERE state IN ('PENDING','RUNNING')")


def test_lrc_remap_and_unknown_timing():
    assert remap_lrc("[00:01.00][00:04.00]line",2000,3000)=="[00:01.000][00:03.000]line"
    assert remap_lrc("[00:02.00]removed",2000,3000) is None
    with pytest.raises(ValueError):
        remap_lrc("[00:01.00]<00:01.20>word",2000,3000)


def test_delete_removes_only_deleted_track_editor_backups(db,editable_audio,monkeypatch):
    tid,path=editable_audio
    pipeline,_=fake_worker(db,monkeypatch)
    enqueue_cut(db,tid)
    receipt=run_queued(db,pipeline)
    backup=backup_path(db,get_track(db,tid,"admin"),receipt["operation_id"])
    other=backup.parent.parent/"another-track"/"other.opus"
    other.parent.mkdir(parents=True);other.write_bytes(b"other")
    purge_track_files(db,"admin",tid)
    assert backup.is_file()
    db.delete_track(tid,"admin")
    purge_track_files(db,"admin",tid)
    assert not backup.exists() and other.read_bytes()==b"other"
