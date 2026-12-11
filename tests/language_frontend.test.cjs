"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const vm = require("node:vm");
const {browser} = require("./frontend_harness.cjs");
const tick = () => new Promise(resolve => setImmediate(resolve));
function harness() {
  const b = browser(), timers = new Map(), writes = [], listeners = {};
  let serial = 0;
  b.context.setTimeout = (fn, delay) => {const id = ++serial; timers.set(id, {fn, delay}); return id;};
  b.context.clearTimeout = id => timers.delete(id);
  b.context.document.addEventListener = (name, fn) => { listeners[name] = fn; };
  b.context.recordRoute = (value, replace) => writes.push({value, replace});
  vm.runInContext("routeWrite = (value, replace) => recordRoute(value, replace);", b.context);
  b.app.state.user = "admin"; b.app.state.tab = "catalogue"; b.app.state.catalogueView = "language";
  const options = ["waiting", "approved", "not_approved", "processing", "failed"].map(value => ({value, textContent:""}));
  b.get("languageStatusFilter").querySelectorAll = () => options;
  vm.runInContext(readFileSync(require.resolve("../src/static/language-ui.js"), "utf8"), b.context);
  return {...b, ui:b.context.window.LanguageUI, timers, writes, listeners, options};
}
const item = (id = "artist-one", overrides = {}) => ({id, kind:"artist", before:"西木康智",
  after:"Yasunori Nishiki", track_count:12, status:"waiting", revision:"revision-1", ...overrides});
const data = (items = [item()], overrides = {}) => ({items, counts:{waiting:101, approved:0, not_approved:0, processing:0, failed:0},
  total:101, page:1, page_size:50, pages:3, scan:{state:"complete", processed:5000, total:5000}, ...overrides});
const text = node => (node?.textContent || "") + (node?.children || []).map(text).join(" ");
const buttons = row => row.children[2].children.filter(node => node.tagName === "button");
async function loaded(b, response = data()) {
  const promise = b.ui.enter(); b.requests.at(-1).resolve(response); await promise;
}

test("Language opens Waiting with grouped artists and albums, individual titles and no bulk controls", async () => {
  const b = harness();
  await loaded(b, data([item(), item("album-one", {kind:"album", before:"原題", after:"Album", track_count:6}),
    item("title-one", {kind:"title", before:"曲", after:"Song", track_count:1})]));
  const query = new URL(b.requests[0].url, "http://test").searchParams;
  assert.equal(query.get("status"), "waiting");
  assert.equal(query.get("page_size"), "50");
  assert.equal(query.get("user_id"), "admin");
  assert.equal(b.get("languageStatusFilter").value, "waiting");
  assert.equal(b.options[0].textContent, "Waiting (101)");
  const rows = b.get("languageChangesList").children;
  assert.equal(rows.length, 3);
  assert.match(text(rows[0]), /Artist.*12 tracks.*西木康智.*Yasunori Nishiki/);
  assert.match(text(rows[1]), /Album.*6 tracks/);
  assert.match(text(rows[2]), /Title.*1 track/);
  assert.deepEqual(buttons(rows[0]).map(button => button.textContent), ["Approve", "Do not approve"]);
  assert.equal(b.requests.length, 1, "A completed scan is reused when opening the tab");
  const html = readFileSync(require.resolve("../src/static/index.html"), "utf8");
  const section = html.slice(html.indexOf('class="language-panel'), html.indexOf('class="audio-analysis-panel'));
  assert.doesNotMatch(section, /type="checkbox"|languageCanary|languageBulk|languageChangeAll|languageScope|languageRecheck|languageVerify|Test 3|Apply remaining/);
  b.ui.leave();
});

test("first Language visit starts one background scan without approving changes", async () => {
  const b = harness(); await loaded(b, data([], {scan:{state:"idle"}, total:0, pages:1}));
  const refresh = b.requests.at(-1);
  assert.equal(refresh.url, "/api/catalogue/language-changes/refresh");
  assert.deepEqual(JSON.parse(refresh.options.body), {user_id:"admin"});
  refresh.resolve({state:"running"}); await tick();
  b.requests.at(-1).resolve(data([], {scan:{state:"running", processed:40, total:5000}, total:0, pages:1}));
  await tick();
  assert.match(b.get("languageScanStatus").textContent, /40 \/ 5,000/);
  assert.equal(b.get("languageRefresh").disabled, true);
  assert.equal([...b.timers.values()][0].delay, 3000);
  assert.equal(b.requests.filter(r => r.options.method === "POST").length, 1);
  b.ui.leave();
});

