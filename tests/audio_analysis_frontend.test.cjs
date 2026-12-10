"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const vm = require("node:vm");
const {browser} = require("./frontend_harness.cjs");
const Router = require("../src/static/router.js");
const tick = () => new Promise(resolve => setImmediate(resolve));
function harness() {
  const b = browser(), timers = new Map(), writes = [];
  let timerSerial = 0;
  b.context.setTimeout = (fn, delay) => {const id=++timerSerial;timers.set(id,{fn,delay});return id;};
  b.context.clearTimeout = id => timers.delete(id);
  b.context.window.IngestorRouter = {...Router, write: value => writes.push(value)};
  b.app.state.user="admin";b.app.state.tab="catalogue";b.app.state.catalogueView="audio-analysis";
  b.get("audioAnalysisPageSize").value="50";
  b.get("audioAnalysisStatusFilter").value="all";
  vm.runInContext(readFileSync(require.resolve("../src/static/audio-analysis-ui.js"),"utf8"),b.context);
  return {...b, ui:b.context.window.AudioAnalysisUI, timers, writes};
}
const item = (id="one", changes={}) => ({track_id:id,title:"Song "+id,artist:"Artist",status:"complete",
  analysis:{bpm:120.3,key:"C minor",genres:["electronic"],contexts:["video_game"],
    energy:.8,danceability:0,moods:["happy"],instrumental:.99},...changes});
const data = (items=[item()], overrides={}) => ({enabled:true,engine:{available:true,version:"test"},
  counts:{eligible:100,complete:1,queued:99,running:0,failed:0,blocked:0},
  items,page:1,pages:2,page_size:50,total:100,...overrides});
function text(node) {return (node?.textContent || "")+(node?.children || []).map(text).join(" ");}

test("analysis renders known zero scores and leaves unavailable features blank",async()=>{
  const b=harness(),pending=b.ui.enter();
  b.requests.at(-1).resolve(data([item(),item("unknown",{analysis:{energy:null,instrumental:null}})]));
  await pending;
  const rows=b.get("audioAnalysisResults").children;
  assert.equal(rows.length,2);
  assert.match(text(rows[0]),/120.3/);
  assert.match(text(rows[0]),/C minor/);
  assert.match(text(rows[0]),/Video game soundtrack/);
  assert.match(text(rows[0]),/80%/);
  assert.equal(rows[0].children[4].textContent,"0%");
  assert.match(text(rows[1]),/Genre unavailable/);
  assert.match(text(rows[1]),/Origin unclassified/);
  assert.equal(rows[1].children[3].textContent,"—");
  assert.equal(rows[1].children[6].textContent,"—");
  assert.equal(b.get("audioAnalysisProgress").max,100);
  assert.equal(b.get("audioAnalysisProgress").value,1);
  assert.equal(b.get("audioAnalysisEngine").hidden,true);
  assert.equal(b.get("audioAnalysisEngine").textContent,"");
  assert.doesNotMatch(b.get("audioAnalysisProgressText").textContent,/New approvals join/);
  assert.equal([...b.timers.values()][0].delay,5000);
  b.ui.leave(); assert.equal(b.timers.size,0);
});

test("analysis requests one bounded server page and preserves the active filters",async()=>{
  const b=harness(),first=b.ui.enter();b.requests.at(-1).resolve(data());await first;
  b.get("audioAnalysisQuery").value="Anime";
  b.get("audioAnalysisStatusFilter").value="failed";
  b.get("audioAnalysisNext").click();
  const request=b.requests.at(-1),url=new URL(request.url,"http://test");
  assert.equal(url.pathname,"/api/audio-analysis");
  assert.equal(url.searchParams.get("page"),"2");
  assert.equal(url.searchParams.get("page_size"),"50");
  assert.equal(url.searchParams.get("q"),"Anime");
  assert.equal(url.searchParams.get("status"),"failed");
  assert.equal(url.searchParams.get("user_id"),"admin");
  request.resolve(data([item("second")],{page:2}));await tick();
  assert.equal(b.get("audioAnalysisPage").textContent,"Page 2 of 2");
  assert.equal(b.get("audioAnalysisNext").disabled,true);
  assert.match(text(b.get("audioAnalysisResults")),/Song second/);
  b.ui.leave();
});

