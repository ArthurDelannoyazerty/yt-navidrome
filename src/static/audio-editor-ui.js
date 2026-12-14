/* Single-track audio editor. Unsaved selections never leave this workspace. */
"use strict";
window.AudioEditorUI = (() => {
  const $ = id => document.getElementById("audioEditor" + id);
  const u = {user:null, serial:0, listSerial:0, id:null, detail:null, peaks:null, period:10,
    duration:0, start:0, end:0, left:0, span:0, dragging:null, page:1, pages:1, poll:null,
    submitting:false, playback:null};
  const visible = () => state.tab === "catalogue" && state.catalogueView === "audio-editor";
  const active = (user, serial) => visible() && state.user === user && u.user === user && u.serial === serial;
  const audio = $("Audio"), canvas = $("Wave");
  const clamp = (v, min, max) => Math.min(max, Math.max(min, v));
  const seconds = ms => (ms / 1000).toFixed(3);
  const clock = ms => {
    const total = Math.max(0, Math.floor(ms / 1000));
    return Math.floor(total / 60) + ":" + String(total % 60).padStart(2, "0");
  };
  function route() {
    return pageRoute("catalogue", {section:"audio-editor", q:$("Query").value.trim(),
      page:u.page, trackId:u.id || undefined});
  }
  function status(message) { $("Status").textContent = message || ""; }
  function stopAudio() {
    u.playback = null;
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
  }
  function leave() {
    clearTimeout(u.poll); u.poll = null; u.serial++; u.listSerial++;
    u.submitting = false; u.dragging = null; stopAudio();
  }
  function reset() {
    leave(); u.user = null; u.id = null; u.detail = null; u.peaks = null;
    u.page = u.pages = 1; $("Query").value = "";
    $("Tracks").replaceChildren(); $("Page").textContent = "1 / 1";
    $("Title").textContent = "Select a track"; status("");
    $("Controls").hidden = true; $("Retry").hidden = true; $("Reload").hidden = true;
  }
  const base = () => "/api/audio-editor/tracks/" + encodeURIComponent(u.id);
  const userQuery = () => new URLSearchParams({user_id:u.user}).toString();
  const revQuery = () => new URLSearchParams({user_id:u.user, revision:u.detail.revision}).toString();
  async function loadList() {
    const serial = ++u.listSerial, user = u.user;
    const current = () => visible() && u.user === user && state.user === user && u.listSerial === serial;
    const data = await api("/api/audio-editor/tracks?" + new URLSearchParams({
      user_id:user, q:$("Query").value.trim(), page:String(u.page)}), undefined, undefined, current);
    if (!data || !current()) return;
    u.page = data.page; u.pages = data.pages;
    const options = data.items.map(item => {
      const o = document.createElement("option"); o.value = item.id;
      o.textContent = item.title + (item.operation_state === "IDLE" ? "" : " — " + item.operation_state);
      return o;
    });
    $("Tracks").replaceChildren(...options);
    $("Tracks").value = u.id || "";
    $("Page").textContent = u.page + " / " + u.pages;
    $("Prev").disabled = u.page <= 1; $("Next").disabled = u.page >= u.pages;
  }
  function validSelection() {
    return Boolean(u.detail?.editable && u.peaks && !u.submitting &&
      Number.isFinite(u.start) && Number.isFinite(u.end) && u.start >= 0 &&
      u.end > u.start && u.end <= u.duration && u.duration - (u.end-u.start) >= 100);
  }
  function controls() {
    const valid = validSelection(), enabled = Boolean(u.detail?.editable && u.peaks && !u.submitting);
    $("Cut").disabled = !valid; $("PlaySelection").disabled = !valid; $("Audition").disabled = !valid;
    $("Undo").disabled = !enabled || !u.detail.can_undo;
    $("ZoomSelection").disabled = !valid;
    for (const id of ["Start","End","StartHere","EndHere","ZoomIn","ZoomOut","Fit","Pan"])
      $(id).disabled = !enabled;
    $("Pan").disabled = !enabled || u.span >= u.duration;
    $("ZoomIn").disabled = !enabled || u.span <= Math.min(500,u.duration);
    $("ZoomOut").disabled = !enabled || u.span >= u.duration;
    $("Length").textContent = Number.isFinite(u.end-u.start) ? seconds(Math.max(0,u.end-u.start)) + " s" : "—";
    $("ResultLength").textContent = valid ? seconds(u.duration-u.end+u.start) + " s" : seconds(u.duration) + " s";
  }
  function selectRegion(start, end) {
    u.start = Math.round(clamp(start,0,u.duration)); u.end = Math.round(clamp(end,0,u.duration));
    $("Start").value = seconds(u.start); $("End").value = seconds(u.end);
    controls(); draw();
  }
  function readFields() {
    u.start = $("Start").value === "" ? NaN : Math.round(Number($("Start").value)*1000);
    u.end = $("End").value === "" ? NaN : Math.round(Number($("End").value)*1000);
    controls(); draw();
  }
  function setView(left, span) {
    u.span = clamp(span,Math.min(500,u.duration),u.duration);
    u.left = clamp(left,0,Math.max(0,u.duration-u.span));
    $("Pan").max = String(Math.max(0,Math.round(u.duration-u.span)));
    $("Pan").value = String(Math.round(u.left));
    $("View").textContent = clock(u.left) + " – " + clock(u.left+u.span) + " / " + clock(u.duration);
    controls(); draw();
  }
  function zoom(factor) {
    if (!u.peaks) return;
    const span = clamp(u.span * factor,Math.min(500,u.duration),u.duration);
    const center = validSelection() ? (u.start+u.end)/2 : u.left+u.span/2;
    setView(center-span/2,span);
  }
  function draw() {
    if (!u.peaks || !u.span || $("Controls").hidden) return;
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const scale = Math.min(2,window.devicePixelRatio || 1);
    const w = Math.round(rect.width*scale), h = Math.round(rect.height*scale);
    if (canvas.width !== w) canvas.width = w;
    if (canvas.height !== h) canvas.height = h;
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0,0,w,h);
    const bottom=h-23*scale, middle=bottom/2, map=ms=>(ms-u.left)/u.span*w;
    ctx.fillStyle="#eef2ef"; ctx.fillRect(0,0,w,bottom);
    ctx.strokeStyle="#cdd8d1"; ctx.beginPath(); ctx.moveTo(0,middle); ctx.lineTo(w,middle); ctx.stroke();
    ctx.strokeStyle="#3c785d"; ctx.beginPath();
    for(let x=0;x<w;x++){
      const lo=Math.max(0,Math.floor((u.left+x/w*u.span)/u.period));
      const hi=Math.min(u.peaks.length/2,Math.max(lo+1,Math.ceil((u.left+(x+1)/w*u.span)/u.period)));
      if(lo>=hi)continue;
      let min=255,max=0;
      for(let i=lo;i<hi;i++){min=Math.min(min,u.peaks[2*i]);max=Math.max(max,u.peaks[2*i+1]);}
      const top=middle-(max-128)/128*(middle-3*scale), low=middle-(min-128)/128*(middle-3*scale);
      ctx.moveTo(x,top);ctx.lineTo(x,Math.max(top+1,low));
    }
    ctx.stroke();
    if(Number.isFinite(u.start)&&Number.isFinite(u.end)&&u.end>u.start){
      const l=clamp(map(u.start),0,w),r=clamp(map(u.end),0,w);
      ctx.fillStyle="rgba(193,76,66,.21)";ctx.fillRect(l,0,r-l,bottom);
      ctx.strokeStyle="#b94b41";ctx.lineWidth=2*scale;ctx.beginPath();
      for(const pos of [u.start,u.end])if(pos>=u.left&&pos<=u.left+u.span){ctx.moveTo(map(pos),0);ctx.lineTo(map(pos),bottom);}
      ctx.stroke();ctx.lineWidth=1;
    }
    const playhead=audio.currentTime*1000;
    if(playhead>=u.left&&playhead<=u.left+u.span){
      ctx.strokeStyle="#1d2521";ctx.beginPath();ctx.moveTo(map(playhead),0);ctx.lineTo(map(playhead),bottom);ctx.stroke();
    }
    ctx.fillStyle="#64716b";ctx.font=(11*scale)+"px sans-serif";
    ctx.textBaseline="middle";
    for(let i=0;i<=4;i++){
      const ms=u.left+u.span*i/4, label=u.span<10000?seconds(ms)+"s":clock(ms);
      const x=clamp(w*i/4-ctx.measureText(label).width/2,2*scale,w-ctx.measureText(label).width-2*scale);
      ctx.fillText(label,x,bottom+12*scale);
    }
  }
  const pointerTime = e => clamp(u.left+(e.clientX-canvas.getBoundingClientRect().left)/
    Math.max(1,canvas.getBoundingClientRect().width)*u.span,0,u.duration);
  canvas.addEventListener("pointerdown",e=>{
    if(!u.peaks||u.submitting||e.button!==0)return;
    const ms=pointerTime(e);
    u.dragging={id:e.pointerId,x:e.clientX,ms,start:u.start,end:u.end};
    canvas.setPointerCapture?.(e.pointerId);
  });
  canvas.addEventListener("pointermove",e=>{
    if(u.dragging?.id!==e.pointerId)return;
    const ms=pointerTime(e);
    if(Math.abs(e.clientX-u.dragging.x)>2)
      selectRegion(Math.min(ms,u.dragging.ms),Math.max(ms,u.dragging.ms));
  });
  canvas.addEventListener("pointerup",e=>{
    if(u.dragging?.id!==e.pointerId)return;
    const d=u.dragging,ms=pointerTime(e);u.dragging=null;
    if(Math.abs(e.clientX-d.x)<=2){
      u.playback=null;
      try{audio.currentTime=ms/1000;}catch(_){}
      draw();
    }else selectRegion(Math.min(ms,d.ms),Math.max(ms,d.ms));
  });
  canvas.addEventListener("pointercancel",()=>{if(u.dragging){selectRegion(u.dragging.start,u.dragging.end);u.dragging=null;}});
  function schedulePoll(user,serial) {
    clearTimeout(u.poll);
    u.poll=setTimeout(async()=>{
      if(!active(user,serial))return;
      try{await refreshDetail(user,serial);}
      catch(error){if(active(user,serial)){status(error.message);$("Reload").hidden=false;}}
    },1200);
  }
  async function refreshDetail(user,serial) {
    const current=()=>active(user,serial);
    const data=await api(base()+"?"+userQuery(),undefined,undefined,current);
    if(!data||!current())return;
    u.detail=data;$("Title").textContent=data.title;
    $("Retry").hidden=!data.can_retry;$("Reload").hidden=false;
    if(data.working){
      $("Controls").hidden=true;status(data.state==="DEFERRED"?(data.error||"Waiting to retry"):"Applying audio edit…");
      schedulePoll(user,serial);return;
    }
    if(!data.editable){
      $("Controls").hidden=true;status(data.error||"This track is not ready to edit. Finish the current operation first.");
      return;
    }
    status("Loading waveform…");
    const result=await api(base()+"/waveform?"+revQuery(),undefined,undefined,current);
    if(!result||!current())return;
    u.peaks=Uint8Array.from(atob(result.peaks),c=>c.charCodeAt(0));
    u.period=result.period_ms;u.duration=result.duration_ms;
    $("Start").max=$("End").max=seconds(u.duration);
    $("Controls").hidden=false;
    audio.src=base()+"/preview?"+revQuery();
    audio.load();
    selectRegion(0,0);setView(0,u.duration);
    status("");$("Reload").hidden=true;
  }
  async function open(id,write=true){
    clearTimeout(u.poll);u.poll=null;stopAudio();u.peaks=null;u.detail=null;u.dragging=null;u.submitting=false;
    u.id=id||null;const serial=++u.serial,user=u.user;
    $("Controls").hidden=true;$("Retry").hidden=true;$("Reload").hidden=true;
    $("Tracks").value=u.id||"";
    if(write)routeWrite(route());
    if(!u.id){$("Title").textContent="Select a track";status("");return;}
    $("Title").textContent="Loading track…";status("");
    try{await refreshDetail(user,serial);}
    catch(error){if(active(user,serial)){status(error.message);$("Reload").hidden=false;}}
  }
  async function enter(){
    if(!visible()||!state.user)return;
    if(u.user!==state.user){reset();u.user=state.user;}
    const user=u.user;
    await loadList();
    if(visible()&&u.user===user&&state.user===user&&u.id)await open(u.id,false);
  }
  async function openRoute(r){
    reset();u.user=state.user;$("Query").value=r.q||"";u.page=r.page||1;u.id=r.trackId||null;
    await enter();
  }
  async function submit(action){
    if(u.submitting||!u.detail||!u.id)return;
    if(action==="cut"&&!validSelection())return;
    if(action==="undo"&&!u.detail.can_undo)return;
    if(action==="cut"&&!confirm("Remove "+seconds(u.start)+" – "+seconds(u.end)+" seconds? The remaining audio is joined and encoded once. Original audio is backed up."))return;
    if(action==="undo"&&!confirm("Undo the last cut? Current descriptive tags and artwork are kept."))return;
    const user=u.user,serial=u.serial,current=()=>active(user,serial);
    const id=u.id,body={user_id:user,revision:u.detail.revision};
    if(action==="cut"){body.start_ms=u.start;body.end_ms=u.end;}
    u.submitting=true;controls();audio.pause();u.playback=null;
    try{
      const data=action==="retry"?await api("/api/tracks/"+encodeURIComponent(id)+"/action",{user_id:user,mode:"retry"},undefined,current):
        await api(base()+"/"+action,body,undefined,current);
      if(!data||!current())return;
      stopAudio();$("Controls").hidden=true;$("Retry").hidden=true;
      status(data.message||"Audio edit queued");schedulePoll(user,serial);
    }catch(error){if(current()){status(error.message);$("Reload").hidden=false;}}
    finally{if(current()){u.submitting=false;controls();}}
  }
  async function play(mode) {
    if(!validSelection())return;
    const start=mode==="selection"?u.start:Math.max(0,u.start-3000);
    u.playback={mode,until:mode==="selection"?u.end:Math.min(u.duration,u.end+3000),skipped:false};
    audio.currentTime=start/1000;
    try{await audio.play();}catch(error){u.playback=null;status("Could not start preview: "+error.message);}
  }
  function followPlayback(){
    const t=audio.currentTime*1000,p=u.playback;
    if(p&&!audio.paused){
      if(p.mode==="cut"&&!p.skipped&&t>=u.start){p.skipped=true;audio.currentTime=u.end/1000;}
      if(t>=p.until){u.playback=null;audio.pause();}
    }
    draw();
  }
  audio.addEventListener("timeupdate",followPlayback);
  audio.addEventListener("seeked",draw);
  audio.addEventListener("ended",()=>{u.playback=null;draw();});
  audio.addEventListener("pause",()=>{u.playback=null;});
  audio.addEventListener("error",()=>{if(u.peaks&&visible()&&!$("Controls").hidden)status("Audio preview unavailable; reload the track if it changed.");});
  window.addEventListener("resize",draw);
  $("SearchForm").addEventListener("submit",guard(async e=>{e.preventDefault();u.page=1;routeWrite(route());await loadList();}));
  $("Prev").addEventListener("click",guard(async()=>{if(u.page>1){u.page--;routeWrite(route());await loadList();}}));
  $("Next").addEventListener("click",guard(async()=>{if(u.page<u.pages){u.page++;routeWrite(route());await loadList();}}));
  $("Tracks").addEventListener("change",guard(()=>open($("Tracks").value)));
  for(const id of ["Start","End"])$(id).addEventListener("input",readFields);
  $("StartHere").addEventListener("click",()=>selectRegion(audio.currentTime*1000,u.end));
  $("EndHere").addEventListener("click",()=>selectRegion(u.start,audio.currentTime*1000));
  $("ZoomIn").addEventListener("click",()=>zoom(.5));
  $("ZoomOut").addEventListener("click",()=>zoom(2));
  $("Fit").addEventListener("click",()=>setView(0,u.duration));
  $("ZoomSelection").addEventListener("click",()=>{if(validSelection()){const pad=(u.end-u.start)*.1;setView(u.start-pad,u.end-u.start+2*pad);}});
  $("Pan").addEventListener("input",()=>setView(Number($("Pan").value),u.span));
  $("PlaySelection").addEventListener("click",()=>void play("selection"));
  $("Audition").addEventListener("click",()=>void play("cut"));
  $("Cut").addEventListener("click",()=>void submit("cut"));
  $("Undo").addEventListener("click",()=>void submit("undo"));
  $("Retry").addEventListener("click",()=>void submit("retry"));
  $("Reload").addEventListener("click",()=>void open(u.id,false));
  return {enter,leave,reset,openRoute};
})();
