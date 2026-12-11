/* One decision per shared name or individual title. */
"use strict";
window.LanguageUI = (() => {
  const byId = id => document.getElementById(id);
  const statusNames = {waiting: "Waiting", approved: "Approved", not_approved: "Not approved",
    processing: "Processing", failed: "Failed"};
  const kindNames = {artist: "Artist", album: "Album", title: "Title"};
  const ui = {user: null, generation: 0, serial: 0, page: 1, pages: 1, timer: null,
    loading: false, refreshing: false, scanStarted: false, scanRunning: false,
    counts: {}, pending: new Set(), buttons: new Map(), signature: null};
  const visible = () => state.tab === "catalogue" && state.catalogueView === "language";
  const current = (user, generation) => visible() && user === state.user &&
    user === ui.user && generation === ui.generation;
  const number = value => Math.max(0, Number(value) || 0).toLocaleString();
  const status = value => value === "to_select" ? "waiting" : Object.hasOwn(statusNames, value) ? value : "waiting";
  const pageSize = value => [25, 50, 100].includes(Number(value)) ? Number(value) : 50;
  const el = (tag, text, cls) => {
    const result = document.createElement(tag);
    if (text != null) result.textContent = String(text);
    if (cls) result.className = cls;
    return result;
  };
  function message(value, error = false) {
    const target = byId("languageStatus");
    target.textContent = value;
    target.className = error ? "error-text" : "hint";
  }
  function route() {
    return {user: state.user, tab: "catalogue", section: "language", page: ui.page,
      pageSize: pageSize(byId("languagePageSize").value),
      q: byId("languageQuery").value.trim(), status: status(byId("languageStatusFilter").value)};
  }
  function controls() {
    byId("languagePrev").disabled = ui.loading || ui.page <= 1;
    byId("languageNext").disabled = ui.loading || ui.page >= ui.pages;
    byId("languageRefresh").disabled = ui.loading || ui.refreshing || ui.scanRunning || !ui.user;
    byId("languageRefresh").textContent = ui.refreshing || ui.scanRunning ? "Refreshing…" : "Refresh list";
    for (const [id, buttons] of ui.buttons)
      for (const button of buttons) button.disabled = ui.pending.has(id);
  }
  function leave() {
    clearTimeout(ui.timer); ui.timer = null;
    ui.generation++; ui.serial++; ui.loading = false; ui.refreshing = false;
    ui.pending.clear();
  }
  function reset() {
    leave(); ui.user = null; ui.page = 1; ui.pages = 1;
    ui.scanStarted = false; ui.scanRunning = false; ui.counts = {};
    ui.buttons.clear(); ui.signature = null;
    byId("languageChangesList").replaceChildren();
    byId("languageQuery").value = "";
    byId("languageStatusFilter").value = "waiting";
    byId("languagePageSize").value = "50";
    byId("languagePage").textContent = "Page 1 of 1";
    byId("languageScanStatus").textContent = "";
    byId("languageScanStatus").hidden = true;
    updateCounts({}); message(""); controls();
  }
  function updateCounts(counts) {
    ui.counts = counts;
    for (const option of byId("languageStatusFilter").querySelectorAll("option"))
      option.textContent = statusNames[option.value] + " (" + number(counts[option.value]) + ")";
  }
  function scanStatus(scan = {}) {
    ui.scanRunning = ["starting", "queued", "running", "scanning"].includes(scan.state);
    const target = byId("languageScanStatus");
    target.hidden = !ui.scanRunning && !scan.error && scan.state !== "failed";
    target.className = scan.error || scan.state === "failed" ? "error-text" : "hint";
    target.textContent = scan.error || (scan.state === "failed" ? "Refresh failed. Try again." : ui.scanRunning
      ? "Refreshing list…" + (scan.total ? " " + number(scan.processed) + " / " + number(scan.total) : "") : "");
  }
  function renderTrackContext(track, count) {
    const context = el("div", null, "language-track-context");
    if (Number(count) > 1) context.title = "Representative track";
    const cover = el("div", null, "language-track-cover");
    const placeholder = el("span", "—");
    placeholder.setAttribute("aria-hidden", "true");
    cover.append(placeholder);
    if (typeof track.thumbnail_url === "string" &&
        /^\/api\/tracks\/[^/]+\/artwork\/current\/image\?/.test(track.thumbnail_url)) {
      const image = el("img");
      image.alt = ""; image.width = 48; image.height = 48;
      image.loading = "lazy"; image.decoding = "async";
      image.addEventListener("error", () => { image.hidden = true; });
      image.src = track.thumbnail_url;
      cover.append(image);
    }
    const info = el("div", null, "language-track-info");
    const name = el("div", null, "language-track-name");
    for (const [value, cls] of [[track.title, "language-track-title"], [track.artist, "language-track-artist"]]) {
      if (!value) continue;
      const line = el("div", value, cls);
      line.title = line.textContent;
      name.append(line);
    }
    info.append(name);
    const links = el("div", null, "language-track-links");
    for (const [label, url] of [["Source", track.source_url], ["MusicBrainz", track.musicbrainz_url]]) {
      if (typeof url !== "string" || !/^https?:\/\/[^\s]+$/i.test(url)) continue;
      const link = el("a", label);
      link.href = url; link.target = "_blank"; link.rel = "noopener noreferrer";
      links.append(link);
    }
    if (links.children.length) info.append(links);
    context.append(cover, info);
    return context;
  }
  function renderChange(item) {
    const row = el("article", null, "language-change-row");
    row.setAttribute("role", "listitem"); row.dataset.changeId = item.id;
    const meta = el("div", null, "language-change-meta");
    meta.append(el("strong", kindNames[item.kind] || item.kind),
      el("span", number(item.track_count) + (Number(item.track_count) === 1 ? " track" : " tracks")));
    const diff = el("div", null, "language-change-diff");
    const before = el("span", item.before, "language-change-before");
    before.setAttribute("aria-label", "Current name: " + item.before);
    const after = el("strong", item.after, "language-change-after");
    after.setAttribute("aria-label", "Proposed name: " + item.after);
    const arrow = el("span", "→", "language-change-arrow"); arrow.setAttribute("aria-hidden", "true");
    diff.append(before, arrow, after);
    const actions = el("div", null, "language-change-actions");
    const itemStatus = status(item.status);
    const available = ![false, 0].includes(item.current) && ![false, 0].includes(item.present);
    actions.append(el("span", statusNames[itemStatus], "language-change-state language-state-" + itemStatus));
    const buttons = [];
    function action(label, value, secondary = false) {
      const button = el("button", label, secondary ? "secondary" : "");
      button.type = "button"; button.dataset.action = value;
      button.disabled = ui.pending.has(item.id);
      button.addEventListener("click", () => { void decide(item, value); });
      buttons.push(button); actions.append(button);
    }
    if (available && itemStatus === "waiting") {
      action("Approve", "approve"); action("Do not approve", "reject", true);
    } else if (available && itemStatus === "not_approved") action("Approve", "approve");
    else if (available && itemStatus === "failed") action("Retry", "retry");
    ui.buttons.set(item.id, buttons);
    const details = el("div", null, "language-change-details");
    details.append(diff);
    if (item.track) details.append(renderTrackContext(item.track, item.track_count));
    row.append(meta, details, actions);
    if (item.error) row.append(el("p", item.error, "language-change-error error-text"));
    return row;
  }
  async function load({background = false, writeHistory = false} = {}) {
    if (!state.user || !visible() || (background && (document.hidden || ui.loading))) return;
    clearTimeout(ui.timer); ui.timer = null;
    if (ui.user !== state.user) { reset(); ui.user = state.user; }
    const user = ui.user, generation = ui.generation, serial = ++ui.serial;
    const active = () => current(user, generation) && serial === ui.serial;
    const target = route();
    if (writeHistory) routeWrite(target);
    const query = new URLSearchParams({user_id: user, status: target.status, q: target.q,
      page: String(ui.page), page_size: String(target.pageSize)});
    ui.loading = true; controls();
    if (!background) message("Loading changes…");
    let delay = 30000, initialScan = false;
    try {
      const data = await api("/api/catalogue/language-changes?" + query, undefined, "GET", active);
      if (!data || !active()) return;
      updateCounts(data.counts || {}); scanStatus(data.scan);
      ui.page = Math.max(1, Number(data.page) || 1); ui.pages = Math.max(1, Number(data.pages) || 1);
      byId("languagePage").textContent = "Page " + number(ui.page) + " of " + number(ui.pages);
      if (ui.page !== target.page) routeWrite(route(), true);
      const items = data.items || [], signature = JSON.stringify([user, target.status, target.q, ui.page, items]);
      if (signature !== ui.signature) {
        ui.signature = signature; ui.buttons.clear();
        byId("languageChangesList").replaceChildren(...items.map(renderChange));
        if (!items.length) byId("languageChangesList").append(el("p", "No changes in this view.", "language-empty"));
      }
      const total = Number(data.total || 0), size = pageSize(data.page_size || target.pageSize);
      const start = total ? (ui.page - 1) * size + 1 : 0;
      message(number(start) + "–" + number(total ? Math.min(total, start + items.length - 1) : 0) + " of " + number(total) + " changes");
      delay = ui.scanRunning || Number(ui.counts.processing) > 0 ? 3000 : 30000;
      initialScan = !ui.scanStarted && (!data.scan?.state || ["idle", "not_started"].includes(data.scan.state));
      if (data.scan?.state && !initialScan) ui.scanStarted = true;
    } catch (error) {
      if (active()) message(error.message || String(error), true);
    } finally {
      if (active()) {
        ui.loading = false; controls();
        if (!document.hidden) ui.timer = setTimeout(() => { ui.timer = null; void load({background: true}); }, delay);
      }
    }
    if (initialScan && active()) void refresh();
  }
  async function refresh() {
    if (!visible() || !ui.user || ui.refreshing || ui.scanRunning) return;
    const user = ui.user, generation = ui.generation;
    const active = () => current(user, generation);
    ui.scanStarted = true; ui.refreshing = true; controls();
    try {
      const result = await api("/api/catalogue/language-changes/refresh", {user_id: user}, "POST", active);
      if (!active()) return;
      scanStatus({state: result?.state || "running"});
      await load();
    } catch (error) {
      if (active()) message(error.message || String(error), true);
    } finally {
      if (active()) { ui.refreshing = false; controls(); }
    }
  }
  async function decide(item, action) {
    if (!visible() || !ui.user || ui.pending.has(item.id)) return;
    const user = ui.user, generation = ui.generation;
    const active = () => current(user, generation);
    ui.pending.add(item.id); controls();
    try {
      await api("/api/catalogue/language-changes/" + encodeURIComponent(item.id) + "/decision",
        {user_id: user, revision: item.revision, action}, "POST", active);
      if (active()) await load();
    } catch (error) {
      if (active()) message(error.message || String(error), true);
    } finally {
      if (active()) { ui.pending.delete(item.id); controls(); }
    }
  }
  async function enter() { await load(); }
  async function openRoute(value) {
    if (ui.user !== state.user) { reset(); ui.user = state.user; }
    ui.page = Number.isSafeInteger(value.page) && value.page > 0 ? value.page : 1;
    byId("languageQuery").value = value.q || "";
    byId("languageStatusFilter").value = status(value.status);
    byId("languagePageSize").value = String(pageSize(value.pageSize));
    await load();
  }
  byId("languageFilterForm").addEventListener("submit", event => {
    event.preventDefault(); ui.page = 1; void load({writeHistory: true});
  });
  for (const id of ["languageStatusFilter", "languagePageSize"])
    byId(id).addEventListener("change", () => { ui.page = 1; void load({writeHistory: true}); });
  byId("languagePrev").addEventListener("click", () => {
    if (!ui.loading && ui.page > 1) { ui.page--; void load({writeHistory: true}); }
  });
  byId("languageNext").addEventListener("click", () => {
    if (!ui.loading && ui.page < ui.pages) { ui.page++; void load({writeHistory: true}); }
  });
  byId("languageRefresh").addEventListener("click", () => { void refresh(); });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { clearTimeout(ui.timer); ui.timer = null; }
    else if (visible()) void load({background: true});
  });
  return {enter, leave, reset, openRoute, load, refresh, decide, route};
})();
