"use strict";
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const vm=require("node:vm");
const {browser}=require("./frontend_harness.cjs");
const tick=()=>new Promise(resolve=>setImmediate(resolve));

function harness(){
  const b=browser();
  b.app.state.user="admin";b.app.state.tab="album";
  Object.defineProperty(b.get("albumMusicList"),"childNodes",{get(){return this.children;}});
  const routes=[];
  b.context.window.IngestorRouter={read:()=>({tab:"album",familyId:"existing"}),
    write:(route)=>routes.push(route)};
  vm.runInContext(readFileSync(require.resolve("../src/static/album-ui.js"),"utf8"),b.context);
  return {b,ui:b.context.window.AlbumUI,routes};
}
function response(offset=0,total=130,{focus=null,prefix="family",edition=false}={}){
  const clusters=Array.from({length:Math.min(60,total-offset)},(_,i)=>({
    id:prefix+"-"+(offset+i),title:"Family "+(offset+i),track_count:1,candidate_count:edition?1:0,locked:0}));
  const id=focus||clusters[0]?.id;
  const track={id:id+"-track",mbid:id+"-recording",display_title:"A song",
    original_title:"A song",current_release_id:null,locked:false,not_found:false,in_scope:true};
  const release={id:id+"-edition",name:"An edition",complete:true,
    matched_count:1,linked_track_count:1,matched_track_ids:[track.id]};
  return {clusters,total_clusters:total,total_tracks:total,offset,limit:60,has_more:offset+60<total,
    detail:id?{id,tracks:[track],releases:edition?[release]:[],total_releases:edition?1:0}:null};
}
function resolveSideRequests(b){
  for(const request of b.requests){
    const path=new URL(request.url,"http://localhost").pathname;
    if(["/api/catalogue/sources","/api/catalogue/album-history","/api/catalogue/preferences"].includes(path))request.resolve([]);
  }
}
async function open(h, data=response(),route=null){
  const pending=h.ui.enter(route);
  resolveSideRequests(h.b);await tick();
  const request=h.b.requests.at(-1);
  assert.match(request.url,/\/api\/albums\/clusters\?/);
  request.resolve(data);await pending;
  resolveSideRequests(h.b);await tick();
  return request;
}
function descendants(element){
  return [element,...element.children.flatMap(child=>typeof child==="object"?descendants(child):[])];
}

test("Album requests actual server pages and keeps the sidebar bounded",async()=>{
  const h=harness(),{b}=h;
  const initial=await open(h);
  assert.equal(new URL(initial.url,"http://localhost").searchParams.get("limit"),"60");
  assert.equal(b.get("albumClusterList").children.length,60);
  assert.equal(b.get("albumClusterCount").textContent,"130 groups");
  assert.equal(b.get("albumClusterPrev").disabled,true);
  const pending=b.get("albumClusterNext").click(),next=b.requests.at(-1);
  assert.equal(new URL(next.url,"http://localhost").searchParams.get("offset"),"60");
  assert.equal(b.get("albumClusterNext").disabled,true,"Avoid duplicate page requests while loading");
  next.resolve(response(60));await pending;
  assert.equal(b.get("albumClusterList").children.length,60);
  assert.equal(b.get("albumClusterList").children[0].children[0].textContent,"61");
  assert.equal(b.get("albumClusterPage").value,"2");
  assert.equal(h.routes.at(-1).familyId,"family-60");
  b.get("albumClusterPage").value="3";b.get("albumClusterPage").listeners.change();
  b.requests.at(-1).resolve(response(120));await tick();
  assert.equal(b.get("albumClusterList").children.length,10);
  assert.equal(b.get("albumClusterNext").disabled,true);
  assert.equal(b.get("albumClusterRange").textContent,"121–130 of 130 families");
  h.ui.leave();
});

test("Album bookmarks locate their page and family clicks transfer only detail",async()=>{
  const h=harness(),{b}=h;
  const request=await open(h,response(120,130,{focus:"family-129"}),{familyId:"family-129"});
  const params=new URL(request.url,"http://localhost").searchParams;
  assert.equal(params.get("focus_id"),"family-129");
  assert.equal(params.has("offset"),false,"The server locates a bookmarked family in the complete list");
  assert.equal(b.get("albumClusterPage").value,"3");
  const pending=b.get("albumClusterList").children[0].click();await tick();
  const detailRequest=b.requests.at(-1),detailParams=new URL(detailRequest.url,"http://localhost").searchParams;
  assert.equal(detailParams.get("detail_only"),"true");
  assert.equal(detailParams.get("offset"),"120");
  const data=response(120);data.clusters=[];detailRequest.resolve(data);await pending;
  assert.equal(b.get("albumClusterList").children.length,10);
  assert.equal(h.routes.at(-1).familyId,"family-120");
  h.ui.leave();
});

