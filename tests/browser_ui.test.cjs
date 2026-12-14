"use strict";
const {TABS, HELP_TOPICS, helpPaths} = require("./navigation_contract.cjs");
// Run the real, dependency-free UI in the Chrome shipped on GitHub's runner.
// API fixtures keep layout and interaction regressions independent of providers.
const test = require("node:test");
const assert = require("node:assert/strict");
const {createServer} = require("node:http");
const {readFileSync, existsSync, mkdtempSync, rmSync, mkdirSync, writeFileSync} = require("node:fs");
const {join, resolve, basename} = require("node:path");
const {tmpdir} = require("node:os");
const {spawn, spawnSync} = require("node:child_process");
const {setTimeout: delay} = require("node:timers/promises");

const root = resolve(__dirname, "..");
const staticRoot = join(root, "src", "static");

function chromeBinary() {
  for (const candidate of [process.env.CHROME_PATH, "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser"]) {
    if (candidate && existsSync(candidate)) return candidate;
  }
  for (const name of ["google-chrome", "chromium"]) {
    const found = spawnSync("which", [name], {encoding: "utf8"});
    if (found.status === 0) return found.stdout.trim();
  }
  return null;
}

async function browser(t) {
  const binary = chromeBinary();
  if (!binary) {
    if (process.env.REQUIRE_BROWSER === "1") throw new Error("Chrome is required for browser regression tests");
    t.skip("No local Chrome installed; CI requires the real-browser checks");
    return null;
  }
  const profile = mkdtempSync(join(tmpdir(), "music-browser-"));
  const child = spawn(binary, ["--headless=new", "--no-sandbox", "--disable-gpu",
    "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
    "--remote-debugging-port=0", "--user-data-dir=" + profile, "about:blank"],
  {stdio: ["ignore", "ignore", "pipe"], detached: process.platform !== "win32"});
  t.after(() => {
    // Chrome forks subprocesses that can keep stderr open after its parent exits.
    // Close the entire process group so a failed assertion cannot strand CI.
    try {
      if (process.platform !== "win32") process.kill(-child.pid, "SIGKILL");
      else child.kill("SIGKILL");
    } catch (error) {
      if (error.code !== "ESRCH") throw error;
    }
    child.stderr.destroy();
    child.unref();
    rmSync(profile, {recursive: true, force: true, maxRetries: 5, retryDelay: 100});
  });
  const address = await new Promise((done, reject) => {
    let output = "";
    const timer = setTimeout(() => reject(new Error("Chrome did not expose DevTools: " + output)), 30000);
    child.stderr.on("data", chunk => {
      output += chunk;
      const match = output.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (match) { clearTimeout(timer); done(new URL(match[1])); }
    });
    child.once("error", error => { clearTimeout(timer); reject(error); });
    child.once("exit", code => { clearTimeout(timer); reject(new Error("Chrome exited " + code + ": " + output)); });
  });
  const target = await fetch("http://" + address.host + "/json/new?about:blank", {method: "PUT"}).then(r => r.json());
  const socket = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((done, reject) => {
    socket.addEventListener("open", done, {once: true});
    socket.addEventListener("error", reject, {once: true});
  });
  t.after(() => socket.close());
  let sequence = 0;
  const pending = new Map();
  const errors = [];
  const send = (method, params = {}) => new Promise((done, reject) => {
    const id = ++sequence;
    const timeout = setTimeout(() => { pending.delete(id); reject(new Error("CDP timeout: " + method)); }, 10000);
    pending.set(id, {done, reject, timeout});
    socket.send(JSON.stringify({id, method, params}));
  });
  socket.addEventListener("message", event => {
    const message = JSON.parse(event.data);
    if (message.id) {
      const request = pending.get(message.id);
      if (!request) return;
      pending.delete(message.id); clearTimeout(request.timeout);
      if (message.error) request.reject(new Error(message.error.message));
      else request.done(message.result);
    } else if (message.method === "Runtime.exceptionThrown") {
      errors.push(message.params.exceptionDetails.exception?.description || message.params.exceptionDetails.text);
    } else if (message.method === "Page.javascriptDialogOpening") {
      send("Page.handleJavaScriptDialog", {accept: true}).catch(error => errors.push(error.message));
    }
  });
  await send("Page.enable");
  await send("Runtime.enable");
  const evaluate = async expression => {
    const result = await send("Runtime.evaluate", {expression, returnByValue: true, awaitPromise: true, userGesture: true});
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
    return result.result.value;
  };
  const until = async (expression, description = expression) => {
    const deadline = Date.now() + 8000;
    do {
      if (await evaluate(expression)) return;
      await delay(50);
    } while (Date.now() < deadline);
    throw new Error("Timed out: " + description + "\nBrowser errors: " + errors.join("\n") + "\nPage: " + await evaluate("location.href + ' ' + document.body?.innerText.slice(0,1000)"));
  };
  const screenshot = async name => {
    mkdirSync(join(root, "validation"), {recursive: true});
    const result = await send("Page.captureScreenshot", {format: "png", captureBeyondViewport: false});
    writeFileSync(join(root, "validation", name + ".png"), Buffer.from(result.data, "base64"));
  };
  return {send, evaluate, until, errors, screenshot};
}

function fixtures() {
  const origin = {id: "origin-1", provider: "youtube", media_key: "abcdefghijk",
    url: "https://www.youtube.com/watch?v=abcdefghijk", title: "誓いの旋律",
    channel: "Kenichiro Suehiro - Topic", downloadable: 1, download_enabled: 1};
  const track = {id: "track-1", user_id: "admin", title: "誓いの旋律", matched_title: null,
    operation_state: "NEEDS_APPROVAL", operation_kind: "INGEST", health: "AVAILABLE",
    current_origin_id: origin.id, current_asset_id: 1, mbid: null, file_path: "/library/admin/song.opus",
    temporary_candidate_sha256: "temporary", issue_count: 0, origins: [origin],
    approval_token: "a".repeat(64), playlists: [{title: "Music Anime", added_at: "2021-04-17T21:36:42Z"}],
    choices: [{kind: "candidate", title: "誓いの旋律", artist: "末廣健一郎", album: "Original Soundtrack",
      mbid: "11111111-1111-4111-8111-111111111111", similarity: 85.7, match_score: 85.7,
      evidence: {candidate_duration_seconds: 200, duration_delta_seconds: 0.3, source_version_clues: [], version_clues: []}},
    {kind: "source", title: "誓いの旋律", artist: "Kenichiro Suehiro", similarity: 0}]};
  const event = id => ({id, at: "2026-11-05T14:00:00Z", level: "INFO", target: "track-1",
    message: "Fixture event " + id + " — downloaded music remains available while metadata is reviewed."});
  return {tracks: [track], events: Array.from({length: 240}, (_, n) => event(n + 1)), event,
    writes: [], disabled: [], ignored: [{id: "ignored-1", title: "Ignored song", mbid: null,
      origins: [{provider: "youtube", media_key: "lmnopqrstuv", url: "https://youtu.be/lmnopqrstuv", title: "Ignored song"}]}]};
}