test("server pagination, page size and filters round trip through browser routes", async () => {
  const b = harness(); await loaded(b);
  b.get("languageNext").click();
  let request = b.requests.at(-1), url = new URL(request.url, "http://test");
  assert.equal(url.searchParams.get("page"), "2");
  request.resolve(data([item("second-page")], {page:2})); await tick();
  assert.equal(b.get("languagePage").textContent, "Page 2 of 3");
  assert.equal(b.writes.at(-1).value.page, 2);
  b.get("languageStatusFilter").value = "failed";
  b.get("languageStatusFilter").listeners.change();
  request = b.requests.at(-1); url = new URL(request.url, "http://test");
  assert.equal(url.searchParams.get("page"), "1");
  assert.equal(url.searchParams.get("status"), "failed");
  request.resolve(data([], {page:1, total:0, pages:1})); await tick();
  const restored = b.ui.openRoute({status:"not_approved", q:"Album", page:3, pageSize:25});
  request = b.requests.at(-1); url = new URL(request.url, "http://test");
  for (const [key, value] of Object.entries({status:"not_approved", q:"Album", page:"3", page_size:"25"}))
    assert.equal(url.searchParams.get(key), value);
  request.resolve(data([item("rejected", {status:"not_approved"})], {page:3, page_size:25})); await restored;
  assert.equal(b.get("languageStatusFilter").value, "not_approved");
  assert.equal(b.get("languagePageSize").value, "25");
  assert.deepEqual(b.get("languageChangesList").children.map(row => row.dataset.changeId), ["rejected"]);
  b.ui.leave();
});

test("each approval is revision and library scoped, double-click safe, and refreshes the current page", async () => {
  const b = harness(); await loaded(b);
  const approve = b.ui.decide(item(), "approve"), request = b.requests.at(-1);
  await b.ui.decide(item(), "approve");
  assert.equal(b.requests.length, 2);
  assert.equal(request.url, "/api/catalogue/language-changes/artist-one/decision");
  assert.deepEqual(JSON.parse(request.options.body), {user_id:"admin", revision:"revision-1", action:"approve"});
  assert.ok(buttons(b.get("languageChangesList").children[0]).every(button => button.disabled));
  request.resolve({status:"processing", count:12}); await tick();
  b.requests.at(-1).resolve(data([], {total:0, pages:1, counts:{waiting:0, processing:1}})); await approve;
  assert.equal(b.get("languageChangesList").children[0].className, "language-empty");
  assert.equal(b.options[3].textContent, "Processing (1)");
  b.ui.leave();
});

test("Not approved remains a decision, Failed exposes the processing error and only Retry", async () => {
  const b = harness();
  await loaded(b, data([item("rejected", {status:"not_approved"}),
    item("failed", {status:"failed", error:"Audio file is unavailable"}),
    item("processing", {status:"processing"}), item("approved", {status:"approved"})]));
  const rows = b.get("languageChangesList").children;
  assert.deepEqual(buttons(rows[0]).map(x => x.textContent), ["Approve"]);
  assert.deepEqual(buttons(rows[1]).map(x => x.textContent), ["Retry"]);
  assert.match(text(rows[1]), /Audio file is unavailable/);
  assert.equal(buttons(rows[2]).length, 0); assert.equal(buttons(rows[3]).length, 0);
  const retry = b.ui.decide(item("failed", {status:"failed"}), "retry");
  assert.equal(JSON.parse(b.requests.at(-1).options.body).action, "retry");
  b.requests.at(-1).resolve({error:"Track is busy. Retry later."}, 409); await retry;
  assert.equal(b.get("languageStatus").className, "error-text");
  assert.match(b.get("languageStatus").textContent, /Track is busy/);
  assert.equal(buttons(rows[1])[0].disabled, false);
  b.ui.leave();
});

test("historical rejected names stay visible without an approval for a vanished proposal", async () => {
  const b = harness();
  await loaded(b, data([item("vanished", {status:"not_approved", present:0, current:1}),
    item("superseded", {status:"not_approved", present:true, current:false}),
    item("current", {status:"not_approved", present:1, current:1})]));
  const rows = b.get("languageChangesList").children;
  assert.equal(buttons(rows[0]).length, 0); assert.equal(buttons(rows[1]).length, 0);
  assert.deepEqual(buttons(rows[2]).map(button => button.textContent), ["Approve"]);
  assert.match(text(rows[0]), /Not approved/);
  b.ui.leave();
});

test("historical failed names keep their error without Retry for an absent or superseded proposal", async () => {
  const b = harness();
  await loaded(b, data([item("vanished", {status:"failed", present:0, current:1, error:"The reviewed name changed"}),
    item("superseded", {status:"failed", present:true, current:false, error:"The reviewed name changed"}),
    item("current", {status:"failed", present:1, current:1, error:"Temporary failure"})]));
  const rows = b.get("languageChangesList").children;
  assert.equal(buttons(rows[0]).length, 0); assert.equal(buttons(rows[1]).length, 0);
  assert.deepEqual(buttons(rows[2]).map(button => button.textContent), ["Retry"]);
  assert.match(text(rows[0]), /Failed.*The reviewed name changed/);
  assert.match(text(rows[1]), /Failed.*The reviewed name changed/);
  b.ui.leave();
});