test("Album manual edition choices survive moving away and back across pages",async()=>{
  const h=harness(),{b}=h;
  const first=response(0,130,{edition:true});
  await open(h,first);
  const pendingEdition=b.get("albumReleaseList").children[0].click();await tick();
  const track=first.detail.tracks[0];
  const edition={...first.detail.releases[0],tracks:[{recording_id:track.mbid,
    title:"A song",medium:1,position:1,local_copies:[],possible_local_matches:[]}],cluster_only:[]};
  b.requests.at(-1).resolve(edition);await pendingEdition;await tick();
  let check=descendants(b.get("albumMusicList")).find(node=>node.dataset?.trackId===track.id);
  assert.equal(check.checked,true);
  check.checked=false;check.listeners.change();
  assert.equal(b.get("albumEditionUse").disabled,true);
  const next=b.get("albumClusterNext").click();b.requests.at(-1).resolve(response(60));await next;
  const previous=b.get("albumClusterPrev").click();b.requests.at(-1).resolve(first);await previous;await tick();
  assert.match(b.requests.at(-1).url,/\/api\/albums\/cluster-edition\?/);
  b.requests.at(-1).resolve(edition);await tick();
  check=descendants(b.get("albumMusicList")).find(node=>node.dataset?.trackId===track.id);
  assert.equal(check.checked,false,"Paging must keep explicit exclusions in this user's family draft");
  assert.equal(b.get("albumEditionUse").disabled,true);
  h.ui.leave();
});

test("A slow album page from the previous library cannot replace the new library",async()=>{
  const h=harness(),{b}=h;await open(h);
  const pending=b.get("albumClusterNext").click(),stale=b.requests.at(-1);
  b.app.state.user="guest";h.ui.reset();
  await open(h,response(0,2,{prefix:"guest"}));
  const routeCount=h.routes.length;
  stale.resolve(response(60));await pending;
  assert.equal(b.get("albumClusterList").children.length,2);
  assert.equal(b.get("albumClusterCount").textContent,"2 groups");
  assert.equal(b.get("albumClusterPage").value,"1");
  assert.equal(h.routes.length,routeCount,"A stale page must not change the new user's browser history");
  h.ui.leave();
});

test("Album review streams progress, reuses edition details and removes completed families",async()=>{
  const h=harness(),{b}=h;
  let stream;
  b.context.window.EventSource=class{
    constructor(url){stream=this;this.url=url;}
    close(){this.closed=true;}
    send(groups){this.onmessage({data:JSON.stringify(groups)});}
  };
  const page=response(0,1,{edition:true});
  const track=page.detail.tracks[0],release=page.detail.releases[0];
  const initial=await open(h,page);
  assert.equal(new URL(initial.url,"http://localhost").searchParams.get("view"),"albums");
  assert.match(stream.url,/events\?user_id=admin/);
  stream.send([]);
  await b.get("albumReleaseList").children[0].click();await tick();
  b.requests.at(-1).resolve({...release,tracks:[{recording_id:track.mbid,title:"A song",medium:1,
    position:1,local_copies:[],possible_local_matches:[]}],cluster_only:[]});
  await tick();
  const cover=descendants(b.get("albumSelectedTitle")).find(el=>el.tagName==="img");
  assert.equal(cover.src,"/api/albums/cover/"+release.id);
  const loaded=b.requests.length;
  await b.get("albumReleaseList").children[0].click();await tick();
  assert.equal(b.requests.length,loaded);
  const review=b.get("albumEditionUse").click();
  const request=b.requests.at(-1),plan=JSON.parse(request.options.body);
  assert.equal(plan.artwork_policy,"auto");
  assert.equal(plan.decisions[0].unassigned_only,true);
  request.resolve({preview_token:"t",items:[{track_id:track.id,status:"COMPATIBLE"}],can_apply:1});
  await review;
  const confirmation=b.get("albumValidateConfirm").click();
  b.requests.at(-1).resolve({group_id:"g",queued:1});await confirmation;
  const group={id:"g",title:"An edition",anchor:page.detail.id,done:0,tagged:0,total:1,failed:0,
    pending:[track.id],covers:0};
  const before=b.requests.length;
  stream.send([group]);
  const bar=descendants(b.get("albumClusterList")).find(el=>el.tagName==="progress");
  assert.equal(bar.hidden,false);
  assert.match(b.get("albumJobCount").textContent,/0\/1/);
  assert.equal(b.requests.length,before,"No progress polls");
  stream.send([{...group,done:1,tagged:1,pending:[]}]);
  assert.match(b.requests.at(-1).url,/albums\/clusters/);
  b.requests.at(-1).resolve(response(0,0));await tick();
  assert.equal(b.get("albumClusterList").children.length,0);
  assert.equal(b.get("albumJobCount").hidden,true);
  h.ui.reset();
  assert.equal(stream.closed,true);
});