async function fixtureServer(t, data) {
  const server = createServer(async (request, response) => {
    try {
      const url = new URL(request.url, "http://localhost");
      response.setHeader("Cache-Control", "no-store");
      if (data.strictCsp) response.setHeader("Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'self'");
      if (url.pathname === "/" || url.pathname.startsWith("/libraries/") ||
          url.pathname.startsWith("/static/")) {
        const file = url.pathname === "/" || url.pathname.startsWith("/libraries/")
          ? "index.html" : basename(url.pathname);
        const content = readFileSync(join(staticRoot, file));
        response.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript" : file.endsWith(".css") ? "text/css" : "text/html");
        response.end(file === "index.html" ? content.toString().replaceAll("__STATIC_VERSION__", "browser-test") : content);
        return;
      }
      response.setHeader("Content-Type", "application/json");
      (data.reads ||= []).push(url.pathname + url.search);
      let result;
      if (request.method !== "GET") {
        let body = "";
        for await (const chunk of request) body += chunk;
        const payload = body ? JSON.parse(body) : null;
        data.writes.push({path: url.pathname, method: request.method, body: payload});
        result = {message: "Change queued", queued: 1, skipped: 0, results: []};
        if (url.pathname === "/api/musicbrainz/approval-prefetch-clean") {
          result = {remove_entries:42,remove_queued:18,reclaim_bytes:81920,
            keep_entries:78,keep_queued:1782};
          data.prefetchStatus = {background:true,waiting_tracks:624,cached:78,
            cache_entries:78,completed:78,queued:1782,total:1860,
            deferred:77,due:1705,running:0,cache_bytes:1048576-81920,
            catalogue_db_bytes:8388608,cooldown_seconds:0};
        }
        if (url.pathname === "/api/catalogue/recommendations")
          result = {candidates: data.albumCandidates || [], recording_count: 4,
            track_count: 4, missing_cache: []};
        if (url.pathname === "/api/albums/compare") {
          const local = data.albumTracks || [];
          result = {
            releases: (payload.release_ids || []).map(id => (data.albumEditions || []).find(r=>r.id===id)),
            additional_assigned_matches: payload.include_assigned
              ? local.filter(t=>t.current_release_id && !payload.selected_track_ids.includes(t.id)) : []
          };
        }
        if (url.pathname === "/api/albums/plan-preview") {
          const plans = payload.decisions.map(d => {
            const track = (data.albumTracks || []).find(t=>t.id===d.track_id);
            const target = (data.albumEditions || []).find(r=>r.id===d.release_id);
            const oldRecording=track.mbid||track.recording_id;
            const targetRecording=d.target_recording_id||oldRecording;
            const status = d.action==="not_found" ? "MARK_NOT_FOUND" :
              d.release_id===track.current_release_id && targetRecording===oldRecording
                ? "UNCHANGED" : "COMPATIBLE";
            return {...d, title:track.title||track.display_title,
              recording_id:oldRecording,target_recording_id:targetRecording,
              old_release_id:track.current_release_id,
              target_album:target?.name||"No Album Found",status};
          });
          result = {preview_token:"plan-test-token",items:plans,
            can_apply:plans.filter(x=>x.status==="COMPATIBLE").length,
            can_mark:plans.filter(x=>x.status==="MARK_NOT_FOUND").length};
        }
        if (url.pathname === "/api/albums/plan-apply") {
          const plans = data.writes.filter(x=>x.path==="/api/albums/plan-preview").at(-1)?.body?.decisions || [];
          for (const plan of plans) {
            const track = (data.albumTracks || []).find(t=>t.id===plan.track_id);
            if (plan.action==="release")track.current_release_id=plan.release_id;
            if (plan.action==="not_found")track.not_found=true;
          }
          result = {group_id:"batch-test",queued:plans.filter(x=>x.action==="release").length,
            marked_not_found:plans.filter(x=>x.action==="not_found").length,skipped:0};
        }
        if (url.pathname === "/api/catalogue/preference") {
          data.albumPreferences = (data.albumPreferences || []).filter(p=>p.source_id!==payload.source_id);
          if(!payload.clear)data.albumPreferences.push({
            user_id:payload.user_id,source_id:payload.source_id,
            release_id:payload.release_id,auto_apply:payload.enabled
          });
          result={source_id:payload.source_id,auto_apply:payload.enabled,removed:payload.clear};
        }
        if (url.pathname === "/api/albums/lock") {
          (data.lockStates ||= {})[payload.track_id]=payload.locked;
          const t=data.tracks.find(t=>t.id===payload.track_id);
          if(t)t.album_locked=payload.locked?1:0;
          result={track_id:payload.track_id,locked:payload.locked};
        }
        if (url.pathname === "/api/albums/not-found/clear") {
          const track=(data.albumTracks||[]).find(t=>t.id===payload.track_id);
          if(track)track.not_found=false;
          result={cleared:true};
        }
        if (url.pathname === "/api/musicbrainz/approval-prefetch-retry") {
          data.failedJobs = (data.failedJobs || []).filter(item => item.job_id !== payload.job_id);
          if (data.prefetchStatus) {
            data.prefetchStatus.failed = data.failedJobs.length;
            data.prefetchStatus.queued += 1;
            data.prefetchStatus.due += 1;
            data.prefetchStatus.tail_queued = (data.prefetchStatus.tail_queued || 0) + 1;
          }
          result = {requeued: true, attempts_remaining: 3};
        }
        const parts = url.pathname.split("/");
        const current = data.tracks.find(track => track.id === parts[3]);
        if (url.pathname === "/api/audio-editor/tracks/edit-1/cut") {
          data.editorTrack = {...data.editorTrack,revision:"b".repeat(64),duration_ms:90000,can_undo:true};
          result = {message:"Audio cut queued"};
        }
        if (url.pathname === "/api/audio-analysis/retry") {
          for (const item of data.analysisResults || [])
            if (["failed", "blocked"].includes(item.status) && (!payload.track_id || payload.track_id === item.track_id)) item.status = "queued";
          result = {queued:1};
        }
        if (url.pathname === "/api/catalogue/language-changes/refresh") {
          data.languageScan = {state:"complete", processed:5000, total:5000};
          result = {state:"complete"};
        }
        if (/^\/api\/catalogue\/language-changes\/[^/]+\/decision$/.test(url.pathname)) {
          const id = decodeURIComponent(parts[4]);
          const change = (data.languageChanges || []).find(item => item.id === id);
          if (change) {
            change.status = payload.action === "reject" ? "not_approved" : "processing";
            change.error = null;
            result = {status:change.status, count:change.track_count};
          }
        }
        if (url.pathname === "/api/catalogue/language-review-start") {
          data.languageRunId = "review-background-run";
          data.languageStoredReview = {state:"ready", result:data.languagePreview};
          result = {state:"starting",started:true,run_id:data.languageRunId};
        }
        if (url.pathname === "/api/catalogue/language-apply-start") {
          data.languageApplyRunId = "apply-background-run";
          result = {state:"starting",started:true,run_id:data.languageApplyRunId};
        }
        if (url.pathname === "/api/catalogue/language-name-change") {
          (data.languageJobStates ||= {})[payload.track_id] = "PENDING";
        }
        if (url.pathname === "/api/catalogue/language-reverse") {
          (data.languageJobStates ||= {})[payload.track_id] = "REVERSE_PENDING";
        }
        if (url.pathname.endsWith("/artwork") && data.artwork) {
          data.artwork.preference = payload.selection === "auto"
            ? {mode: "auto", candidate_id: "cover-square", framing: "original"}
            : payload.selection ? {mode: "manual", candidate_id: payload.selection, framing: payload.framing}
            : data.artwork.preference;
          data.artwork.revision = String(data.writes.length % 10).repeat(64);
        } else if (url.pathname === "/api/review/approve") {
          result.results = (payload.items || []).map(item => ({track_id: item.track_id, status: "queued"}));
          result.queued = result.results.length;
          for (const item of result.results) data.tracks.find(track => track.id === item.track_id).operation_state = "QUEUED";
        } else if (current && (url.pathname.endsWith("/action") || url.pathname.endsWith("/metadata-correction"))) {
          current.operation_state = "QUEUED";
        } else if (current && url.pathname.endsWith("/disable")) {
          const origin = current.origins.find(origin => origin.id === parts[5]);
          origin.download_enabled = 0; origin.disabled_reason = "Disabled by user";
          current.operation_state = "STOPPED"; current.can_stop_download = false;
          data.disabled = [{...origin, track_id: current.id, track_title: current.title,
            user_id: current.user_id, operation_state: "STOPPED"}];
          result = {message: "URL disabled; audio and playlists retained", cancelled: true, cancellation_pending: false};
        } else if (current && url.pathname.endsWith("/enable")) {
          current.origins.find(origin => origin.id === parts[5]).download_enabled = 1;
          data.disabled = data.disabled.filter(origin => origin.id !== parts[5]);
        } else if (current && url.pathname.endsWith("/replacement")) {
          current.operation_state = "QUEUED";
        }
      } else if (url.pathname === "/api/users") result = ["admin", "guest"];
      else if (url.pathname === "/api/tracks") result = {tracks: data.tracks.slice(0,50), total: data.tracks.length,
        page: 1, limit: 50, stats: {total: data.tracks.length, available: 1, approval: 1, working: 0, deferred: 0, failed: 0, attention: 0}};
      else if (url.pathname.endsWith("/artwork") && data.artwork) result = data.artwork;
      else if (/\/artwork\/[^/]+\/image$/.test(url.pathname)) {
        response.setHeader("Content-Type", "image/png");
        response.end(Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", "base64"));
        return;
      }
      else if (url.pathname === "/api/sources") result = data.sources || [];
      else if (url.pathname === "/api/catalogue/sources") result = data.albumSources || [];
      else if (url.pathname === "/api/albums/lock")
        result = {track_id:url.searchParams.get("track_id"),
          locked:Boolean(data.lockStates?.[url.searchParams.get("track_id")])};
      else if (url.pathname === "/api/albums/clusters") {
        const include=url.searchParams.get("include_assigned")==="true";
        const source=(data.albumTracks||[]).filter(t=>include||!t.current_release_id)
          .map(t=>({...t,mbid:t.mbid||t.recording_id}));
        const families=(data.albumFamilies||[{id:"cluster-1",ids:source.map(t=>t.id)}]);
        const all=families.map(family=>{
          const tracks=source.filter(t=>family.ids.includes(t.id));
          const releases=(data.albumEditions||[]).map(release=>({...release,
            matched_track_ids:(release.matched_track_ids||[]).filter(id=>tracks.some(t=>t.id===id)),
            matched_count:(release.matched_track_ids||[]).filter(id=>tracks.some(t=>t.id===id)).length
          })).filter(release=>release.matched_count||release.linked_track_count);
          return {id:family.id,tracks,releases,summary:{id:family.id,title:family.title||"Cluster 1",
            track_count:tracks.length,candidate_count:releases.length,locked:tracks.filter(t=>t.locked).length,
            best_match:Math.max(0,...releases.map(r=>r.matched_count))}};
        }).filter(x=>x.tracks.length);
        const filter=(url.searchParams.get("q")||"").toLowerCase();
        const visible=all.filter(x=>!filter||x.tracks.some(t=>
          [t.display_title,t.original_title,t.english_title].join(" ").toLowerCase().includes(filter)));
        const focus=visible.find(x=>x.id===url.searchParams.get("focus_id"));
        const limit=Number(url.searchParams.get("limit")||60);
        let offset=url.searchParams.has("offset")?Number(url.searchParams.get("offset")):
          focus?Math.floor(visible.indexOf(focus)/limit)*limit:0;
        offset=Math.min(offset,Math.max(0,Math.floor((visible.length-1)/limit)*limit));
        const page=visible.slice(offset,offset+limit),selected=focus||page[0];
        result={clusters:url.searchParams.get("detail_only")==="true"?[]:page.map(x=>
            url.searchParams.get("lean")==="true"
              ? {id:x.summary.id,title:x.summary.title,track_count:x.summary.track_count,
                 candidate_count:x.summary.candidate_count,locked:x.summary.locked}
              : x.summary),
          total_clusters:visible.length,total_tracks:source.length,
          offset,limit,has_more:offset+page.length<visible.length,
          detail:selected?{id:selected.id,tracks:selected.tracks,releases:selected.releases,
            total_releases:selected.releases.length,releases_truncated:false}:null};
      }
      else if (url.pathname === "/api/albums/contradictions") {
        const rows = data.albumContradictions || [];
        const offset=Number(url.searchParams.get("offset")||0);
        const limit=Number(url.searchParams.get("limit")||50);
        result={total:rows.length,offset,limit,items:rows.slice(offset,offset+limit)};
      }
      else if (url.pathname === "/api/albums/cluster-edition") {
        const rid=url.searchParams.get("release_id");
        result=(data.albumEditions||[]).find(e=>e.id===rid)||
          {id:rid,complete:false,matched_track_ids:[],matched_count:0,
           linked_track_count:0,name:"Unknown release",original_title:"Unknown",english_title:"Unknown"};
      }
      else if (url.pathname === "/api/albums/tracks") {
        const include = url.searchParams.get("include_assigned")==="true";
        const list = (data.albumTracks||[]).filter(t=>include || !t.current_release_id);
        const offset = Number(url.searchParams.get("offset")||0);
        const limit = Number(url.searchParams.get("limit")||100);
        result = {total:list.length,offset,limit,items:list.slice(offset,offset+limit),
          has_more:offset+limit<list.length};
      }
      else if (url.pathname === "/api/audio-editor/tracks") {
        result={items:[{id:"edit-1",title:"A song to edit",operation_state:"IDLE"}],page:1,pages:1,total:1};
      }
      else if (url.pathname === "/api/audio-editor/tracks/edit-1") result=data.editorTrack;
      else if (url.pathname === "/api/audio-editor/tracks/edit-1/waveform") {
        result={duration_ms:data.editorTrack.duration_ms,period_ms:100,
          peaks:Buffer.from(Array.from({length:Math.ceil(data.editorTrack.duration_ms/100)},(_,i)=>[90+i%20,170-i%20]).flat()).toString("base64")};
      }
      else if (url.pathname === "/api/audio-editor/tracks/edit-1/preview") {
        response.setHeader("Content-Type","audio/ogg");response.end();return;
      }
      else if (url.pathname === "/api/audio-analysis") {
        const all = data.analysisResults || [];
        const status = url.searchParams.get("status") || "all", q = (url.searchParams.get("q") || "").toLowerCase();
        const rows = all.filter(item => (status === "all" || item.status === status) &&
          (!q || (item.title + " " + item.artist).toLowerCase().includes(q)));
        const page_size = Number(url.searchParams.get("page_size") || 50);
        const pages = Math.max(1, Math.ceil(rows.length / page_size));
        const page = Math.min(pages, Number(url.searchParams.get("page") || 1));
        const counts = {eligible:all.length, complete:0, queued:0, running:0, failed:0, blocked:0};
        for (const item of all) counts[item.status] = (counts[item.status] || 0) + 1;
        result = {enabled:true, engine:{available:true,version:"fixture",message:"Local analysis ready."},
          counts, page, pages, page_size, total:rows.length, items:rows.slice((page-1)*page_size,page*page_size)};
      }
      else if (url.pathname === "/api/catalogue/progress") result = data.catalogueProgress || {counts:{}, active:[]};
      else if (url.pathname === "/api/catalogue/graph") result = data.graph || {nodes:[], edges:[], owned_recording_count:0, truncated:false};
      else if (url.pathname === "/api/catalogue/language-changes") {
        const all = data.languageChanges || [], status = url.searchParams.get("status") || "waiting";
        const q = (url.searchParams.get("q") || "").toLowerCase();
        const rows = all.filter(item => item.status === status &&
          (!q || (item.before + " " + item.after).toLowerCase().includes(q)));
        const page_size = Number(url.searchParams.get("page_size") || 50);
        const pages = Math.max(1, Math.ceil(rows.length / page_size));
        const page = Math.min(pages, Number(url.searchParams.get("page") || 1));
        const counts = {waiting:0, approved:0, not_approved:0, processing:0, failed:0};
        for (const item of all) counts[item.status]++;
        result = {items:rows.slice((page-1)*page_size,page*page_size), counts, total:rows.length,
          page, pages, page_size, scan:data.languageScan || {state:"complete", processed:5000, total:5000}};
      }
      else if (url.pathname === "/api/catalogue/language-preview") result = data.languagePreview || {
        eligible:0, skipped:{already_localized:0,manual_or_busy:0,invalid_or_missing:0}, sample:[]};
      else if (url.pathname === "/api/catalogue/language-progress") result = {
        state:"complete", run_id:data.languageRunId, processed:12, total:12, eligible:12};
      else if (url.pathname === "/api/catalogue/language-canary") result = data.languageCanary || {state:"not_started", verified:false, track_count:0};
      else if (url.pathname === "/api/catalogue/language-review-state") result = data.languageStoredReview || {state:"idle"};
      else if (url.pathname === "/api/catalogue/language-batch-status") result = data.languageBatch || {state:"idle",submitted:0,done:0,running:0,pending:0,failed:0};
      else if (url.pathname === "/api/catalogue/language-name-changes") {
        const all = data.languageNameChanges || [];
        const smart = url.searchParams.get("smart_only") !== "false";
        const shown = smart ? all.filter(x => x.useful !== false) : all;
        const offset = Number(url.searchParams.get("offset") || 0);
        const limit = Number(url.searchParams.get("limit") || 100);
        const items = shown.slice(offset, offset + limit).map(x =>
          ({...x, job_state: data.languageJobStates?.[x.id] || null}));
        result = {total: shown.length, all_total: all.length,
          filtered_out: all.length - shown.length, offset, smart_only: smart, items,
          next_offset: offset + items.length < shown.length ? offset + items.length : null};
      }
      else if (url.pathname === "/api/catalogue/language-name-change-status")
        result = {states: data.languageJobStates || {}};
      else if (url.pathname === "/api/catalogue/language-apply-progress") result = {
        state:"complete",run_id:data.languageApplyRunId,processed:12,eligible:12,queued:3};
      else if (url.pathname === "/api/catalogue/album-history") result = [];
      else if (url.pathname === "/api/catalogue/preferences") result = data.albumPreferences || [];
      else if (url.pathname === "/api/catalogue/search") result = {items:data.catalogueSearch || [], remote:false};
      else if (url.pathname === "/api/catalogue/entity") result = data.catalogueEntity ||
        {entity:null, scopes:[], relations:[], tracks:[]};
      else if (url.pathname === "/api/disabled-origins") result = data.disabled;
      else if (url.pathname === "/api/ignored") result = data.ignored;
      else if (url.pathname === "/api/events") result = data.events.filter(event => event.id > Number(url.searchParams.get("after") || 0));
      else if (url.pathname === "/api/integrity") result = {page: 1, limit: 50, total: 0, issues: [], kinds: [],
        summary: {total: 0, errors: 0, warnings: 0}, repairable_tracks: 0, running: false, last_run: null};
      else if (url.pathname === "/api/system") result = {schema: 5, beets: "2.14.1",
        downloader: {version: "fixture"}, youtube_circuit: {open: false, failures: 0}};
      else if (url.pathname === "/api/spotify/status") result = {configured: false, connected: false};
      else if (url.pathname === "/api/review/queue") {
        const status = url.searchParams.get("status") || "NEEDS_APPROVAL", query = (url.searchParams.get("q") || "").toLowerCase();
        const tracks = data.tracks.filter(t => (status === "ALL" || t.operation_state === status || status === "AVAILABLE") &&
          (t.origins[0].title + " " + t.origins[0].channel).toLowerCase().includes(query))
          .map(t => ({id:t.id, title:t.title, source_title:t.origins[0].title, channel:t.origins[0].channel}));
        result = {ids:tracks.map(t=>t.id),tracks,total:tracks.length,matching_total:tracks.length,excluded:0,truncated:false};
      }
      else if (url.pathname === "/api/musicbrainz/search") {
        if (data.searchPending) {
          response.statusCode = 202;
          result = {pending:true,retry_after:1,message:"Search queued"};
        } else {
          result = {entity: url.searchParams.get("entity") || "recording",
            items: data.searchResults || [], total: (data.searchResults || []).length,
            page: 1, limit: 20};
        }
      }
      else if (url.pathname === "/api/musicbrainz/approval-prefetch-status")
        result = data.prefetchStatus || {
          background:true,waiting_tracks:624,cached:120,cache_entries:120,
          completed:120,queued:1800,total:1920,deferred:77,due:1723,running:0,
          cache_bytes:1048576,catalogue_db_bytes:8388608,cooldown_seconds:0,
        };
      else if (url.pathname === "/api/musicbrainz/releases") {
        const rid = url.searchParams.get("recording_id");
        if (data.releasePending?.[rid]) {
          response.statusCode = 202;
          result = {pending:true,recording_id:rid,page:1,retry_after:1,
            message:"Release editions queued"};
        } else {
          result = data.releaseResults?.[rid] || {recording_id:rid,releases:[],page:1,total:0};
        }
      }
      else if (url.pathname === "/api/musicbrainz/approval-prefetch-failures") {
        const offset = Number(url.searchParams.get("offset") || 0);
        const limit = Number(url.searchParams.get("limit") || 50);
        const jobs = data.failedJobs || [];
        result = {total: jobs.length, offset, limit, items: jobs.slice(offset, offset + limit)};
      }
      else if (url.pathname === "/api/musicbrainz/approval-prefetch-clean-preview")
        result = data.cleanPreview || {
          remove_entries:42,remove_queued:18,reclaim_bytes:81920,
          keep_entries:78,keep_queued:1782,
          protected_recordings:450,protected_artists:123,protected_searches:624,
        };
      else if (url.pathname === "/api/musicbrainz/approval-names") {
        const recording_ids = (url.searchParams.get("recording_ids") || "").split(",").filter(Boolean);
        const artist_ids = (url.searchParams.get("artist_ids") || "").split(",").filter(Boolean);
        const recordings = {}, artists = {}, pending_recordings = [], pending_artists = [];
        for (const id of recording_ids) {
          if (data.pendingNames?.includes(id) || !data.recordingNames?.[id]) {
            pending_recordings.push(id); continue;
          }
          recordings[id] = data.recordingNames[id];
        }
        for (const id of artist_ids) {
          if (data.pendingNames?.includes(id) || !data.artistNames?.[id]) {
            pending_artists.push(id);continue;
          }
          artists[id] = data.artistNames[id];
        }
        result = {recordings,artists,pending_recordings,pending_artists,
          cached:Object.keys(recordings).length+Object.keys(artists).length,
          remaining:pending_recordings.length+pending_artists.length};
      }
      else if (url.pathname === "/api/musicbrainz/recording-names") {
        const id = url.searchParams.get("recording_id");
        result = data.recordingNames?.[id] || {id, title: "誓いの旋律",
          preferred_title: "Melody of Oaths", artist: "末廣健一郎"};
      }
      else if (url.pathname === "/api/musicbrainz/artist-names") {
        const id = url.searchParams.get("artist_id");
        result = data.artistNames?.[id] || {id, name:"西木康智", preferred_name:"Yasunori Nishiki"};
      }
      else if (url.pathname.endsWith("/metadata-context")) {
        const track = data.tracks.find(track => track.id === url.pathname.split("/")[3]) || data.tracks[0];
        result = {track_id: track.id, user_id: "admin", revision: "b".repeat(64),
          current_title: track.title, current_mbid: null, state: track.operation_state, health: track.health,
          can_correct: !["QUEUED", "RUNNING"].includes(track.operation_state), source_title: track.origins[0].title, source_channel: track.origins[0].channel, origin_id: track.current_origin_id, source_url: track.origins[0].url, origin_count: 1,
          source: {tags: {title: [track.title], artist: ["Kenichiro Suehiro"]}, basis: "original_download"},
          current_tags: {title: [track.title], artist: ["Kenichiro Suehiro"]},
          search_hints: {title: track.title, artist: "Kenichiro Suehiro", artist_basis: "topic_channel", notes: [], version_clues: []},
          choices: track.choices.map((choice, index) => ({...choice, index})),
          candidates: track.choices.map((choice, index) => ({...choice, index})),
          approval_token: track.approval_token, latest_identification: null, artist_aliases: [], rejected_candidates: []};
      } else if (url.pathname === "/api/tracks/track-1") result = {...data.tracks[0], assets: [], identity_history: [], integrity_issues: [], file_tags: {tags: {}, issues: []}};
      else if (url.pathname.endsWith("/audio")) {
        // A short silent PCM fixture exercises the real native player without a provider.
        const wav = Buffer.alloc(16044);
        wav.write("RIFF", 0); wav.writeUInt32LE(wav.length - 8, 4); wav.write("WAVEfmt ", 8);
        wav.writeUInt32LE(16, 16); wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22);
        wav.writeUInt32LE(8000, 24); wav.writeUInt32LE(16000, 28);
        wav.writeUInt16LE(2, 32); wav.writeUInt16LE(16, 34);
        wav.write("data", 36); wav.writeUInt32LE(16000, 40);
        response.setHeader("Content-Type", "audio/wav");
        response.end(wav); return;
      }
      else { response.statusCode = 404; result = {error: "Unexpected fixture request: " + url.pathname}; }
      response.end(JSON.stringify(result));
    } catch (error) {
      response.statusCode = 500;
      response.end(JSON.stringify({error: error.message}));
    }
  });
  await new Promise(done => server.listen(0, "127.0.0.1", done));
  t.after(() => { server.closeAllConnections(); return new Promise(done => server.close(done)); });
  return "http://127.0.0.1:" + server.address().port;
}

test("real browser: first-visit account choice persists without silently picking admin", {timeout: 60000}, async t => {
  const chrome = await browser(t);
  if (!chrome) return;
  const origin = await fixtureServer(t, fixtures());
  await chrome.send("Page.navigate", {url: origin});
  await chrome.until("document.querySelector('#chooseLibraryDialog')?.open === true");
  assert.equal(await chrome.evaluate("document.querySelector('#user').value"), "");
  assert.equal(await chrome.evaluate("document.querySelector('#urls').disabled"), true);
  assert.equal(await chrome.evaluate("localStorage.getItem('music-explicit-user-v1')"), null);
  await chrome.evaluate("document.querySelector('#chooseLibraryUser').value='guest'; document.querySelector('#chooseLibraryForm').requestSubmit()");
  await chrome.until("document.querySelector('#user')?.value==='guest' && document.querySelector('#chooseLibraryDialog')?.open === false");
  assert.equal(await chrome.evaluate("localStorage.getItem('music-explicit-user-v1')"), "guest");
  await chrome.send("Page.reload", {ignoreCache: true});
  await chrome.until("document.querySelector('#user')?.value==='guest'");
  assert.equal(await chrome.evaluate("document.querySelector('#chooseLibraryDialog').open"), false);
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("localStorage.getItem('music-explicit-user-v1')==='admin'");
  await chrome.send("Page.reload", {ignoreCache: true});
  await chrome.until("document.querySelector('#user')?.value==='admin'");
  assert.equal(await chrome.evaluate("document.querySelector('#chooseLibraryDialog').open"), false);
});