test("stale pages and another library cannot replace the selected change list", async () => {
  const b = harness(), first = b.ui.enter(), old = b.requests.at(-1);
  b.get("languageStatusFilter").value = "failed";
  const latest = b.ui.load();
  b.requests.at(-1).resolve(data([item("new", {status:"failed"})])); await latest;
  old.resolve(data([item("old")])); await first;
  assert.equal(b.get("languageChangesList").children[0].dataset.changeId, "new");
  const previous = b.ui.load(), admin = b.requests.at(-1);
  b.app.state.user = "guest"; b.ui.reset(); const guest = b.ui.enter();
  b.requests.at(-1).resolve(data([item("guest")])); await guest;
  admin.resolve(data([item("admin-private")])); await previous;
  assert.equal(b.get("languageChangesList").children[0].dataset.changeId, "guest");
  b.ui.leave();
});

test("hidden Language tabs stop polling and ignore in-flight responses and decisions", async () => {
  const b = harness(); await loaded(b);
  b.context.document.hidden = true; b.listeners.visibilitychange();
  assert.equal(b.timers.size, 0);
  await b.ui.load({background:true}); assert.equal(b.requests.length, 1);
  b.context.document.hidden = false; b.listeners.visibilitychange();
  b.requests.at(-1).resolve(data()); await tick();
  const decision = b.ui.decide(item(), "reject"), pending = b.requests.at(-1);
  const count = b.requests.length;
  b.app.state.catalogueView = "cache"; b.ui.leave();
  pending.resolve({status:"not_approved"}); await decision;
  assert.equal(b.requests.length, count);
  assert.equal(b.timers.size, 0);
  await b.ui.load({background:true}); assert.equal(b.requests.length, count);
});

test("an emptied last page uses the server-clamped page in the shareable URL", async () => {
  const b = harness(); const opening = b.ui.openRoute({page:3, status:"waiting"});
  b.requests.at(-1).resolve(data([item("remaining")], {page:2, pages:2, total:51})); await opening;
  assert.equal(b.get("languagePage").textContent, "Page 2 of 2");
  assert.equal(b.writes.at(-1).value.page, 2);
  assert.equal(b.writes.at(-1).replace, true);
  b.ui.leave();
});

test("revisiting Language retains a URL matching its selected status and page", async () => {
  const b = harness();
  const opening = b.ui.openRoute({status:"failed", q:"Album", page:2, pageSize:25});
  b.requests.at(-1).resolve(data([item("failed", {status:"failed"})], {page:2, page_size:25}));
  await opening;
  vm.runInContext(readFileSync(require.resolve("../src/static/catalogue-tabs.js"), "utf8"), b.context);
  await b.context.window.CatalogueTabs.select("cache", {skipEnter:true});
  assert.equal(b.timers.size, 0);
  await b.context.window.CatalogueTabs.select("language", {skipEnter:true});
  const route = b.writes.at(-1).value;
  assert.equal(route.section, "language"); assert.equal(route.status, "failed");
  assert.equal(route.q, "Album"); assert.equal(route.page, 2); assert.equal(route.pageSize, 25);
  b.ui.leave();
});

test("Language shows a compact representative cover, artist and safe external links", async () => {
  const b = harness();
  const track = {title:"Theme", artist:"Yasunori Nishiki",
    thumbnail_url:"/api/tracks/track-1/artwork/current/image?user_id=admin&thumbnail=true",
    source_url:"https://www.youtube.com/watch?v=abcdefghijk",
    musicbrainz_url:"https://musicbrainz.org/recording/11111111-1111-4111-8111-111111111111"};
  await loaded(b, data([item("with-context", {track}), item("unsafe", {track:{...track,
    thumbnail_url:"https://example.com/huge.jpg", source_url:"javascript:alert(1)", musicbrainz_url:null}})]));
  const rows = b.get("languageChangesList").children;
  const context = rows[0].children[1].children[1];
  assert.match(text(context), /Theme.*Yasunori Nishiki.*Source.*MusicBrainz/);
  assert.equal(context.children[1].children[0].children[1].textContent, "Yasunori Nishiki");
  const image = context.children[0].children[1];
  assert.equal(image.src, track.thumbnail_url);
  assert.equal(image.width, 48); assert.equal(image.height, 48); assert.equal(image.loading, "lazy");
  image.listeners.error();
  assert.equal(image.hidden, true);
  const links = context.children[1].children[1].children;
  assert.deepEqual(links.map(x=>x.href), [track.source_url, track.musicbrainz_url]);
  assert.ok(links.every(x=>x.target === "_blank" && x.rel === "noopener noreferrer"));
  const unsafe = rows[1].children[1].children[1];
  assert.equal(unsafe.children[0].children.length, 1);
  assert.equal(unsafe.children[1].children.length, 1);
  assert.equal(buttons(rows[0]).length, 2);
  assert.equal(b.requests.length, 1);
  b.ui.leave();
});