test("analysis ignores delayed responses after another filter or library is selected",async()=>{
  const b=harness(),first=b.ui.enter(),old=b.requests.at(-1);
  b.get("audioAnalysisQuery").value="new";
  const second=b.ui.load(),latest=b.requests.at(-1);
  latest.resolve(data([item("new")]));await second;
  old.resolve(data([item("old")]));await first;
  assert.match(text(b.get("audioAnalysisResults")),/Song new/);
  assert.doesNotMatch(text(b.get("audioAnalysisResults")),/Song old/);
  const admin=b.ui.load(),adminRequest=b.requests.at(-1);
  b.app.state.user="guest";b.ui.reset();const guest=b.ui.enter();
  b.requests.at(-1).resolve(data([item("guest")]));await guest;
  adminRequest.resolve(data([item("private")]));await admin;
  assert.doesNotMatch(text(b.get("audioAnalysisResults")),/private/);
  assert.match(text(b.get("audioAnalysisResults")),/Song guest/);
  b.ui.leave();
});

test("leaving analysis cancels polling and ignores the last in-flight response",async()=>{
  const b=harness(),request=b.ui.enter(),pending=b.requests.at(-1);
  b.app.state.catalogueView="cache";b.ui.leave();
  pending.resolve(data());await request;
  assert.equal(b.timers.size,0);
  assert.equal(b.get("audioAnalysisResults").children.length,0);
  await b.ui.load({background:true});assert.equal(b.requests.length,1);
});

test("retry is user scoped, double-click safe, and does not submit edited features",async()=>{
  const b=harness(),first=b.ui.enter();b.requests.at(-1).resolve(data([item("bad",{status:"failed",error:"Decode failed"})],
    {counts:{eligible:1,failed:1}}));await first;
  assert.equal(b.get("audioAnalysisRetry").disabled,false);
  const retry=b.ui.retry("bad"); const request=b.requests.at(-1);
  await b.ui.retry("bad");
  assert.equal(b.requests.length,2);
  assert.equal(request.url,"/api/audio-analysis/retry");
  assert.deepEqual(JSON.parse(request.options.body),{user_id:"admin",track_id:"bad"});
  request.resolve({queued:1});await tick();
  b.requests.at(-1).resolve(data([item("bad",{status:"queued"})],{counts:{eligible:1,queued:1}}));
  await retry;
  assert.equal(b.get("audioAnalysisRetry").disabled,true);
  b.ui.leave();
});

test("automatic analysis controls have no manual feature or star-rating editor",()=>{
  const html=readFileSync(require.resolve("../src/static/index.html"),"utf8");
  const section=html.slice(html.indexOf('id="audioAnalysisPanel"'),html.indexOf('id="albumPanel"'));
  assert.doesNotMatch(section,/Approved recordings are enriched|No extra approval is needed|BPM and key describe|These results are written|Your star ratings are unchanged/);
  for(const name of ["bpm","genre","key","energy","danceability","mood","instrumental","rating"])
    assert.doesNotMatch(section,new RegExp('<(?:input|select)[^>]+(?:id|name)="'+name,'i'));
});


test("blocked engine setup can be retried before individual track failures exist",async()=>{
  const b=harness(),first=b.ui.enter();
  b.requests.at(-1).resolve(data([],{engine:{available:false,status:"blocked",message:"Model download needs retry."},
    counts:{eligible:100,queued:100,failed:0,blocked:0}}));
  await first;
  assert.equal(b.get("audioAnalysisRetry").disabled,false);
  assert.equal(b.get("audioAnalysisRetry").textContent,"Retry analysis setup");
  assert.match(b.get("audioAnalysisEngine").textContent,/Model download needs retry/);
  assert.equal(b.get("audioAnalysisEngine").hidden,false);
  b.ui.leave();
});