test("real browser: log following, focused removal, ignored navigation and mobile layout", {timeout: 60000}, async t => {
  const chrome = await browser(t);
  if (!chrome) return;
  const data = fixtures();
  const origin = await fixtureServer(t, data);
  await chrome.send("Emulation.setDeviceMetricsOverride", {width: 1280, height: 900, deviceScaleFactor: 1, mobile: false});
  await chrome.send("Page.navigate", {url: origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length === 1 && document.querySelector('#logs').children.length === 240");
  assert.equal(await chrome.evaluate("document.querySelector('#notice').hidden || !document.querySelector('#notice').classList.contains('error')"), true);

  // Logs were loaded while display:none: opening Activity must follow the bottom.
  await chrome.evaluate("document.querySelector('[data-tab=activity]').click()");
  await chrome.until("(() => {const b=document.querySelector('#logs');return b.clientHeight > 0 && b.scrollTop > 0 && b.scrollHeight-b.clientHeight-b.scrollTop < 3;})()");
  await chrome.evaluate("document.querySelector('#logs').scrollTop=0");
  await chrome.until("!document.querySelector('#followLogs').checked");
  data.events.push(data.event(241));
  await chrome.evaluate("loadEvents()");
  assert.equal(await chrome.evaluate("document.querySelector('#logs').scrollTop"), 0);
  assert.equal(await chrome.evaluate("document.querySelector('#jumpLatest').hidden"), false);
  await chrome.evaluate("document.querySelector('#jumpLatest').click()");
  await chrome.until("document.querySelector('#followLogs').checked && document.querySelector('#jumpLatest').hidden");
  await chrome.screenshot("activity-following");

  await chrome.evaluate("document.querySelector('[data-tab=music]').click()");
  assert.equal(await chrome.evaluate("document.querySelector('#resultsSummary').classList.contains('sr-only')"), true);
  await chrome.evaluate("[...document.querySelectorAll('#tracks button')].find(b=>b.textContent==='Remove…').click()");
  await chrome.until("document.querySelector('#removeDialog').open");
  assert.deepEqual(await chrome.evaluate("[...document.querySelectorAll('#removeChoices input')].map(i=>i.value)"), ["delete", "delete_ignore_urls"]);
  assert.equal(await chrome.evaluate("[...document.querySelectorAll('#tracks button')].some(b=>b.textContent==='Restore source metadata')"), false);
  await chrome.screenshot("music-removal-desktop");

  await chrome.send("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
  assert.equal(await chrome.evaluate("(() => {const r=document.querySelector('#removeDialog').getBoundingClientRect(); return r.left>=0 && r.right<=innerWidth && r.top>=0 && r.height<=innerHeight;})()"), true);
  await chrome.screenshot("music-removal-mobile");
  await chrome.evaluate("document.querySelector('#cancelRemoval').click()");
  await chrome.evaluate("document.querySelector('#stats [data-filter=IGNORED]').click()");
  await chrome.until("!document.querySelector('#ignoredMusicPanel').hidden && document.querySelector('#ignored').textContent.includes('Ignored song')");
  assert.equal(await chrome.evaluate("document.querySelector('#ignoredMusicPanel').closest('[data-panel]').dataset.panel"), "music");
  await chrome.screenshot("ignored-music-mobile");
  assert.deepEqual(chrome.errors, []);
});


test("real browser: stop the active source and queue another URL without removing music", {timeout: 60000}, async t => {
  const chrome = await browser(t);
  if (!chrome) return;
  const data = fixtures(), track = data.tracks[0];
  track.operation_state = "DEFERRED"; track.temporary_candidate_sha256 = null;
  track.origins.push({...track.origins[0], id: "origin-2", media_key: "lmnopqrstuv",
    title: "Restricted alternative", url: "https://www.youtube.com/watch?v=lmnopqrstuv"});
  track.active_origin_id = "origin-2"; track.can_stop_download = true; track.job_stage = "downloading";
  const origin = await fixtureServer(t, data);
  await chrome.send("Emulation.setDeviceMetricsOverride", {width: 1280, height: 900, deviceScaleFactor: 1, mobile: false});
  await chrome.send("Page.navigate", {url: origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelector('.stop-download') && !document.querySelector('.stop-download').disabled");
  await chrome.evaluate("document.querySelector('.stop-download').click()");
  await chrome.until("document.querySelector('#tracks').textContent.includes('Downloads stopped')");
  assert.equal(data.writes[0].path, "/api/tracks/track-1/origins/origin-2/disable");
  assert.equal(track.origins[0].download_enabled, 1);
  assert.equal(track.origins[1].download_enabled, 0);
  assert.equal(track.current_asset_id, 1);
  assert.equal(track.playlists.length, 1);

  await chrome.evaluate("document.querySelector('.replace-source[data-track-id=\"track-1\"]').click()");
  await chrome.until("document.querySelector('#replacementDialog').open");
  await chrome.send("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
  assert.equal(await chrome.evaluate("(() => {const r=document.querySelector('#replacementDialog').getBoundingClientRect();return r.left>=0&&r.right<=innerWidth;})()"), true);
  await chrome.screenshot("replacement-source-mobile");
  await chrome.evaluate("document.querySelector('#replacementUrl').value='https://www.youtube.com/watch?v=ZYXWVUTSRQP'; document.querySelector('#replacementForm').requestSubmit(); document.querySelector('#replacementForm').requestSubmit()");
  await chrome.until("!document.querySelector('#replacementDialog').open");
  const replacements = data.writes.filter(write => write.path.endsWith("/replacement"));
  assert.equal(replacements.length, 1);
  assert.deepEqual(replacements[0].body, {user_id: "admin", url: "https://www.youtube.com/watch?v=ZYXWVUTSRQP"});
  assert.equal(track.origins[1].download_enabled, 0);
  await chrome.evaluate("document.querySelector('#stats [data-filter=IGNORED]').click()");
  await chrome.until("document.querySelector('#disabledSources').textContent.includes('Disabled by user')");
  assert.equal(await chrome.evaluate("document.querySelector('#disabledSources').closest('[data-panel]').dataset.panel"), "music");
  assert.deepEqual(chrome.errors, []);
});

test("real browser: Approval is a two-column page with automatic search and one-click choices", {timeout: 60000}, async t => {
  const chrome = await browser(t); if (!chrome) return;
  const assertUseFits = async viewport => {
    const geometry = await chrome.evaluate("(() => {const button=document.querySelector('#metadataSuggestions > tr td:first-child button'),cell=button.parentElement,range=document.createRange();range.selectNodeContents(button);const text=range.getBoundingClientRect(),bounds=button.getBoundingClientRect(),box=cell.getBoundingClientRect(),css=getComputedStyle(cell);return {lines:range.getClientRects().length,textFits:text.left>=bounds.left && text.right<=bounds.right,buttonFits:bounds.left>=box.left+parseFloat(css.paddingLeft)-1 && bounds.right<=box.right-parseFloat(css.paddingRight)+1};})()");
    assert.deepEqual(geometry,{lines:1,textFits:true,buttonFits:true},`Beets Use stays on one line inside its action cell at ${viewport}`);
  };
  const data = fixtures(), next = structuredClone(data.tracks[0]);
  next.id="track-2"; next.title="Second song"; next.origins[0].title="Second source title";
  next.approval_token="c".repeat(64); next.origins[0].id="origin-2"; next.current_origin_id="origin-2";
  data.tracks.push(next);
  data.searchResults=[{id:"22222222-2222-4222-8222-222222222222",title:"Search candidate",artist:"Artist",length_ms:200000,releases:[{id:"33333333-3333-4333-8333-333333333333",title:"Original Soundtrack"}]}];
  const origin=await fixtureServer(t,data);
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1280,height:1000,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===2");
  assert.equal(await chrome.evaluate("!!document.querySelector('.review-toolbar,#startReview,#approveSelected,#metadataDialog')"),false);
  assert.deepEqual(await chrome.evaluate("Array.from(document.querySelectorAll('.tab')).map(x=>x.dataset.tab)"),TABS);
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("!document.querySelector('#approvalWorkspace').hidden && document.querySelectorAll('#mbResults tbody tr').length===1");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalFilter').value"),"NEEDS_APPROVAL");
  assert.equal(await chrome.evaluate("document.querySelector('#filter').value"),"ALL");
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSourceLink').textContent"),"Source");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalRemove').disabled"),false);
  await chrome.evaluate("document.querySelector('#approvalRemove').click()");
  await chrome.until("document.querySelector('#removeDialog').open");
  assert.deepEqual(await chrome.evaluate("[...document.querySelectorAll('#removeChoices input')].map(i=>i.value)"),["delete","delete_ignore_urls"]);
  assert.equal(data.writes.length,0,"Opening Removal in Approval must not delete or ignore music");
  await chrome.evaluate("document.querySelector('#cancelRemoval').click()");
  await chrome.until("!document.querySelector('#removeDialog').open");
  assert.equal(await chrome.evaluate("!!document.querySelector('dialog[open]')"),false);
  assert.equal(await chrome.evaluate("(() => {const l=document.querySelector('#approvalInfo').getBoundingClientRect(), r=document.querySelector('#approvalMetadata').getBoundingClientRect();return l.right<r.left && Math.abs(l.top-r.top)<2;})()"),true);
  assert.equal(await chrome.evaluate("document.querySelector('#metadataAudio').src.includes('candidate=true') && document.querySelector('#metadataAudio').src.includes('approval_token=')"),true);
  assert.equal(await chrome.evaluate("document.querySelectorAll('#metadataSuggestions > tr').length"),1);
  assert.equal(await chrome.evaluate("document.querySelectorAll('#metadataSuggestions select').length"),0);
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions > tr td:first-child button').textContent"),"Use");
  await assertUseFits("desktop");
  assert.equal(await chrome.evaluate("(() => {const fields=['mbEntity','mbTitle','mbArtist','mbSearchNow'].map(id=>document.getElementById(id).getBoundingClientRect());return fields.every(r=>Math.abs(r.top-fields[0].top)<1 && Math.abs(r.bottom-fields[0].bottom)<1 && Math.abs(r.height-42)<1);})()"),true,"MusicBrainz controls share their top and bottom alignment");
  await chrome.evaluate("document.querySelector('#metadataSuggestions > tr').click(); document.querySelector('#metadataSuggestions > tr td:nth-child(3)').click()");
  assert.equal(data.writes.length,0,"row and text clicks must not apply metadata");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalPicker').open"),false);
  assert.equal(await chrome.evaluate("document.querySelector('#metadataOrigin').textContent.includes('Topic')"),true);
  await chrome.screenshot("approval-page-desktop");
  await chrome.evaluate("document.querySelector('#approvalNext').click()");
  await chrome.until("document.querySelector('#approvalPosition').textContent==='2 / 2' && !document.querySelector('#sourceMetadataApply').disabled");
  assert.equal(data.writes.length,0);
  await chrome.evaluate("document.querySelector('#approvalPrevious').click()");
  await chrome.until("document.querySelector('#approvalPosition').textContent==='1 / 2' && !document.querySelector('#sourceMetadataApply').disabled");
  await chrome.evaluate("document.querySelector('#metadataSuggestions > tr td:first-child button').click(); document.querySelector('#metadataSuggestions > tr td:first-child button').click()");
  await chrome.until("document.querySelector('#approvalPosition').textContent==='2 / 2' && !document.querySelector('#sourceMetadataApply').disabled");
  assert.equal(data.writes.length,1);
  assert.deepEqual(data.writes[0].body,{user_id:"admin",mode:"approve",index:0,approval_token:"a".repeat(64)});
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1024,height:900,deviceScaleFactor:1,mobile:false});
  assert.equal(await chrome.evaluate("document.querySelector('#approvalInfo').getBoundingClientRect().right < document.querySelector('#approvalMetadata').getBoundingClientRect().left"),true);
  await chrome.until("document.querySelectorAll('#mbResults tbody tr').length===1");
  assert.equal(await chrome.evaluate("document.querySelector('#mbArtist').getBoundingClientRect().width >= 160"),true);
  await assertUseFits("laptop");
  await chrome.screenshot("approval-page-laptop");
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:390,height:844,deviceScaleFactor:1,mobile:true});
  assert.equal(await chrome.evaluate("document.documentElement.scrollWidth<=innerWidth+1"),true);
  await assertUseFits("mobile");
  assert.equal(await chrome.evaluate("(() => {const heading=document.querySelector('.beets-table th.approval-duration'),range=document.createRange();range.selectNodeContents(heading);return range.getClientRects().length===1;})()"),true,"Beets Duration heading remains on one line on mobile");
  await chrome.screenshot("approval-page-mobile");
  await chrome.evaluate("document.querySelector('#approvalMetadata').scrollIntoView({block:'start'})");
  await chrome.screenshot("approval-page-mobile-metadata");
  await chrome.evaluate("document.querySelector('#sourceMetadataApply').click()");
  await chrome.until("!document.querySelector('#approvalEmpty').hidden");
  assert.deepEqual(data.writes[1].body,{user_id:"admin",mode:"restore_source",revision:"b".repeat(64)});
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: Help lazily renders the workflow with local Pele and fits narrow screens", {timeout:60000}, async t=>{
  const chrome=await browser(t); if(!chrome)return;
  const data=fixtures(); data.strictCsp=true;
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.addScriptToEvaluateOnNewDocument",{source:"window.styleViolations=[];document.addEventListener('securitypolicyviolation',event=>{if(event.effectiveDirective.startsWith('style-src'))window.styleViolations.push(event.violatedDirective);});"});
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1280,height:1000,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===1");
  assert.equal(await chrome.evaluate("typeof window.IngestorPele"),"undefined");
  await chrome.evaluate("document.querySelector('[data-tab=help]').click()");
  await chrome.until("document.querySelectorAll('#workflowDiagram svg.pele').length===1 && document.querySelector('#workflowDiagramStatus').hidden");
  assert.deepEqual(await chrome.evaluate("Array.from(document.querySelectorAll('#workflowDiagram .pele-node')).map(node=>node.dataset.id).sort()"),["deferred","failed","idle","processing","queued","review","stopped"]);
  assert.equal(await chrome.evaluate("document.querySelector('#workflowDiagram svg title').textContent"),"Music operation states");
  assert.equal(await chrome.evaluate("getComputedStyle(document.querySelector('#workflowDiagram .pele-node[data-id=queued] rect')).fill"),"rgb(247, 248, 246)");
  assert.equal(await chrome.evaluate("Array.from(document.scripts).filter(script=>script.src.includes('pele-flowchart.js')).every(script=>new URL(script.src).origin===location.origin)"),true);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.transition-table tbody tr').length>=7"),true);
  assert.deepEqual(await chrome.evaluate("Array.from(document.querySelectorAll('.help-sidebar a')).map(a=>a.getAttribute('href'))"),helpPaths("admin"));
  assert.equal(await chrome.evaluate("document.querySelectorAll('.help-topic').length"),10);
  await chrome.evaluate("document.querySelector('.workflow-diagram').scrollIntoView({block:'start'})");
  await chrome.screenshot("help-workflow-desktop");
  await chrome.evaluate("document.fonts.ready.then(() => {window.helpResizeBaseline=document.querySelector('#workflowDiagram svg');})");
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:390,height:844,deviceScaleFactor:1,mobile:true});
  // CSS shrinks the old SVG immediately; Pele replaces it on the animation
  // frame scheduled by ResizeObserver. Capture the zoom baseline only after
  // that render, so reset is compared with the actual mobile layout.
  await chrome.until("document.querySelector('#workflowDiagram svg')!==window.helpResizeBaseline && document.querySelector('#workflowDiagram svg').getBoundingClientRect().width<=document.querySelector('#workflowDiagram').clientWidth+1", "Pele renders the mobile layout after resize");
  await chrome.evaluate("delete window.helpResizeBaseline");
  assert.equal(await chrome.evaluate("document.documentElement.scrollWidth<=innerWidth+1"),true);
  const originalBox=await chrome.evaluate("document.querySelector('#workflowDiagram svg').getAttribute('viewBox')");
  await chrome.evaluate("document.querySelector('#workflowZoomIn').click()");
  assert.notEqual(await chrome.evaluate("document.querySelector('#workflowDiagram svg').getAttribute('viewBox')"),originalBox);
  await chrome.evaluate("document.querySelector('#workflowZoomReset').click()");
  assert.equal(await chrome.evaluate("document.querySelector('#workflowDiagram svg').getAttribute('viewBox')"),originalBox);
  await chrome.screenshot("help-workflow-mobile");
  await chrome.evaluate("document.querySelector('[data-tab=music]').click(); document.querySelector('[data-tab=help]').click()");
  await chrome.until("document.querySelectorAll('#workflowDiagram svg.pele').length===1 && document.querySelector('#workflowDiagramStatus').hidden");
  assert.equal(await chrome.evaluate("Array.from(document.scripts).filter(script=>script.src.includes('pele-flowchart.js')).length"),1);
  assert.equal(data.writes.length,0);
  assert.deepEqual(await chrome.evaluate("window.styleViolations"),[]);
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: the collapsed music picker is bounded, searchable and independent of Music filters", {timeout:60000},async t=>{
  const chrome=await browser(t); if(!chrome)return;
  const data=fixtures();
  for(let n=2;n<=65;n++) {const track=structuredClone(data.tracks[0]);track.id="track-"+n;track.title="Song "+n;track.origins[0].title="Video "+n;track.origins[0].channel="Channel "+n;data.tracks.push(track);}
  const origin=await fixtureServer(t,data);
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1280,height:1000,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===50");
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("!document.querySelector('#approvalWorkspace').hidden");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalPickerList').childElementCount"),0);
  await chrome.evaluate("document.querySelector('#approvalPicker').open=true");
  await chrome.until("document.querySelectorAll('#approvalPickerList button').length===30");
  await chrome.evaluate("document.querySelector('#approvalPickerNext').click()");
  await chrome.until("document.querySelector('#approvalPickerPage').textContent==='2 / 3'");
  await chrome.evaluate("document.querySelector('#approvalPickerSearch').value='Channel 65';document.querySelector('#approvalPickerSearch').dispatchEvent(new Event('input'))");
  await chrome.until("document.querySelectorAll('#approvalPickerList button').length===1");
  await chrome.evaluate("document.querySelector('#approvalPickerList button').click()");
  await chrome.until("document.querySelector('#metadataCurrent').textContent==='Video 65'");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalPicker').open"),false);
  assert.equal(data.writes.length,0);
  await chrome.evaluate("document.querySelector('#approvalFilter').value='ALL';document.querySelector('#approvalFilter').dispatchEvent(new Event('change'))");
  await chrome.until("!document.querySelector('#sourceMetadataApply').disabled");
  assert.equal(await chrome.evaluate("document.querySelector('#filter').value"),"ALL");
  await chrome.evaluate("document.querySelector('[data-tab=music]').click(); document.querySelector('#tracks tr button').focus()");
  await chrome.evaluate("Array.from(document.querySelectorAll('#tracks tr button')).find(b=>b.textContent==='Review metadata').click()");
  await chrome.until("typeof state!=='undefined' && state.tab==='approval' && document.querySelector('#approvalWorkspace') && !document.querySelector('#approvalWorkspace').hidden");
  assert.equal(await chrome.evaluate("!!document.querySelector('dialog[open]')"),false);
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: Music waiting rows use Review metadata to open the correct Approval entry", {timeout:60000}, async t=>{
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures(), second=structuredClone(data.tracks[0]);
  second.id="track-2";second.title="Second waiting song";
  second.origins[0].title="Second waiting source";
  second.origins[0].id="origin-2";second.current_origin_id="origin-2";
  second.approval_token="b".repeat(64);
  data.tracks.push(second);
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]')");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===2");
  const visible=await chrome.evaluate("Array.from(document.querySelectorAll('#tracks tr[data-key]')).map(row=>({title:row.querySelector('.metadata')?.textContent,selects:row.querySelectorAll('.actions select').length,approve:[...row.querySelectorAll('.actions button')].filter(b=>b.textContent.trim()==='Approve').length,review:[...row.querySelectorAll('.actions button')].filter(b=>b.textContent.trim()==='Review metadata').length,more:row.querySelectorAll('.actions .action-menu').length}))");
  assert.equal(visible.length,2);
  for(const row of visible){
    assert.equal(row.selects,0,"quick suggestion dropdown removed");
    assert.equal(row.approve,0,"quick approval action removed");
    assert.equal(row.review,1,"Review metadata remains");
    assert.equal(row.more,1,"technical source and removal actions remain available");
  }
  await chrome.evaluate("(()=>{const row=[...document.querySelectorAll('#tracks tr[data-key]')].find(r=>r.querySelector('.metadata')?.textContent.includes('Second waiting song'));if(!row)throw Error('Second track missing');[...row.querySelectorAll('button')].find(b=>b.textContent==='Review metadata').click()})()");
  await chrome.until("typeof state!=='undefined' && state.tab==='approval' && document.querySelector('#metadataCurrent')?.textContent==='Second waiting source' && location.pathname==='/libraries/admin/approval/track-2'");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalWorkspace').hidden"),false);
  assert.equal(await chrome.evaluate("document.querySelector('#approvalFilter').value"),"NEEDS_APPROVAL");
  assert.equal(data.writes.filter(x=>x.path.endsWith("/action")||x.path==="/api/review/approve").length,0,
    "navigation must never queue an approval");
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: per-track cover comparison, pin, auto-selection and mobile layout", {timeout: 60000}, async t => {
  const chrome = await browser(t);
  if (!chrome) return;
  const data = fixtures();
  const image = id => `/api/tracks/track-1/artwork/${id}/image?user_id=admin`;
  data.artwork = {track_id: "track-1", title: "Artwork review fixture", revision: "d".repeat(64),
    preference: null, can_edit: true, working: false, current_image_url: image("current"), items: [
      {id: "cover-square", label: "Square source cover", source_type: "youtube", width: 600, height: 600,
        recommended_framing: "original", explanation: "Square artwork; 600 x 600", image_url: image("cover-square")},
      {id: "cover-wide", label: "Landscape source cover", source_type: "youtube", width: 1280, height: 720,
        recommended_framing: "original", explanation: "Original proportions; 1280 x 720", image_url: image("cover-wide")},
    ]};
  const origin = await fixtureServer(t, data);
  await chrome.send("Emulation.setDeviceMetricsOverride", {width: 1280, height: 1000, deviceScaleFactor: 1, mobile: false});
  await chrome.send("Page.navigate", {url: origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===1 && window.ArtworkUI");
  await chrome.evaluate("document.querySelector('#tracks .action-menu summary').click(); [...document.querySelectorAll('#tracks button')].find(b=>b.textContent==='Artwork...').click()");
  await chrome.until("document.querySelector('#artworkDialog').open && document.querySelectorAll('#artworkCandidates input').length===2");
  assert.equal(await chrome.evaluate("document.querySelector('#artworkApply').disabled"), true);
  await chrome.evaluate("document.querySelector('#artworkCandidates input[value=cover-wide]').click(); document.querySelector('#artworkFraming').value='fit'; document.querySelector('#artworkFraming').dispatchEvent(new Event('change'))");
  assert.equal(await chrome.evaluate("document.querySelector('#artworkPreview').src.includes('framing=fit')"), true);
  await chrome.screenshot("artwork-gallery-desktop");
  await chrome.evaluate("document.querySelector('#artworkApply').click(); document.querySelector('#artworkApply').click()");
  await chrome.until("document.querySelector('#artworkMode').textContent.includes('Pinned') && !document.querySelector('#artworkAuto').disabled");
  const saves = data.writes.filter(write => write.path.endsWith('/artwork'));
  assert.equal(saves.length, 1); assert.equal(saves[0].body.selection, "cover-wide"); assert.equal(saves[0].body.framing, "fit");
  assert.equal(data.tracks[0].operation_state, "NEEDS_APPROVAL");
  await chrome.evaluate("document.querySelector('#artworkAuto').click()");
  await chrome.until("document.querySelector('#artworkMode').textContent.includes('Automatic') && !document.querySelector('#artworkRefresh').disabled");
  assert.equal(data.writes.at(-1).body.selection, "auto");
  await chrome.evaluate("window.ArtworkUI.open({id:'track-1',title:'Fixture'})");
  await chrome.until("document.querySelector('#artworkDialog').open && document.querySelectorAll('#artworkCandidates input').length===2 && !document.querySelector('#artworkRefresh').disabled");
  await chrome.send("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
  assert.equal(await chrome.evaluate("(() => {const d=document.querySelector('#artworkDialog'),r=d.getBoundingClientRect();return r.left>=0 && r.right<=innerWidth && d.scrollWidth<=d.clientWidth+1;})()"), true);
  await chrome.screenshot("artwork-gallery-mobile");
  await chrome.evaluate("document.querySelector('#artworkClose').click()");
  await chrome.until("!document.querySelector('#artworkDialog').open");
  assert.deepEqual(chrome.errors, []);
});

test("real browser: source actions stack vertically without crushing playlist URLs", {timeout: 60000}, async t => {
  const chrome = await browser(t); if (!chrome) return;
  const data = fixtures();
  data.sources = [{
    id: "playlist-source", user_id: "admin", provider: "youtube", is_playlist: true,
    monitored: true, status: "IDLE", title: "Soundtrack playlist",
    url: "https://www.youtube.com/playlist?list=PL1234567890long-source-identifier",
  }];
  const origin = await fixtureServer(t, data);
  await chrome.send("Emulation.setDeviceMetricsOverride",
    {width: 1280, height: 900, deviceScaleFactor: 1, mobile: false});
  await chrome.send("Page.navigate", {url: origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=sources]').click()");
  await chrome.until("document.querySelectorAll('#sources .source-buttons button').length === 4");

  const geometry = "(() => {const row=document.querySelector('#sources .source'); const buttons=[...row.querySelectorAll('.source-buttons button')].map(button=>button.getBoundingClientRect()); const details=row.querySelector('.source-details').getBoundingClientRect(); const url=row.querySelector('.url').getBoundingClientRect(); return { stacked:buttons.every((r,i)=>!i || r.top>=buttons[i-1].bottom+4), detailsWidth:details.width, urlWidth:url.width, withinPage:row.getBoundingClientRect().right<=innerWidth };})()";
  const desktop = await chrome.evaluate(geometry);
  assert.equal(desktop.stacked, true, "All four source actions must appear on separate lines");
  assert.ok(desktop.urlWidth >= 160, "Playlist URL must retain a readable column");
  assert.equal(desktop.withinPage, true);

  await chrome.send("Emulation.setDeviceMetricsOverride",
    {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
  const mobile = await chrome.evaluate(geometry);
  assert.equal(mobile.stacked, true);
  assert.ok(mobile.urlWidth >= 200, "On mobile, the URL gets the full source row");
  assert.equal(mobile.withinPage, true);
  assert.deepEqual(chrome.errors, []);
});


test("real browser: Catalogue split layout, local scope, result slider and Select", {timeout: 60000}, async t => {
  const chrome = await browser(t); if (!chrome) return;
  const data = fixtures();
  const id = "11111111-1111-4111-8111-111111111111";
  data.catalogueSearch = [
    {kind:"artist", id, name:"Creo"},
    ...Array.from({length:65}, (_, i) => ({kind:"artist",
      id:`00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, name:`Other Creo ${i}`}))
  ];
  data.catalogueEntity = {entity:{name:"Creo", data:{name:"Creo"}}, scopes:[], relations:[], tracks:[]};
  const origin = await fixtureServer(t, data);
  await chrome.send("Emulation.setDeviceMetricsOverride",
    {width: 1280, height: 700, deviceScaleFactor: 1, mobile: false});
  await chrome.send("Page.navigate", {url: origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin'; document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=catalogue]').click()");
  await chrome.until("document.querySelector('#catalogueSearchForm') && !document.querySelector('#catalogueLocalOnly').disabled");
  const desktop = await chrome.evaluate(`(() => {
    const a=document.querySelector('.catalogue-search-card').getBoundingClientRect();
    const b=document.querySelector('.catalogue-selection-card').getBoundingClientRect();
    const search=document.querySelector('#catalogueCachedSearch').getBoundingClientRect();
    const online=document.querySelector('#catalogueOnlineSearch').getBoundingClientRect();
    return {
      columns: a.right <= b.left && Math.abs(a.top-b.top)<5,
      stacked: online.top >= search.bottom+4,
      equalWidth: Math.abs(search.width-online.width) < 1,
      equalColor: getComputedStyle(document.querySelector('#catalogueCachedSearch')).backgroundColor ===
        getComputedStyle(document.querySelector('#catalogueOnlineSearch')).backgroundColor,
      localChecked: document.querySelector('#catalogueLocalOnly').checked
    };
  })()`);
  assert.deepEqual(desktop, {columns:true,stacked:true,equalWidth:true,equalColor:true,localChecked:true});

  await chrome.evaluate("document.querySelector('#catalogueQuery').value='Creo'; document.querySelector('#catalogueSearchForm').requestSubmit()");
  await chrome.until("document.querySelectorAll('#catalogueResults .catalogue-entry').length === 66");
  const results = await chrome.evaluate(`(() => {
    const pane=document.querySelector('#catalogueResults');
    return {max:getComputedStyle(pane).maxHeight, scrollable:pane.scrollHeight>pane.clientHeight,
      first:pane.querySelector('button').textContent};
  })()`);
  assert.equal(results.max, "360px");
  assert.equal(results.scrollable, true);
  assert.equal(results.first, "Select");
  assert.ok(data.reads.some(s => s.startsWith('/api/catalogue/search?') && s.includes('local_only=true')));
  await chrome.evaluate(`(() => {const slider=document.querySelector('#catalogueResultsHeight'); slider.value="240";
    slider.dispatchEvent(new Event('input', {bubbles:true}));})()`);
  assert.equal(await chrome.evaluate("getComputedStyle(document.querySelector('#catalogueResults')).maxHeight"), "240px");
  assert.equal(await chrome.evaluate("document.querySelector('#catalogueResultsHeightValue').textContent"), "240 px");

  await chrome.evaluate("document.querySelector('#catalogueResults button').click()");
  await chrome.until("document.querySelector('#catalogueDetail h4')?.textContent === 'Creo'");
  assert.match(await chrome.evaluate("document.querySelector('#catalogueStatus').textContent"), /Selected Creo/);
  await chrome.evaluate("document.querySelector('#catalogueLocalOnly').click()");
  await chrome.until("document.querySelector('#catalogueStatus').textContent.includes('public catalogue')");
  assert.ok(data.reads.some(s => s.startsWith('/api/catalogue/search?') && s.includes('local_only=false')));

  await chrome.send("Emulation.setDeviceMetricsOverride",
    {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
  const mobile = await chrome.evaluate(`(() => {
    const left=document.querySelector('.catalogue-search-card').getBoundingClientRect();
    const right=document.querySelector('.catalogue-selection-card').getBoundingClientRect();
    return {stacked:right.top >= left.bottom-1, withinPage:left.right <= innerWidth+1 &&
       right.right <= innerWidth+1, scroller:getComputedStyle(document.querySelector('#catalogueResults')).maxHeight};
  })()`);
  assert.deepEqual(mobile, {stacked:true, withinPage:true, scroller:"240px"});
  assert.deepEqual(chrome.errors, []);
});


test("real browser: Language reviews shared names one by one without a canary or bulk controls", {timeout:60000}, async t => {
  const chrome = await browser(t); if (!chrome) return;
  const data = fixtures();
  data.languageScan = {state:"idle"};
  data.languageChanges = [
    {id:"artist-one", kind:"artist", before:"西木康智", after:"Yasunori Nishiki", track_count:42, status:"waiting", revision:"v1"},
    {id:"album-one", kind:"album", before:"原題", after:"English album", track_count:12, status:"waiting", revision:"v2"},
    {id:"title-one", kind:"title", before:"踊子プリムロゼのテーマ", after:"Primrose, the Dancer", track_count:1, status:"waiting", revision:"v3"},
  ];
  for (const item of data.languageChanges) item.track = {
    title: "Representative track " + item.id,
    artist: "Composer",
    thumbnail_url: "/api/tracks/track-1/artwork/current/image?user_id=admin&thumbnail=true",
    source_url: "https://www.youtube.com/watch?v=abcdefghijk",
    musicbrainz_url: "https://musicbrainz.org/recording/11111111-1111-4111-8111-111111111111",
  };
  const origin = await fixtureServer(t, data);
  await chrome.send("Emulation.setDeviceMetricsOverride", {width:1280,height:900,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate", {url:origin + "/libraries/admin/catalogue/language"});
  await chrome.until("document.querySelectorAll('#languageChangesList .language-change-row').length===3 && !document.querySelector('#languageRefresh').disabled");
  assert.equal(await chrome.evaluate("document.querySelector('#cataloguePanel #languageStatusFilter') !== null"), true);
  assert.equal(await chrome.evaluate("document.querySelector('#languageStatusFilter').value"), "waiting");
  assert.match(await chrome.evaluate("document.querySelector('[data-change-id=artist-one]').textContent"), /Artist42 tracks.*西木康智.*Yasunori Nishiki/);
  assert.match(await chrome.evaluate("document.querySelector('[data-change-id=album-one]').textContent"), /Album12 tracks/);
  assert.match(await chrome.evaluate("document.querySelector('[data-change-id=title-one]').textContent"), /Title1 track/);
  assert.match(await chrome.evaluate("document.querySelector('[data-change-id=title-one] .language-track-name').textContent"), /Representative track title-one.*Composer/);
  assert.equal(await chrome.evaluate("document.querySelector('[data-change-id=title-one] .language-track-artist').textContent"), "Composer");
  assert.deepEqual(await chrome.evaluate(`Array.from(document.querySelectorAll('[data-change-id=artist-one] .language-track-links a')).map(a=>[a.textContent,a.href,a.target])`), [
    ["Source","https://www.youtube.com/watch?v=abcdefghijk","_blank"],
    ["MusicBrainz","https://musicbrainz.org/recording/11111111-1111-4111-8111-111111111111","_blank"]
  ]);
  assert.equal(await chrome.evaluate("Array.from(document.querySelectorAll('.language-track-cover')).every(el=>el.offsetWidth===48 && el.offsetHeight===48)"), true);
  assert.equal(await chrome.evaluate("document.querySelectorAll('#catalogueLanguagePanel input[type=checkbox],#languageCanary,#languageBulk,#languageChangeAll,#languageScope,#languageVerify').length"), 0);
  assert.equal(data.writes.filter(x => x.path.endsWith('/decision')).length, 0);
  assert.ok(data.writes.some(x => x.path === "/api/catalogue/language-changes/refresh" && x.body.user_id === "admin"));
  await chrome.evaluate("document.querySelector('[data-change-id=artist-one] [data-action=approve]').click()");
  await chrome.until("document.querySelectorAll('#languageChangesList .language-change-row').length===2");
  const approved = data.writes.find(x => x.path === "/api/catalogue/language-changes/artist-one/decision");
  assert.deepEqual(approved.body, {user_id:"admin", revision:"v1", action:"approve"});
  await chrome.evaluate("document.querySelector('[data-change-id=album-one] [data-action=reject]').click()");
  await chrome.until("document.querySelectorAll('#languageChangesList .language-change-row').length===1");
  assert.equal(await chrome.evaluate("document.querySelector('#languageChangesList .language-change-row').dataset.changeId"), "title-one");
  await chrome.evaluate("document.querySelector('#languageStatusFilter').value='not_approved'; document.querySelector('#languageStatusFilter').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelector('[data-change-id=album-one]')");
  assert.match(await chrome.evaluate("document.querySelector('#languageChangesList').textContent"), /Not approved/);
  assert.equal(await chrome.evaluate("new URL(location.href).searchParams.get('status')"), "not_approved");
  await chrome.send("Emulation.setDeviceMetricsOverride", {width:390,height:844,deviceScaleFactor:1,mobile:true});
  assert.equal(await chrome.evaluate("document.documentElement.scrollWidth<=innerWidth+1"), true);
  assert.equal(await chrome.evaluate("document.querySelector('.language-change-row').getBoundingClientRect().right<=innerWidth+1"), true);
  assert.deepEqual(chrome.errors, []);
});


test("real browser: Language pagination and filters survive browser Back without loading the whole list", {timeout:60000}, async t => {
  const chrome = await browser(t); if (!chrome) return;
  const data = fixtures();
  data.languageChanges = Array.from({length:104}, (_, i) => ({id:"title-"+i, kind:"title",
    before:"Original title "+i, after:"English title "+i, track_count:1, status:"waiting", revision:"v"+i}));
  const origin = await fixtureServer(t, data);
  await chrome.send("Page.navigate", {url:origin + "/libraries/admin/catalogue/language"});
  await chrome.until("document.querySelectorAll('#languageChangesList .language-change-row').length===50 && !document.querySelector('#languageNext').disabled");
  assert.equal(await chrome.evaluate("document.querySelector('#languagePage').textContent"), "Page 1 of 3");
  await chrome.evaluate("document.querySelector('#languageNext').click()");
  await chrome.until("document.querySelector('#languagePage').textContent==='Page 2 of 3' && !document.querySelector('#languageNext').disabled");
  assert.equal(await chrome.evaluate("document.querySelector('#languageChangesList .language-change-row').dataset.changeId"), "title-50");
  assert.equal(await chrome.evaluate("document.querySelectorAll('#languageChangesList .language-change-row').length"), 50);
  await chrome.evaluate("document.querySelector('#languageNext').click()");
  await chrome.until("document.querySelector('#languagePage').textContent==='Page 3 of 3' && document.querySelectorAll('#languageChangesList .language-change-row').length===4");
  assert.equal(await chrome.evaluate("new URL(location.href).searchParams.get('page')"), "3");
  await chrome.evaluate("document.querySelector('#languagePageSize').value='25'; document.querySelector('#languagePageSize').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelector('#languagePage').textContent==='Page 1 of 5' && document.querySelectorAll('#languageChangesList .language-change-row').length===25");
  assert.equal(await chrome.evaluate("new URL(location.href).searchParams.get('page_size')"), "25");
  await chrome.evaluate("document.querySelector('#languageQuery').value='English title 103'; document.querySelector('#languageFilterForm').requestSubmit()");
  await chrome.until("document.querySelectorAll('#languageChangesList .language-change-row').length===1 && document.querySelector('[data-change-id=title-103]')");
  await chrome.evaluate("history.back()");
  await chrome.until("document.querySelector('#languageQuery').value==='' && document.querySelectorAll('#languageChangesList .language-change-row').length===25");
  assert.equal(await chrome.evaluate("document.querySelector('#languagePageSize').value"), "25");
  assert.ok(data.reads.some(path => path.startsWith('/api/catalogue/language-changes?') && new URL(path, origin).searchParams.get('page') === '3'));
  await chrome.send("Page.navigate", {url:origin + "/libraries/admin/catalogue/language?page=99"});
  await chrome.until("document.querySelector('#languagePage').textContent==='Page 3 of 3' && new URL(location.href).searchParams.get('page')==='3'");
  assert.equal(data.writes.length, 0, "Paging/searching an existing review never starts tagging or a rescan");
  assert.deepEqual(chrome.errors, []);
});


test("real browser: Approval shows native characters and English aliases in both Beets and MusicBrainz tables", {timeout:60000}, async t => {
  const chrome=await browser(t); if (!chrome) return;
  const data=fixtures();
  const id="11111111-1111-4111-8111-111111111111";
  data.tracks[0].choices[0].title="Melody of Oaths";
  data.tracks[0].choices[0].artist="Kenichiro Suehiro";
  data.recordingNames={
    [id]:{id,title:"誓いの旋律",preferred_title:"Melody of Oaths",artist:"末廣健一郎"}
  };
  data.searchResults=[{
    id:"22222222-2222-4222-8222-222222222222",
    title:"踊子プリムロゼのテーマ",preferred_title:"Primrose, the Dancer",
    artist:"西木康智",preferred_artist:"Yasunori Nishiki",length_ms:200000,releases:[]
  }];
  const origin=await fixtureServer(t,data);
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1200,height:900,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("document.querySelector('#metadataSuggestions .approval-english-alias') && document.querySelectorAll('#mbResults tbody tr').length===1");

  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-name a').textContent"),"誓いの旋律");
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-name small').textContent"),"English: Melody of Oaths");
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-artist').textContent.includes('末廣健一郎')"),true);
  assert.match(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-artist small').textContent"),/Kenichiro Suehiro/);
  assert.equal(await chrome.evaluate("document.querySelector('#mbResults .approval-track a').textContent"),"踊子プリムロゼのテーマ");
  assert.equal(await chrome.evaluate("document.querySelector('#mbResults .approval-track .approval-english-alias').textContent"),"English: Primrose, the Dancer");
  assert.match(await chrome.evaluate("document.querySelector('#mbResults tbody td.approval-artist').textContent"),/西木康智/);
  assert.match(await chrome.evaluate("document.querySelector('#mbResults tbody td.approval-artist .approval-english-alias').textContent"),/Yasunori Nishiki/);
  assert.ok(data.reads.some(x=>x.startsWith("/api/musicbrainz/approval-names?")));
  assert.equal(data.reads.some(x=>x.startsWith("/api/musicbrainz/recording-names?")), false,
    "Approval must never launch per-row provider lookups");
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: Language keeps rejected decisions separate from failed processing and retries one change", {timeout:60000}, async t => {
  const chrome = await browser(t); if (!chrome) return;
  const data = fixtures();
  data.languageChanges = [
    {id:"failed-one", kind:"album", before:"原題", after:"Album", track_count:7, status:"failed", error:"Audio file is unavailable", revision:"v1"},
    {id:"rejected-one", kind:"title", before:"曲", after:"Song", track_count:1, status:"not_approved", revision:"v2"},
    {id:"approved-one", kind:"artist", before:"作者", after:"Artist", track_count:15, status:"approved", revision:"v3"},
  ];
  const origin = await fixtureServer(t, data);
  await chrome.send("Page.navigate", {url:origin + "/libraries/admin/catalogue/language?status=failed"});
  await chrome.until("document.querySelector('[data-change-id=failed-one] [data-action=retry]')");
  assert.equal(await chrome.evaluate("document.querySelectorAll('#languageChangesList .language-change-row').length"), 1);
  assert.match(await chrome.evaluate("document.querySelector('#languageChangesList').textContent"), /Audio file is unavailable/);
  assert.equal(await chrome.evaluate("document.querySelectorAll('#languageChangesList button').length"), 1);
  await chrome.evaluate("document.querySelector('[data-action=retry]').click()");
  await chrome.until("document.querySelector('#languageChangesList .language-empty')");
  assert.deepEqual(data.writes.find(x => x.path.endsWith('/failed-one/decision')).body,
    {user_id:"admin", revision:"v1", action:"retry"});
  await chrome.evaluate("document.querySelector('#languageStatusFilter').value='not_approved'; document.querySelector('#languageStatusFilter').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelector('[data-change-id=rejected-one] [data-action=approve]')");
  assert.equal(await chrome.evaluate("document.querySelector('#languageChangesList [data-action=retry]')===null"), true);
  await chrome.evaluate("document.querySelector('#languageStatusFilter').value='approved'; document.querySelector('#languageStatusFilter').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelector('[data-change-id=approved-one]')");
  assert.equal(await chrome.evaluate("document.querySelectorAll('#languageChangesList button').length"), 0);
  assert.deepEqual(chrome.errors, []);
});


test("real browser: sparse MusicBrainz search adds English under Japanese only after exact-ID lookup", {timeout:60000}, async t => {
  const chrome=await browser(t); if (!chrome) return;
  const data=fixtures();
  const rid="22222222-2222-4222-8222-222222222222";
  const aid="11111111-1111-4111-8111-111111111111";
  data.searchResults=[{id:rid,title:"踊子プリムロゼのテーマ",artist:"西木康智",length_ms:200000,releases:[]}];
  data.recordingNames={[rid]:{
    id:rid,title:"踊子プリムロゼのテーマ",preferred_title:"Primrose, the Dancer",
    artist:"西木康智",preferred_artist:"Yasunori Nishiki",
  }};
  data.artistNames={[aid]:{id:aid,name:"西木康智",preferred_name:"Yasunori Nishiki"}};
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("document.querySelector('#mbResults .approval-search-recording-name .approval-english-alias')");
  assert.equal(await chrome.evaluate("document.querySelector('#mbResults .approval-search-recording-name a').textContent"),"踊子プリムロゼのテーマ");
  assert.equal(await chrome.evaluate("document.querySelector('#mbResults .approval-search-recording-name .approval-english-alias').textContent"),"English: Primrose, the Dancer");
  assert.equal(await chrome.evaluate("document.querySelector('#mbResults .approval-search-recording-artist strong').textContent"),"西木康智");
  assert.equal(await chrome.evaluate("document.querySelector('#mbResults .approval-search-recording-artist .approval-english-alias').textContent"),"English: Yasunori Nishiki");
  assert.ok(data.reads.some(s=>s.includes("/api/musicbrainz/approval-names?")&&s.includes(rid)));
  data.searchResults=[{id:aid,name:"西木康智",country:"JP",type:"Person",aliases:[]}];
  await chrome.evaluate("document.querySelector('#mbEntity').value='artist'; document.querySelector('#mbEntity').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelector('#mbResults .approval-search-artist-name .approval-english-alias')");
  assert.equal(await chrome.evaluate("document.querySelector('#mbResults .approval-search-artist-name a').textContent"),"西木康智");
  assert.equal(await chrome.evaluate("document.querySelector('#mbResults .approval-search-artist-name .approval-english-alias').textContent"),"English: Yasunori Nishiki");
  assert.ok(data.reads.some(s=>s.includes("/api/musicbrainz/approval-names?")&&s.includes(aid)));
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: all twenty search candidates hydrate with one local request and no provider fan-out", {timeout:60000}, async t => {
  const chrome=await browser(t); if(!chrome)return;
  const data=fixtures(), matches={};
  const identity = i => "12345678-1234-4234-8234-" + String(i+1).padStart(12,"0");
  data.searchResults=Array.from({length:20},(_,i)=>({
    id:identity(i), title:"Original 日本語 "+i, artist:"光田康典",
    length_ms:200000, artists:[],
  }));
  data.recordingNames={};
  for(let i=0;i<20;i++) data.recordingNames[identity(i)]={
    id:identity(i), title:"Original 日本語 "+i, preferred_title:"English Title "+i,
    artist:"光田康典", preferred_artist:"Yasunori Mitsuda",
  };
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("document.querySelectorAll('#mbResults tbody tr .approval-search-recording-name .approval-english-alias').length===20");
  assert.equal(await chrome.evaluate("document.querySelectorAll('#mbResults tbody tr').length"),20);
  assert.equal(await chrome.evaluate("document.querySelectorAll('#mbResults tbody tr .approval-search-recording-artist .approval-english-alias').length"),20);
  const requests=data.reads.filter(x=>x.startsWith("/api/musicbrainz/approval-names?"));
  assert.ok(requests.length<=3,"No request per candidate");
  assert.ok(requests.some(x=>x.includes(identity(19))),"The last candidate must be hydrated");
  assert.equal(data.reads.filter(x=>x.startsWith("/api/musicbrainz/recording-names?")||
                                     x.startsWith("/api/musicbrainz/artist-names?")).length,0);
  await chrome.evaluate("document.querySelector('[data-tab=catalogue]').click(); document.querySelector('[data-catalogue-tab=cache]').click()");
  await chrome.until("document.querySelector('#approvalCacheCompleted').textContent.includes('120 / 1,920')");
  assert.match(await chrome.evaluate("document.querySelector('#approvalPrefetchStatus').textContent"),/624 waiting tracks/);
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: queued searches resolve asynchronously without blocking Beets matches", {timeout:60000}, async t => {
  const chrome=await browser(t); if(!chrome)return;
  const data=fixtures();
  data.searchPending=true;
  data.searchResults=[{id:"22222222-2222-4222-8222-222222222222",
    title:"MusicBrainz title",artist:"Japanese Artist",length_ms:200000,releases:[]}];
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value === ''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("document.querySelector('#mbStatus').textContent.includes('background')");
  assert.equal(await chrome.evaluate("document.querySelectorAll('#metadataSuggestions > tr').length"),1);
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions > tr button').disabled"),false);
  data.searchPending=false;
  await chrome.until("document.querySelectorAll('#mbResults tbody tr').length===1");
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: Catalogue cache synchronization shows progress and safe cleanup", {timeout:60000}, async t => {
  const chrome=await browser(t); if(!chrome)return;
  const data=fixtures();
  data.catalogueProgress={
    counts:{COMPLETE:72,PENDING:18,RUNNING:2},active:[],
    album_cache:{complete:60,pending:17,deferred:4,running:2,total:79,cached_tracklists:123}
  };
  const origin=await fixtureServer(t,data);
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1200,height:900,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value===''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=catalogue]').click(); document.querySelector('[data-catalogue-tab=cache]').click()");
  await chrome.until("document.querySelector('#approvalCacheQueue').textContent.includes('1,800 / 1,920')");
  assert.match(await chrome.evaluate("document.querySelector('#approvalCacheCompleted').textContent"),/120 \/ 1,920/);
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheDeferred').textContent"),"77");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheSize').textContent"),"1.0 MiB");
  assert.match(await chrome.evaluate("document.querySelector('#approvalCacheDetail').textContent"),/8\.0 MiB/);
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheProgress').value"),120);
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheProgress').max"),1920);
  await chrome.until("document.querySelector('#catalogueAlbumCacheBar').value===60");
  assert.equal(await chrome.evaluate("document.querySelector('#catalogueAlbumCacheBar').max"),79);
  assert.match(await chrome.evaluate("document.querySelector('#catalogueAlbumCacheStatus').textContent"),/17 queued \(4 deferred\)/);
  assert.match(await chrome.evaluate("document.querySelector('#catalogueAlbumCacheStatus').textContent"),/123 release tracklists cached/);
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheClean').disabled"),false);
   assert.equal(await chrome.evaluate("document.querySelector('#catalogueRefreshProgress,#catalogueIndexLibrary')"),null);
   assert.match(await chrome.evaluate("document.querySelector('.cache-explanation').textContent"),/discovered metadata tasks/);
   await chrome.evaluate("document.querySelector('#cacheMaintenance summary').click()");
   await chrome.evaluate("document.querySelector('#approvalCacheClean').click()");
  await chrome.until("!document.querySelector('#approvalCacheConfirm').hidden");
  assert.match(await chrome.evaluate("document.querySelector('#approvalCacheImpact').textContent"),/42 unused cached items/);
  assert.equal(data.writes.some(x=>x.path==="/api/musicbrainz/approval-prefetch-clean"),false);
  await chrome.evaluate("document.querySelector('#approvalCacheCancel').click()");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheConfirm').hidden"),true);
  await chrome.evaluate("document.querySelector('#approvalCacheClean').click()");
  await chrome.until("!document.querySelector('#approvalCacheConfirm').hidden");
  await chrome.evaluate("document.querySelector('#approvalCacheConfirmButton').click()");
  await chrome.until("document.querySelector('#approvalCacheNotice').textContent.includes('Removed 42')");
  assert.equal(data.writes.filter(x=>x.path==="/api/musicbrainz/approval-prefetch-clean").length,1);
  assert.deepEqual(data.writes.find(x=>x.path==="/api/musicbrainz/approval-prefetch-clean").body,
    {user_id:"admin",confirmed:true});
  await chrome.until("document.querySelector('#approvalCacheQueue').textContent.includes('1,782 / 1,860')");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheClean').disabled"),false);
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: prefetch metrics remain available with no waiting approvals and show provider cooldown", {timeout:60000}, async t => {
  const chrome=await browser(t); if(!chrome)return;
  const data=fixtures();
  data.tracks=[];
  data.prefetchStatus={background:true,waiting_tracks:0,cached:12,cache_entries:12,
    completed:12,queued:30,total:42,deferred:10,due:20,running:0,
    cache_bytes:2097152,catalogue_db_bytes:6291456,cooldown_seconds:52};
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value===''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=catalogue]').click(); document.querySelector('[data-catalogue-tab=cache]').click()");
  await chrome.until("document.querySelector('#approvalCacheQueue').textContent.includes('30 / 42')");
  assert.match(await chrome.evaluate("document.querySelector('#approvalPrefetchStatus').textContent"),/paused for 52s/);
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheSize').textContent"),"2.0 MiB");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalCacheClean').disabled"),false);
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: Japanese official title shows verified pseudo-release English line and delayed albums appear", {timeout:60000},async t=>{
  const chrome=await browser(t); if(!chrome)return;
  const data=fixtures();
  const rid="b6173a0d-5ec7-44aa-bfe6-475d5fd5d9c2";
  const release="bedbc15a-1e5c-4aa6-ae90-24c0b78c1f3a";
  data.tracks[0].title="運命に囚われし者たち";
  data.tracks[0].choices=[{...data.tracks[0].choices[0],
    mbid:rid,title:"運命に囚われし者たち",artist:"Yasunori Mitsuda & Millennial Fair"}];
  data.recordingNames={[rid]:{
    id:rid,title:"運命に囚われし者たち",preferred_title:"Bound by Fate",
    preferred_title_source:"pseudo_release",preferred_title_release_id:release,
    preferred_title_language:"eng",artist:"Yasunori Mitsuda & Millennial Fair",
  }};
  data.searchResults=[{id:rid,title:"運命に囚われし者たち",
    artist:"Yasunori Mitsuda & Millennial Fair",length_ms:212000,releases:[]}];
  data.releasePending={[rid]:true};
  data.releaseResults={[rid]:{
    recording_id:rid,releases:[
      {id:release,title:"CHRONO CROSS 20th Anniversary Live Tour",
        status:"Pseudo-Release",date:"2020-06-24"},
    ],page:1,total:1,
  }};
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value===''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("document.querySelector('#metadataSuggestions .approval-recording-name .approval-english-alias')");
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-name a').textContent"),
    "運命に囚われし者たち");
  assert.match(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-name .approval-english-alias').textContent"),
    /English \(pseudo-release\): Bound by Fate/);
  assert.ok((await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-name .approval-english-alias a').href")).endsWith("/release/"+release));
  await chrome.until("document.querySelector('#mbResults .approval-search-recording-name .approval-english-alias')");
  assert.match(await chrome.evaluate("document.querySelector('#mbResults .approval-search-recording-name .approval-english-alias').textContent"),
    /English \(pseudo-release\): Bound by Fate/);
  await chrome.until("document.querySelector('#metadataSuggestions .approval-edition-picker p')?.textContent.includes('background')");
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-edition-picker p').textContent.includes('No release options cached yet')"),false);
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions button').disabled"),false);
  data.releasePending[rid]=false;
  await chrome.until("document.querySelector('#metadataSuggestions .approval-edition-picker summary')?.textContent.includes('(1)')");
  assert.match(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-edition-picker').textContent"),/CHRONO CROSS 20th Anniversary/);
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions button').disabled"),false);
  assert.ok(data.reads.filter(s=>s.startsWith("/api/musicbrainz/releases?")&&s.includes(rid)).length>=2);
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: Approval shows official-release English track beneath canonical CJK recording", {timeout:60000}, async t=>{
  const chrome=await browser(t); if(!chrome)return;
  const data=fixtures();
  const rid="1f245767-ed69-4753-8992-c64eab34ce35";
  const release="342888a1-9244-4d5c-8316-1f7162dd27f4";
  data.tracks[0].title="未始的供献颂";
  data.tracks[0].choices=[{...data.tracks[0].choices[0],
    mbid:rid,title:"未始的供献颂",artist:"HOYO‐MiX"}];
  data.recordingNames={[rid]:{
    id:rid,title:"未始的供献颂",preferred_title:"Offertorium of Fortuitum",
    preferred_title_source:"official_release",preferred_title_release_id:release,
    preferred_title_language:"eng",artist:"HOYO‐MiX",
  }};
  data.searchResults=[{id:rid,title:"未始的供献颂",artist:"HOYO‐MiX",releases:[]}];
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]')");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("document.querySelector('#metadataSuggestions .approval-recording-name .approval-english-alias')");
  assert.equal(await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-name a').textContent"),"未始的供献颂");
  assert.ok((await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-name .approval-english-alias').textContent"))
    .includes("English (official release): Offertorium of Fortuitum"));
  assert.ok((await chrome.evaluate("document.querySelector('#metadataSuggestions .approval-recording-name .approval-english-alias a').href")).endsWith("/release/"+release));
  assert.equal(data.writes.length,0,"Showing translated name must not approve or retag a track");
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: Graph canvas loads with strict CSP, switches layers and supports node selection", {timeout:60000}, async t => {
  const chrome = await browser(t); if (!chrome) return;
  const data = fixtures(); data.strictCsp = true;
  data.graph = {
    nodes: [
      {id:"artist:a",kind:"artist",label:"Artist A",owned:false},
      {id:"recording:r",kind:"recording",label:"Recording R",owned:true},
      {id:"artist:b",kind:"artist",label:"Artist B",owned:false},
    ],
    edges: [
      {source:"artist:a",target:"recording:r",relation:"artist-credit"},
      {source:"recording:r",target:"artist:b",relation:"artist-credit"},
    ],
    owned_recording_count:1,total_nodes:5,max_selectable_nodes:5,truncated:true
  };
  const origin = await fixtureServer(t,data);
  await chrome.send("Page.addScriptToEvaluateOnNewDocument",{source:
    "window.styleViolations=[];document.addEventListener('securitypolicyviolation',event=>{if(event.effectiveDirective.startsWith('style-src'))window.styleViolations.push(event.violatedDirective);});"});
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1280,height:900,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value===''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===1");
  await chrome.evaluate("document.querySelector('[data-tab=graph]').click()");
  await chrome.until("document.querySelector('#graphCanvas canvas') && document.querySelector('#graphStatus').textContent.includes('3 nodes')");
  assert.equal(await chrome.evaluate("typeof window.ForceGraph"),"function");
  assert.equal(await chrome.evaluate("document.querySelector('#graphCanvas').getBoundingClientRect().width>300"),true);
  assert.equal(await chrome.evaluate("Array.from(document.styleSheets).some(sheet=>sheet.href?.includes('force-graph.css'))"),true);
  await chrome.evaluate("document.querySelector('#graphLayout').value='layers';document.querySelector('#graphLayout').dispatchEvent(new Event('change'))");
  await chrome.evaluate("const picker=document.querySelector('#graphNodeSelect');picker.value='artist:b';picker.dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelector('#graphDetails').textContent.includes('Artist B')");
  assert.equal(await chrome.evaluate("document.querySelector('#graphLimit').max"),"5");
  assert.equal(await chrome.evaluate("document.querySelector('#graphLimit').value"),"5");
  assert.match(await chrome.evaluate("document.querySelector('#graphTotal').textContent"),/5 available/);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.graph-legend-item').length"),6);
  assert.equal(await chrome.evaluate("document.querySelector('#graphZoomIn,#graphZoomOut')"),null);
  await chrome.evaluate("document.querySelector('#graphRepelForce').value='11';document.querySelector('#graphRepelForce').dispatchEvent(new Event('input'))");
  assert.equal(await chrome.evaluate("document.querySelector('#graphRepelValue').textContent"),"11.0");
  await chrome.evaluate("document.querySelector('#graphZoomReset').click()");
  await chrome.screenshot("graph-physics-canvas");
  const count=data.reads.filter(path=>path.startsWith("/api/catalogue/graph?")).length;
  // The selected graph node is now a direct URL. A reload refetches that
  // exact neighborhood instead of silently displaying an unrelated snapshot.
  assert.equal(await chrome.evaluate("location.pathname"),"/libraries/admin/graph/artist/b");
  await chrome.send("Page.reload",{ignoreCache:true});
  await chrome.until("document.querySelector('#user')?.value==='admin' && document.querySelector('#graphStatus')?.textContent.includes('3 nodes')");
  assert.equal(data.reads.filter(path=>path.startsWith("/api/catalogue/graph?")).length,count+1);
  assert.equal(await chrome.evaluate("document.querySelector('#graphRepelForce').value"),"11");
  assert.equal(await chrome.evaluate("document.querySelector('#graphLayout').value"),"layers");
  assert.equal(await chrome.evaluate("document.querySelector('#graphNodeSelect').value"),"artist:b");
  assert.deepEqual(await chrome.evaluate("window.styleViolations"),[]);
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: failed MusicBrainz prefetch dropdown retries one request without duplicates", {timeout:60000}, async t => {
  const chrome = await browser(t); if (!chrome) return;
  const data = fixtures();data.strictCsp = true;
  data.prefetchStatus = {background:true,waiting_tracks:2,cached:10,cache_entries:10,
    completed:10,queued:4,total:16,deferred:1,due:3,running:0,failed:2,tail_queued:1,
    cache_bytes:9000,catalogue_db_bytes:55000,cooldown_seconds:0};
  data.failedJobs = [
    {job_id:"a".repeat(32),kind:"releases",label:"Releases · 11111111-1111-4111-8111-111111111111",
     attempts:6,last_error:"MusicBrainz releases returned HTTP 404"},
    {job_id:"b".repeat(32),kind:"search",label:"Search request #abcdef1234",
     attempts:6,last_error:"MusicBrainz search returned HTTP 503"}
  ];
  const origin = await fixtureServer(t,data);
  await chrome.send("Page.addScriptToEvaluateOnNewDocument",{source:
    "window.styleViolations=[];document.addEventListener('securitypolicyviolation',event=>{if(event.effectiveDirective.startsWith('style-src'))window.styleViolations.push(event.violatedDirective);});"});
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1280,height:900,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]') && document.querySelector('#user').value===''");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===1");
  await chrome.evaluate("document.querySelector('[data-tab=catalogue]').click(); document.querySelector('[data-catalogue-tab=cache]').click()");
  await chrome.until("document.querySelector('#approvalFailedCount').textContent==='2'");
  assert.equal(await chrome.evaluate("document.querySelector('#approvalFailedSection').open"),false);
  await chrome.evaluate("document.querySelector('#approvalFailedSection > summary').click()");
  await chrome.until("document.querySelectorAll('#approvalFailedList .approval-failed-row').length===2");
  assert.equal(await chrome.evaluate("document.querySelectorAll('#approvalFailedList button').length"),2);
  assert.match(await chrome.evaluate("document.querySelector('#approvalFailedList').textContent"),/HTTP 404/);
  assert.match(await chrome.evaluate("document.querySelector('#approvalCacheDetail').textContent"),/1 at the queue tail, 2 disabled/);
  await chrome.evaluate("document.querySelector('#approvalFailedList button').click()");
  await chrome.until("document.querySelectorAll('#approvalFailedList .approval-failed-row').length===1 && document.querySelector('#approvalFailedCount').textContent==='1'");
  assert.equal(data.writes.filter(row=>row.path==="/api/musicbrainz/approval-prefetch-retry").length,1);
  const attempt=data.writes.find(row=>row.path==="/api/musicbrainz/approval-prefetch-retry");
  assert.deepEqual(attempt.body,{user_id:"admin",job_id:"a".repeat(32)});
  assert.match(await chrome.evaluate("document.querySelector('#approvalFailedNotice').textContent"),/requeued at low priority/);
  await chrome.screenshot("catalogue-disabled-prefetch-jobs");
  assert.deepEqual(await chrome.evaluate("window.styleViolations"),[]);
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: six album membership colors, individual checkboxes and Validate dialog", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures();data.strictCsp=true;
  const a="55555555-5555-4555-8555-555555555555",b="66666666-6666-4666-8666-666666666666";
  const ids={
    one:"11111111-1111-4111-8111-111111111111",
    two:"22222222-2222-4222-8222-222222222222",
    three:"33333333-3333-4333-8333-333333333333",
    four:"44444444-4444-4444-8444-444444444444",
    six:"66666666-6666-4666-8666-666666666666",
    remote:"77777777-7777-4777-8777-777777777777"
  };
  const track=(id,name,release,locked=false)=>({
    id,recording_id:ids[id]||"88888888-8888-4888-8888-888888888888",
    display_title:name,original_title:id==="two"?"長い日本語オリジナルタイトル 一号":name,
    english_title:name,current_release_id:release,locked,not_found:false,mbid:ids[id]});
  data.albumSources=[{id:"source-1",title:"Soundtrack source",status:"ACTIVE"}];
  data.albumTracks=[
    track("one","Undertale Song",a),track("two","Deltarune Song",a),
    track("three","Unassigned Song",null),track("four","Cluster-only Song",null),
    track("six","Locked Song",a,true),track("five","Another cluster song",null)
  ];
  data.albumFamilies=[
    {id:"cluster-1",title:"Undertale + Deltarune",ids:["one","two","three","four","six"]},
    {id:"cluster-2",title:"Other Cluster",ids:["five"]}
  ];
  const song=(recording_id,local_track_ids,title,position)=>({
    recording_id,local_track_ids,title,original_title:title,
    english_title:title,medium:1,position});
  data.albumEditions=[
    {id:a,name:"Original Edition",original_title:"原作 サウンドトラック 全曲豪華盤",
     english_title:"Original Edition",complete:true,track_count:2,status:"Official",
     date:"2010",country:"JP",linked_track_count:2,matched_count:2,
     matched_track_ids:["one","two"],tracks:[
       song(ids.one,["one"],"Undertale Song",1),song(ids.two,["two"],"Deltarune Song",2)]},
    {id:b,name:"Expanded Edition",original_title:"拡張版 サウンドトラック 完全版",
     english_title:"Expanded Edition",complete:true,track_count:4,status:"Official",
     date:"2020",country:"JP",linked_track_count:3,matched_count:3,
     matched_track_ids:["two","three","six"],tracks:[
       song(ids.two,["two"],"長い日本語オリジナルタイトル 一号",1),
       song(ids.three,["three"],"Unassigned Song",2),
       song(ids.six,["six"],"Locked Song",3),
       song(ids.remote,[],"Not downloaded from this soundtrack",4)]}
  ];
  data.albumContradictions=[{track_id:"track-1",title:"Review erroneous album",
    album:"Original Edition",release_id:a,locked:false}];
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.addScriptToEvaluateOnNewDocument",{source:
    "window.styleViolations=[];document.addEventListener('securitypolicyviolation',e=>{if(e.effectiveDirective.startsWith('style-src'))window.styleViolations.push(e.violatedDirective);});"});
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]')");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===1");
  await chrome.evaluate("document.querySelector('[data-tab=album]').click()");
  await chrome.until("document.querySelectorAll('.album-cluster-choice').length===2");
  assert.equal(await chrome.evaluate("document.querySelector('#albumEditionUse').disabled"),true,
    "Cannot validate a cluster before choosing an edition");
  assert.equal(await chrome.evaluate("document.querySelector('#albumSelectAll').disabled"),true);
  assert.equal(await chrome.evaluate("[...document.querySelectorAll('#albumMusicList input[type=checkbox]')].every(x=>x.disabled&&!x.checked)"),true,
    "Cannot select local music before choosing an album");
  await chrome.evaluate("document.querySelector('#albumEditionUse').click()");
  assert.equal(await chrome.evaluate("document.querySelector('#albumValidateDialog').open"),false);
  assert.equal(await chrome.evaluate("document.querySelector('#albumPlanTitle')"),null);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-cluster-choice').length"),2);
  await chrome.evaluate("document.querySelector('#albumIncludeAssigned').click()");
  await chrome.until("document.querySelector('#albumClusterSummary').textContent.includes('5 recordings')");
  await chrome.evaluate("(()=>{const el=[...document.querySelectorAll('.album-edition-choice')].find(x=>x.textContent.includes('Expanded Edition'));el.click()})()");
  await chrome.until("document.querySelectorAll('.album-track-comparison').length===6");
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-green').length"),1);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-orange').length"),1);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-gray').length"),1);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-red').length"),1);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-purple').length"),1);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-blue').length"),1);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-red input:checked,.album-music-gray input:checked,.album-music-purple input:checked,.album-music-blue input:checked').length"),0);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-red input:disabled,.album-music-gray input:disabled,.album-music-purple input:disabled,.album-music-blue input:disabled').length"),4);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-green input:checked,.album-music-orange input:checked').length"),2);
  assert.match(await chrome.evaluate("document.querySelector('#albumMusicList').textContent"),/長い日本語オリジナルタイトル/);
  assert.match(await chrome.evaluate("document.querySelector('#albumReleaseList').textContent"),/拡張版 サウンドトラック/);
  assert.equal(await chrome.evaluate("(()=>{const g=document.querySelector('.album-cluster-grid');return g.scrollHeight<=g.clientHeight+1})()"),true,
    "The three columns should scroll internally");
  await chrome.evaluate("document.querySelector('#albumOnlyGreen').click()");
  await chrome.until("document.querySelectorAll('.album-track-comparison').length===1");
  assert.match(await chrome.evaluate("document.querySelector('#albumSelectedTitle').textContent"),/1 hidden by filter/);
  await chrome.evaluate("document.querySelector('#albumEditionUse').click()");
  await chrome.until("document.querySelector('#albumValidateDialog').open");
  assert.match(await chrome.evaluate("document.querySelector('#albumValidateSummary').textContent"),/1 moved from other albums/);
  assert.match(await chrome.evaluate("document.querySelector('#albumValidateSummary').textContent"),/orange moves currently hidden/);
  await chrome.evaluate("document.querySelector('#albumValidateCancel').click()");
  await chrome.evaluate("document.querySelector('#albumOnlyGreen').click()");
  await chrome.until("document.querySelectorAll('.album-track-comparison').length===6");
  await chrome.evaluate("(()=>{const cb=document.querySelector('.album-music-orange input');cb.click()})()");
  await chrome.until("document.querySelector('#albumSelectedTitle').textContent.includes('0 from other albums')");
  await chrome.evaluate("document.querySelector('#albumEditionUse').click()");
  await chrome.until("document.querySelector('#albumValidateDialog').open");
  assert.deepEqual(data.writes.filter(x=>x.path==="/api/albums/plan-preview").at(-1).body.decisions.map(x=>x.track_id),["three"],
    "Only checked recordings are submitted; unselected cluster music stays untouched");
  assert.match(await chrome.evaluate("document.querySelector('#albumValidateSummary').textContent"),/0 moved from other albums/);
  await chrome.evaluate("document.querySelector('#albumValidateCancel').click()");
  await chrome.evaluate("(()=>{const cb=document.querySelector('.album-music-orange input');cb.click()})()");
  await chrome.evaluate("document.querySelector('#albumEditionUse').click()");
  await chrome.until("document.querySelector('#albumValidateDialog').open");
  assert.deepEqual(new Set(data.writes.filter(x=>x.path==="/api/albums/plan-preview").at(-1).body.decisions.map(x=>x.track_id)),
    new Set(["two","three"]),"Confirm includes only checked local recordings, not the whole family");
  await chrome.evaluate("document.querySelector('#albumValidateConfirm').click()");
  await chrome.until("document.querySelector('#albumClusterStatus').textContent.includes('2 reversible album changes queued')");
  assert.equal(data.albumTracks.find(t=>t.id==="one").current_release_id,a);
  assert.equal(data.albumTracks.find(t=>t.id==="two").current_release_id,b);
  assert.equal(data.albumTracks.find(t=>t.id==="three").current_release_id,b);
  assert.equal(data.albumTracks.find(t=>t.id==="six").current_release_id,a);
  assert.equal(data.albumTracks.find(t=>t.id==="four").current_release_id,null);
  assert.equal(await chrome.evaluate("document.querySelector('#albumSelectedTitle a.album-musicbrainz-link').href.includes('musicbrainz.org/release/')"),true);
   assert.equal(await chrome.evaluate("document.querySelector('#albumPrev,#albumNext')"),null);
   await chrome.evaluate("document.querySelectorAll('.album-cluster-choice')[1].click()");
   await chrome.until("document.querySelector('.album-cluster-choice[aria-selected=true]')?.textContent.includes('Other Cluster')");
   await chrome.evaluate("document.querySelectorAll('.album-cluster-choice')[0].click()");
   await chrome.until("document.querySelector('.album-cluster-choice[aria-selected=true]')?.textContent.includes('Undertale')");
   await chrome.evaluate("document.querySelector('#albumClusterSearch').value='Unassigned Song';document.querySelector('#albumClusterSearch').dispatchEvent(new Event('input'))");
   await chrome.until("document.querySelectorAll('.album-cluster-choice').length===1");
  await chrome.evaluate("document.querySelector('#albumPreferenceSource').value='source-1';document.querySelector('#albumPreferenceSource').dispatchEvent(new Event('change'))");
  await chrome.until("!document.querySelector('#albumPreferenceSave').disabled");
  await chrome.evaluate("document.querySelector('#albumPreferredRelease').value='"+b+"';document.querySelector('#albumPreferenceSave').click()");
  await chrome.until("document.querySelector('#albumPreferenceStatus').textContent.includes('preference saved')");
  await chrome.evaluate("document.querySelector('[data-tab=catalogue]').click(); document.querySelector('[data-catalogue-tab=cache]').click()");
  await chrome.until("document.querySelector('#catalogueContradictionCount').textContent==='1'");
  await chrome.evaluate("document.querySelector('#catalogueContradictions summary').click()");
  await chrome.until("document.querySelectorAll('.catalogue-contradiction-row').length===1");
  await chrome.evaluate("document.querySelector('.catalogue-contradiction-row button').click()");
  await chrome.until("document.querySelector('#detailsDialog')?.open && document.querySelector('.album-track-editor')");
  assert.equal(await chrome.evaluate("document.querySelector('[data-panel=music]').hidden"),false);
  assert.deepEqual(await chrome.evaluate("window.styleViolations"),[]);
  assert.deepEqual(chrome.errors,[]);
  await chrome.screenshot("album-six-state-validation");
});


test("real browser: Music details allows a manual album choice and persistent album lock", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures();data.strictCsp=true;
  const a="55555555-5555-4555-8555-555555555555",b="66666666-6666-4666-8666-666666666666";
  data.tracks[0].release_id=a;
  data.tracks[0].mbid="22222222-2222-4222-8222-222222222222";
  data.tracks[0].operation_state="IDLE";
  data.tracks[0].album_locked=0;
  data.albumTracks=[{id:"track-1",title:data.tracks[0].title,recording_id:data.tracks[0].mbid,
    current_release_id:a,locked:false,not_found:false}];
  data.albumEditions=[{id:b,name:"Correct edition",original_title:"Correct edition",english_title:"Correct edition",
    complete:true,matched_track_ids:["track-1"],matched_count:1,track_count:20}];
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]')");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#tracks tr[data-key]').length===1");
  await chrome.evaluate("document.querySelector('#tracks .action-menu summary').click()");
  await chrome.evaluate("(()=>{const b=[...document.querySelectorAll('#tracks .action-menu button')].find(x=>x.textContent==='Album / lock');b.click()})()");
  await chrome.until("document.querySelector('#detailsDialog')?.open && document.querySelector('.album-track-editor button')");
  await chrome.until("document.querySelector('.album-track-editor').textContent.includes('Album unlocked')");
  await chrome.evaluate("document.querySelector('.album-track-editor button').click()");
  await chrome.until("document.querySelector('.album-track-editor').textContent.includes('Album locked')");
  assert.equal(data.lockStates["track-1"],true);
  await chrome.evaluate("document.querySelector('.album-track-editor input').value='"+b+"';document.querySelector('.album-track-editor form').requestSubmit()");
  await chrome.until("document.querySelector('.album-track-editor').textContent.includes('Unlock the album')");
  assert.equal(data.writes.some(w=>w.path==="/api/albums/plan-apply"),false);
  await chrome.evaluate("document.querySelector('.album-track-editor button').click()");
  await chrome.until("document.querySelector('.album-track-editor').textContent.includes('Album unlocked')");
  await chrome.evaluate("document.querySelector('.album-track-editor form').requestSubmit()");
  await chrome.until("document.querySelector('.album-track-change-preview button')");
  await chrome.evaluate("document.querySelector('.album-track-change-preview button').click()");
  await chrome.until("document.querySelector('.album-track-editor').textContent.includes('album change queued')");
  assert.equal(data.writes.filter(w=>w.path==="/api/albums/plan-apply").length,1);
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: Select all includes alternate recording IDs and manual position overrides", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures(), release="66666666-6666-4666-8666-666666666666";
  const oldA="11111111-1111-4111-8111-111111111111";
  const oldC="33333333-3333-4333-8333-333333333333";
  const oldD="44444444-4444-4444-8444-444444444444";
  const officialA="aaaa1111-1111-4111-8111-111111111111";
  const officialB="bbbb2222-2222-4222-8222-222222222222";
  const officialC="cccc3333-3333-4333-8333-333333333333";
  const officialD="dddd4444-4444-4444-8444-444444444444";
  const make=(id,mbid,title,assigned=null)=>({
    id,mbid,recording_id:mbid,display_title:title,original_title:title,
    english_title:title,current_release_id:assigned,locked:false,not_found:false,
    in_scope:!assigned,
  });
  data.albumTracks=[
    make("first",oldA,"Business as Usual"),
    make("second",officialB,"Black Velvet"),
    make("third",oldC,"Boss La Rosh","55555555-5555-4555-8555-555555555555"),
    make("fourth",oldD,"Untitled local track"),
  ];
  data.albumFamilies=[{id:"family",title:"IM25",ids:["first","second","third","fourth"]}];
  const song=(id,title,pos,alternatives=[])=>({
    recording_id:id,title,original_title:title,english_title:title,medium:1,position:pos,
    possible_local_matches:alternatives.map(t=>({id:t})),local_track_ids:[],
  });
  data.albumEditions=[{
    id:release,name:"IM25",original_title:"IM25",english_title:"IM25",
    complete:true,track_count:4,status:"Official",linked_track_count:4,matched_count:1,
    possible_match_count:2,matched_track_ids:["second"],tracks:[
      song(officialA,"Business as Usual",1,["first"]),
      song(officialB,"Black Velvet",2),
      song(officialC,"Boss La Rosh",3,["third"]),
      song(officialD,"Serious Times",4),
    ]
  }];
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]')");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=album]').click()");
  // The fixture's older mock API still hides assigned copies until this flag.
  await chrome.evaluate("document.querySelector('#albumIncludeAssigned').click()");
  await chrome.until("document.querySelector('#albumClusterSummary').textContent.includes('4 recordings')");
  await chrome.until("document.querySelectorAll('.album-edition-choice').length===1");
  await chrome.evaluate("document.querySelector('.album-edition-choice').click()");
  await chrome.until("document.querySelectorAll('.album-music-candidate').length===2");
  assert.equal(await chrome.evaluate("document.querySelector('.album-recording-alternatives')"),null);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-candidate input:checked').length"),0);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-red input:enabled').length"),0);
  await chrome.evaluate("document.querySelector('#albumSelectAll').click()");
  await chrome.until("document.querySelector('#albumSelectedTitle').textContent.includes('3 selected')");
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-candidate input:checked').length"),2);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-green input:checked').length"),1);
  assert.match(await chrome.evaluate("document.querySelector('#albumMusicContext').textContent"),/2 local candidates/);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-music-purple,.album-music-blue').length"),1);
  await chrome.evaluate("document.querySelector('.album-track-manual-target select').value='"+officialD+"';document.querySelector('.album-track-manual-target select').dispatchEvent(new Event('change',{bubbles:true}))");
  await chrome.until("document.querySelector('#albumSelectedTitle').textContent.includes('4 selected')");
  await chrome.evaluate("document.querySelector('#albumEditionUse').click()");
  await chrome.until("document.querySelector('#albumValidateDialog').open");
  assert.match(await chrome.evaluate("document.querySelector('#albumValidateSummary').textContent"),/3 recording ID changes/);
  const request=data.writes.filter(x=>x.path==="/api/albums/plan-preview").at(-1).body;
  const byId=new Map(request.decisions.map(x=>[x.track_id,x.target_recording_id]));
  assert.equal(byId.get("first"),officialA);
  assert.equal(byId.get("second"),officialB);
  assert.equal(byId.get("third"),officialC);
  assert.equal(byId.get("fourth"),officialD);
  assert.match(await chrome.evaluate("document.querySelector('#albumValidateDetails').textContent"),/Recording MBID/);
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: deep links to an album edition survive reload, selection and Back", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures();
  const family="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  const first="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
  const second="cccccccc-cccc-4ccc-8ccc-cccccccccccc";
  const recording="dddddddd-dddd-4ddd-8ddd-dddddddddddd";
  data.albumTracks=[{id:"owned",mbid:recording,recording_id:recording,
    display_title:"Business as Usual",original_title:"Business as Usual",
    english_title:"Business as Usual",in_scope:true,current_release_id:null,
    locked:false,not_found:false}];
  data.albumFamilies=[{id:family,title:"IM25",ids:["owned"]}];
  const edition=id=>({id,name:"IM25",original_title:"IM25",english_title:"IM25",
    complete:true,track_count:1,status:"Official",linked_track_count:1,matched_count:1,
    matched_track_ids:["owned"],possible_match_count:0,
    tracks:[{recording_id:recording,title:"Business as Usual",
      original_title:"Business as Usual",english_title:"Business as Usual",
      medium:1,position:3,local_track_ids:["owned"],local_copies:[],possible_local_matches:[]}]});
  data.albumEditions=[edition(first),edition(second)];
  const origin=await fixtureServer(t,data);
  const url="/libraries/admin/albums/"+family+"/editions/"+first;
  await chrome.send("Page.navigate",{url:origin+url});
  await chrome.until("document.querySelector('#albumSelectedTitle')?.textContent.includes('IM25') && document.querySelector('#user')?.value==='admin'");
  assert.equal(await chrome.evaluate("location.pathname"),url);
  assert.equal(await chrome.evaluate("document.querySelector('[data-tab=album]').getAttribute('aria-current')"),"page");
  await chrome.evaluate("(()=>{const choices=[...document.querySelectorAll('.album-edition-choice')];choices.find(x=>!x.classList.contains('is-active')).click()})()");
  await chrome.until("location.pathname.endsWith('/editions/"+second+"')");
  await chrome.evaluate("history.back()");
  await chrome.until("location.pathname.endsWith('/editions/"+first+"') && document.querySelector('#albumSelectedTitle')?.textContent.includes('IM25')");
  assert.equal(await chrome.evaluate("document.querySelector('.album-edition-choice.is-active').getAttribute('aria-selected')"),"true");
  await chrome.send("Page.navigate",{url:origin+url});
  await chrome.until("document.querySelector('#albumSelectedTitle')?.textContent.includes('IM25')");
  assert.equal(await chrome.evaluate("location.pathname"),url);
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: direct catalogue, approval, source and music links restore correct items", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures();
  const recording="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
  const source="ffffffff-ffff-4fff-8fff-ffffffffffff";
  data.catalogueEntity={entity:{id:recording,name:"IM25 cached recording",data:{}},
    scopes:[],relations:[],tracks:[]};
  data.sources=[{id:source,user_id:"admin",title:"IM25 playlist",url:"https://youtube.com/playlist?list=abc",
    provider:"youtube",status:"ACTIVE",monitored:true,is_playlist:true}];
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin+"/libraries/admin/catalogue/recording/"+recording});
  await chrome.until("document.querySelector('#catalogueDetail')?.textContent.includes('IM25 cached recording')");
  assert.equal(await chrome.evaluate("state.tab"),"catalogue");
  assert.equal(await chrome.evaluate("location.pathname"),"/libraries/admin/catalogue/recording/"+recording);
  await chrome.send("Page.navigate",{url:origin+"/libraries/admin/approval/track-1"});
  await chrome.until("typeof state!=='undefined' && state.tab==='approval' && document.querySelector('#approvalWorkspace') && !document.querySelector('#approvalWorkspace').hidden");
  assert.equal(await chrome.evaluate("location.pathname"),"/libraries/admin/approval/track-1");
  await chrome.send("Page.navigate",{url:origin+"/libraries/admin/sources/"+source});
  await chrome.until("document.querySelector('.source.is-target')");
  assert.equal(await chrome.evaluate("state.tab"),"sources");
  assert.equal(await chrome.evaluate("location.pathname"),"/libraries/admin/sources/"+source);
  await chrome.send("Page.navigate",{url:origin+"/libraries/admin/music/track-1"});
  await chrome.until("document.querySelector('#detailsDialog')?.open");
  assert.equal(await chrome.evaluate("state.tab"),"music");
  assert.equal(await chrome.evaluate("location.pathname"),"/libraries/admin/music/track-1");
  await chrome.evaluate("document.querySelector('#closeDetails').click()");
  await chrome.until("location.pathname==='/libraries/admin/music'");
  assert.deepEqual(chrome.errors,[]);
});

test("real browser: tab links are real URLs with Back/Forward and library isolation", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures(),origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin+"/libraries/admin/music"});
  await chrome.until("document.querySelector('#user')?.value==='admin' && location.pathname.endsWith('/music')");
  assert.equal(await chrome.evaluate("document.querySelector('[data-tab=album]').getAttribute('href')"),"/libraries/admin/albums");
  await chrome.evaluate("document.querySelector('[data-tab=catalogue]').click()");
  await chrome.until("location.pathname==='/libraries/admin/catalogue'");
  await chrome.evaluate("document.querySelector('[data-tab=help]').click()");
  await chrome.until("location.pathname==='/libraries/admin/help'");
  await chrome.evaluate("history.back()");
  await chrome.until("location.pathname==='/libraries/admin/catalogue' && state.tab==='catalogue'");
  await chrome.evaluate("history.back()");
  await chrome.until("location.pathname==='/libraries/admin/music' && state.tab==='music'");
  await chrome.evaluate("document.querySelector('#user').value='guest';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.until("location.pathname==='/libraries/guest/music'");
  assert.equal(await chrome.evaluate("document.querySelector('[data-tab=album]').getAttribute('href')"),"/libraries/guest/albums");
  await chrome.evaluate("history.back()");
  await chrome.until("location.pathname==='/libraries/admin/music' && document.querySelector('#user').value==='admin'");
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: Help topics keep canonical URLs, selection and scroll through history", {timeout:60000}, async t=>{
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures();
  const origin=await fixtureServer(t,data),base="/libraries/admin/help";
  await chrome.send("Page.navigate",{url:origin+base+"/album"});
  await chrome.until("document.querySelector('#user')?.value==='admin' && document.querySelector('.help-sidebar a[data-topic=album]')?.getAttribute('aria-current')==='location'");
  assert.equal(await chrome.evaluate("location.pathname"),base+"/album");
  assert.equal(await chrome.evaluate("document.querySelector('#help-album').closest('[data-panel]').hidden"),false);
  assert.equal(await chrome.evaluate("document.querySelectorAll('.help-sidebar [aria-current=location]').length"),1);
  await chrome.evaluate("document.querySelector('.help-sidebar a[data-topic=approval]').click()");
  await chrome.until("location.pathname.endsWith('/help/approval') && document.querySelector('.help-sidebar a[data-topic=approval]')?.getAttribute('aria-current')==='location'");
  await chrome.evaluate("history.back()");
  await chrome.until("location.pathname.endsWith('/help/album') && document.querySelector('.help-sidebar a[data-topic=album]')?.getAttribute('aria-current')==='location'");
  await chrome.send("Page.reload",{ignoreCache:true});
  await chrome.until("document.querySelector('#user')?.value==='admin' && document.querySelector('.help-sidebar a[data-topic=album]')?.getAttribute('aria-current')==='location'");
  assert.equal(await chrome.evaluate("document.querySelectorAll('.help-sidebar [aria-current=location]').length"),1);
  assert.deepEqual(await chrome.evaluate("Array.from(document.querySelectorAll('.help-sidebar a')).map(a=>a.dataset.topic)"),HELP_TOPICS);
  await chrome.send("Page.navigate",{url:origin+base+"/not-a-topic"});
  await chrome.until("document.querySelector('#user')?.value==='admin' && document.querySelector('#notice')?.textContent.includes('Unknown Help topic')");
  assert.equal(await chrome.evaluate("document.querySelectorAll('.help-sidebar [aria-current=location]').length"),1);
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: Approval removal requires the shared confirmation form", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures(),origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]')");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=approval]').click()");
  await chrome.until("!document.querySelector('#approvalWorkspace').hidden && !document.querySelector('#approvalRemove').disabled");
  await chrome.evaluate("document.querySelector('#approvalRemove').click()");
  await chrome.until("document.querySelector('#removeDialog').open");
  assert.equal(data.writes.length,0);
  await chrome.evaluate("document.querySelector('#removeChoices input[value=delete_ignore_urls]').click()");
  assert.equal(data.writes.length,0,"Choosing a removal scope must never submit automatically");
  await chrome.evaluate("document.querySelector('#removeSubmit').click()");
  await chrome.until("!document.querySelector('#removeDialog').open");
  assert.equal(data.writes.length,1);
  assert.equal(data.writes[0].path,"/api/tracks/track-1/action");
  assert.equal(data.writes[0].body.mode,"delete_ignore_urls");
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: thousands of album families use bounded pages and focused detail", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures(),count=260;
  data.albumTracks=Array.from({length:count},(_,i)=>({
    id:"family-song-"+i,mbid:null,recording_id:null,
    display_title:"Song "+i,original_title:"Song "+i,english_title:"Song "+i,
    current_release_id:null,locked:false,not_found:false
  }));
  data.albumFamilies=data.albumTracks.map((row,i)=>({
    id:"family-"+i,title:"Family "+i,ids:[row.id]
  }));
  data.albumEditions=[];
  const origin=await fixtureServer(t,data);
  await chrome.send("Page.navigate",{url:origin});
  await chrome.until("document.querySelector('#user option[value=admin]')");
  await chrome.evaluate("document.querySelector('#user').value='admin';document.querySelector('#user').dispatchEvent(new Event('change'))");
  await chrome.evaluate("document.querySelector('[data-tab=album]').click()");
  await chrome.until("document.querySelectorAll('.album-cluster-choice').length===60");
  assert.equal(await chrome.evaluate("document.querySelector('#albumClusterCount').textContent"),"260 groups");
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-cluster-choice').length"),60,
    "Do not transfer/render the full 260-family list during initial load");
  await chrome.evaluate("document.querySelector('#albumClusterNext').click()");
  await chrome.until("document.querySelector('#albumClusterPage').value==='2' && !document.querySelector('#albumClusterNext').disabled");
  assert.equal(await chrome.evaluate("document.querySelectorAll('.album-cluster-choice').length"),60);
  assert.equal(data.reads.some(path=>path.startsWith("/api/albums/clusters?")&&path.includes("offset=60")&&path.includes("limit=60")),true);
  await chrome.evaluate("document.querySelectorAll('.album-cluster-choice')[1].click()");
  await chrome.until("document.querySelector('.album-cluster-choice[aria-selected=true]')?.textContent.includes('Family 61')");
  assert.equal(data.reads.some(path=>path.startsWith("/api/albums/clusters?")&&path.includes("detail_only=true")),true,
    "Selecting an album family should not transfer every family summary again");
  await chrome.evaluate("document.querySelector('#albumClusterPage').value='5';document.querySelector('#albumClusterPage').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('.album-cluster-choice').length===20 && document.querySelector('#albumClusterNext').disabled");
  await chrome.send("Page.reload",{ignoreCache:true});
  await chrome.until("document.querySelector('#albumClusterPage').value==='5' && document.querySelectorAll('.album-cluster-choice').length===20");
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: Catalogue sections, analysis pagination and legacy Language bookmarks", {timeout:60000}, async t => {
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures();data.strictCsp=true;
  data.analysisResults=Array.from({length:104},(_,i)=>({track_id:"analysis-"+i,title:"Soundtrack "+i,artist:"Composer",
    status:i===2?"failed":"complete",error:i===2?"Temporary decoder failure":null,
    analysis:{bpm:120+i/10,key:"D minor",genres:["orchestral"],contexts:["video_game"],
      energy:.72,danceability:.43,moods:["relaxed"],instrumental:.98}}));
  const origin=await fixtureServer(t,data);
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1280,height:950,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin+"/libraries/admin/catalogue"});
  await chrome.until("document.querySelector('#user')?.value==='admin' && !document.querySelector('#cataloguePanel').hidden");
  assert.equal(await chrome.evaluate("document.querySelector('[data-tab=language]')"),null);
  assert.equal(await chrome.evaluate("document.querySelector('#catalogueCachePanel').hidden"),true);
  assert.equal(data.reads.some(url=>url.startsWith('/api/musicbrainz/approval-prefetch-status')),false,
    "Search does not start hidden cache polling");
  assert.deepEqual(await chrome.evaluate("Array.from(document.querySelectorAll('[data-catalogue-tab]')).map(x=>x.dataset.catalogueTab)"),
    ["search","cache","language","audio-analysis","audio-editor"]);
  await chrome.evaluate("document.querySelector('[data-catalogue-tab=audio-analysis]').click()");
  await chrome.until("document.querySelectorAll('#audioAnalysisResults tr').length===50");
  assert.equal(await chrome.evaluate("location.pathname"),"/libraries/admin/catalogue/audio-analysis");
  assert.equal(await chrome.evaluate("document.querySelector('#catalogueSearchPanel').hidden"),true);
  assert.equal(await chrome.evaluate("document.querySelector('#audioAnalysisEligible').textContent"),"104");
  assert.equal(await chrome.evaluate("document.querySelector('#audioAnalysisEngine').hidden"),true);
  assert.equal(await chrome.evaluate("document.querySelector('#audioAnalysisEngine').textContent"),"");
  assert.equal(await chrome.evaluate("document.querySelector('#audioAnalysisComplete').textContent"),"103");
  assert.match(await chrome.evaluate("document.querySelector('#audioAnalysisResults').textContent"),/Video game soundtrack/);
  assert.match(await chrome.evaluate("document.querySelector('#audioAnalysisResults').textContent"),/98%/);
  await chrome.evaluate("document.querySelector('#audioAnalysisNext').click()");
  await chrome.until("document.querySelector('#audioAnalysisPage').textContent==='Page 2 of 3'");
  assert.equal(await chrome.evaluate("new URLSearchParams(location.search).get('page')"),"2");
  assert.match(await chrome.evaluate("document.querySelector('#audioAnalysisResults tr').textContent"),/Soundtrack 50/);
  await chrome.evaluate("document.querySelector('#audioAnalysisStatusFilter').value='failed'; document.querySelector('#audioAnalysisStatusFilter').dispatchEvent(new Event('change'))");
  await chrome.until("document.querySelectorAll('#audioAnalysisResults tr').length===1 && document.querySelector('#audioAnalysisPage').textContent==='Page 1 of 1'");
  await chrome.evaluate("document.querySelector('#audioAnalysisResults tr button').click()");
  await chrome.until("document.querySelector('#audioAnalysisStatus').textContent.includes('0 matching')");
  assert.deepEqual(data.writes.find(row=>row.path==='/api/audio-analysis/retry').body,{user_id:"admin",track_id:"analysis-2"});
  await chrome.evaluate("document.querySelector('[data-catalogue-tab=cache]').click()");
  await chrome.until("location.pathname.endsWith('/catalogue/cache') && document.querySelector('#approvalCacheCompleted').textContent.includes('120')");
  await chrome.evaluate("history.back()");
  await chrome.until("location.pathname.endsWith('/catalogue/audio-analysis') && state.catalogueView==='audio-analysis' && !document.querySelector('#audioAnalysisPanel').hidden");
  assert.equal(await chrome.evaluate("document.querySelector('#audioAnalysisStatusFilter').value"),"failed");
  await chrome.send("Page.navigate",{url:origin+"/libraries/admin/language"});
  await chrome.until("location.pathname==='/libraries/admin/catalogue/language' && !document.querySelector('#catalogueLanguagePanel').hidden");
  assert.equal(await chrome.evaluate("state.tab"),"catalogue");
  assert.equal(await chrome.evaluate("document.querySelector('[data-tab=catalogue]').getAttribute('aria-current')"),"page");
  await chrome.evaluate("document.querySelector('[data-catalogue-tab=audio-analysis]').click()");
  await chrome.until("document.querySelectorAll('#audioAnalysisResults tr').length===50");
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:390,height:844,deviceScaleFactor:1,mobile:true});
  assert.equal(await chrome.evaluate("document.documentElement.scrollWidth <= innerWidth+1"),true,
    "The analysis table scrolls inside its own region on a narrow screen");
  await chrome.screenshot("catalogue-audio-analysis-mobile");
  assert.deepEqual(chrome.errors,[]);
});


test("real browser: audio editor zoom, precise cut and reload without cross-library state", {timeout:60000}, async t=>{
  const chrome=await browser(t);if(!chrome)return;
  const data=fixtures();data.strictCsp=true;
  data.editorTrack={track_id:"edit-1",title:"A song to edit",revision:"a".repeat(64),duration_ms:120000,
    state:"IDLE",working:false,editable:true,can_undo:false,can_retry:false};
  const origin=await fixtureServer(t,data);
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:1280,height:950,deviceScaleFactor:1,mobile:false});
  await chrome.send("Page.navigate",{url:origin+"/libraries/admin/catalogue/audio-editor"});
  await chrome.until("document.querySelector('#audioEditorTracks option[value=edit-1]')");
  assert.equal(data.reads.some(url=>url.includes("/waveform")),false);
  await chrome.evaluate("document.querySelector('#audioEditorTracks').value='edit-1';document.querySelector('#audioEditorTracks').dispatchEvent(new Event('change'))");
  await chrome.until("!document.querySelector('#audioEditorControls').hidden");
  assert.equal(await chrome.evaluate("document.querySelector('#audioEditorCut').disabled"),true);
  assert.equal(await chrome.evaluate("new URLSearchParams(location.search).get('track')"),"edit-1");
  await chrome.evaluate("document.querySelector('#audioEditorStart').value='20.125';document.querySelector('#audioEditorStart').dispatchEvent(new Event('input'));document.querySelector('#audioEditorEnd').value='50.125';document.querySelector('#audioEditorEnd').dispatchEvent(new Event('input'))");
  assert.equal(await chrome.evaluate("document.querySelector('#audioEditorLength').textContent"),"30.000 s");
  assert.equal(await chrome.evaluate("document.querySelector('#audioEditorResultLength').textContent"),"90.000 s");
  await chrome.evaluate("document.querySelector('#audioEditorZoomSelection').click()");
  assert.equal(await chrome.evaluate("document.querySelector('#audioEditorPan').disabled"),false);
  assert.equal(data.reads.filter(url=>url.includes("/waveform")).length,1,"Zoom is entirely local");
  await chrome.screenshot("catalogue-audio-editor");
  await chrome.evaluate("document.querySelector('#audioEditorCut').click()");
  await chrome.until("!document.querySelector('#audioEditorControls').hidden && !document.querySelector('#audioEditorUndo').disabled");
  assert.deepEqual(data.writes.find(row=>row.path==="/api/audio-editor/tracks/edit-1/cut").body,
    {user_id:"admin",revision:"a".repeat(64),start_ms:20125,end_ms:50125});
  assert.equal(await chrome.evaluate("document.querySelector('#audioEditorResultLength').textContent"),"90.000 s");
  await chrome.send("Emulation.setDeviceMetricsOverride",{width:390,height:844,deviceScaleFactor:1,mobile:true});
  assert.equal(await chrome.evaluate("document.documentElement.scrollWidth <= innerWidth+1"),true);
  await chrome.evaluate("document.querySelector('[data-catalogue-tab=search]').click()");
  assert.equal(await chrome.evaluate("document.querySelector('#audioEditorAudio').hasAttribute('src')"),false);
  assert.deepEqual(chrome.errors,[]);
});
