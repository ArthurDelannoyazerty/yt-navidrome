/* Automatic enrichment: read-only results and retries, scoped to one library. */
"use strict";
window.AudioAnalysisUI = (() => {
  const byId = id => document.getElementById(id);
  const ui = {user: null, serial: 0, page: 1, pages: 1, timer: null,
    loading: false, retrying: false, engineBlocked: false, counts: {}, lastSignature: null};
  const visible = () => state.tab === "catalogue" && state.catalogueView === "audio-analysis";
  const active = (user, serial) => visible() && user === state.user &&
    user === ui.user && serial === ui.serial;
  const number = value => Math.max(0, Number(value) || 0).toLocaleString();
  const el = (tag, text, cls) => {
    const result = document.createElement(tag);
    if (text != null) result.textContent = String(text);
    if (cls) result.className = cls;
    return result;
  };
  const statusNames = {queued: "Queued", pending: "Queued", running: "Analyzing",
    complete: "Complete", failed: "Failed", blocked: "Blocked", deferred: "Waiting to retry"};
  const contextNames = {anime: "Anime", anime_ost: "Anime soundtrack",
    video_game: "Video game soundtrack", video_game_ost: "Video game soundtrack",
    "video-game": "Video game soundtrack", film: "Film soundtrack", film_ost: "Film soundtrack",
    soundtrack: "Soundtrack", other: "Other music", normal: "Other music", unknown: "Unclassified"};
  const score = value => {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return Math.round(Math.max(0, Math.min(1, Number(value))) * 100) + "%";
  };
  const labels = value => Array.isArray(value)
    ? value.map(item => typeof item === "string" ? item : item?.name || item?.label).filter(Boolean)
    : typeof value === "string" ? [value] : [];
  const summary = value => {
    byId("audioAnalysisStatus").textContent = value;
    byId("audioAnalysisStatus").className = "hint";
  };
  function route() {
    return {user: state.user, tab: "catalogue", section: "audio-analysis", page: ui.page,
      q: byId("audioAnalysisQuery").value.trim(), status: byId("audioAnalysisStatusFilter").value || "all"};
  }
  function leave() {
    clearTimeout(ui.timer); ui.timer = null;
    ui.serial++; ui.loading = false;
  }
  function reset() {
    leave(); ui.user = null; ui.page = 1; ui.pages = 1; ui.counts = {};
    ui.retrying = false; ui.engineBlocked = false; ui.lastSignature = null;
    byId("audioAnalysisResults").replaceChildren();
    byId("audioAnalysisQuery").value = "";
    byId("audioAnalysisStatusFilter").value = "all";
    byId("audioAnalysisPageSize").value = "50";
    byId("audioAnalysisEngine").textContent = "Checking the analysis engine…";
    byId("audioAnalysisEngine").hidden = false;
    byId("audioAnalysisProgress").value = 0;
    byId("audioAnalysisProgressText").textContent = "";
    for (const id of ["Eligible", "Complete", "Queued", "Running", "Failed"])
      byId("audioAnalysis" + id).textContent = "—";
    byId("audioAnalysisPage").textContent = "Page 1 of 1";
    summary(""); controls();
  }
  function controls() {
    byId("audioAnalysisPrev").disabled = ui.loading || ui.page <= 1;
    byId("audioAnalysisNext").disabled = ui.loading || ui.page >= ui.pages;
    byId("audioAnalysisRetry").disabled = ui.retrying || !ui.user ||
      !(ui.engineBlocked || Number(ui.counts.failed || 0) + Number(ui.counts.blocked || 0));
    byId("audioAnalysisRetry").textContent = ui.retrying ? "Retrying…" : ui.engineBlocked ? "Retry analysis setup" : "Retry failed analyses";
  }
  function renderEngine(data) {
    const engine = data.engine || {}, counts = data.counts || {};
    ui.counts = counts;
    ui.engineBlocked = String(engine.status || "").toLowerCase() === "blocked";
    const healthy = data.enabled && engine.available && !ui.engineBlocked;
    const label = !data.enabled ? "Automatic analysis is disabled."
      : healthy ? "" : engine.message || "Analysis is waiting for its engine.";
    byId("audioAnalysisEngine").textContent = label;
    byId("audioAnalysisEngine").hidden = Boolean(healthy);
    byId("audioAnalysisEngine").className = data.enabled && !engine.available ? "hint analysis-engine-waiting" : "hint";
    for (const [id, value] of Object.entries({Eligible: counts.eligible, Complete: counts.complete,
      Queued: counts.queued, Running: counts.running,
      Failed: Number(counts.failed || 0) + Number(counts.blocked || 0)}))
      byId("audioAnalysis" + id).textContent = number(value);
    const eligible = Number(counts.eligible || 0), complete = Number(counts.complete || 0);
    byId("audioAnalysisProgress").max = Math.max(1, eligible);
    byId("audioAnalysisProgress").value = Math.min(complete, eligible);
    byId("audioAnalysisProgressText").textContent = eligible
      ? number(complete) + " / " + number(eligible) + " eligible tracks complete."
      : "No approved recordings are ready for analysis in this library yet.";
  }
  function renderMood(value) {
    if (Array.isArray(value)) return value.map(item => typeof item === "string" ? item :
      [item?.name || item?.label, item?.score == null ? "" : score(item.score)].filter(Boolean).join(" ")).filter(Boolean).join(", ") || "—";
    if (value && typeof value === "object") return Object.entries(value)
      .sort((a, b) => Number(b[1]) - Number(a[1])).slice(0, 4)
      .map(([name, value]) => name + " " + score(value)).join(", ") || "—";
    return typeof value === "string" ? value : "—";
  }
  function renderTrack(item) {
    const analysis = item.analysis || {}, row = el("tr"), info = el("td");
    row.dataset.trackId = item.track_id;
    const title = el("a", item.title || "Untitled recording", "analysis-track-link");
    title.href = window.IngestorRouter?.build({user: ui.user, tab: "music", trackId: item.track_id}) || "/";
    title.addEventListener("click", event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey ||
          (event.button != null && event.button !== 0)) return;
      event.preventDefault();
      const target = {user: ui.user, tab: "music", trackId: item.track_id};
      routeWrite(target);
      void restoreBrowserRoute(target).catch(error => notice(error.message, true));
    });
    const status = String(item.status || "queued").toLowerCase();
    info.append(title, el("small", item.artist || "Unknown artist", "analysis-artist"),
      el("span", statusNames[status] || status, "analysis-job-state"));
    if (item.error) info.append(el("small", item.error, "analysis-row-error"));
    if (item.metadata_pending || ["pending", "partial"].includes(analysis.metadata_status))
      info.append(el("small", "MusicBrainz enrichment is pending and retries automatically.", "analysis-source"));
    if (item.updated_at) info.append(el("small", time(item.updated_at), "analysis-updated"));
    if (["failed", "blocked"].includes(status)) {
      const retryButton = el("button", "Retry", "secondary"); retryButton.type = "button";
      retryButton.addEventListener("click", () => {
        if (retryButton.disabled) return;
        retryButton.disabled = true;
        void retry(item.track_id).finally(() => { retryButton.disabled = false; });
      });
      info.append(retryButton);
    }
    const tempo = el("td");
    const bpm = Number(analysis.bpm);
    tempo.append(el("strong", analysis.bpm != null && Number.isFinite(bpm) && bpm > 0
      ? String(Math.round(bpm * 10) / 10) : "—"));
    const key = typeof analysis.key === "string" ? analysis.key : analysis.key
      ? [analysis.key.key || analysis.key.name, analysis.key.scale].filter(Boolean).join(" ") : "";
    tempo.append(el("small", key || "Key unavailable"));
    const genre = el("td");
    genre.append(el("span", labels(analysis.genres).join(", ") || "Genre unavailable"));
    const contexts = labels(analysis.contexts).map(value => contextNames[value] || value);
    genre.append(el("small", contexts.join(", ") || "Origin unclassified", "analysis-context"));
    const source = analysis.provenance?.genre_source || analysis.provenance?.genres;
    if (typeof source === "string") genre.append(el("small", source, "analysis-source"));
    row.append(info, tempo, genre, el("td", score(analysis.energy)),
      el("td", score(analysis.danceability)), el("td", renderMood(analysis.moods)),
      el("td", score(analysis.instrumental)));
    return row;
  }
  async function load({background = false, writeHistory = false} = {}) {
    if (!state.user || !visible() || (background && (document.hidden || ui.loading))) return;
    clearTimeout(ui.timer); ui.timer = null;
    if (ui.user !== state.user) { reset(); ui.user = state.user; }
    const user = ui.user, serial = ++ui.serial;
    const pageSize = [25, 50, 100].includes(Number(byId("audioAnalysisPageSize").value))
      ? Number(byId("audioAnalysisPageSize").value) : 50;
    const query = new URLSearchParams({user_id: user, page: String(ui.page), page_size: String(pageSize),
      status: byId("audioAnalysisStatusFilter").value || "all", q: byId("audioAnalysisQuery").value.trim()});
    ui.loading = true; controls();
    if (!background) summary("Loading audio analysis…");
    let delay = 30000;
    try {
      const data = await api("/api/audio-analysis?" + query, undefined, "GET", () => active(user, serial));
      if (!data || !active(user, serial)) return;
      renderEngine(data);
      ui.page = Number(data.page) || 1; ui.pages = Math.max(1, Number(data.pages) || 1);
      byId("audioAnalysisPage").textContent = "Page " + number(ui.page) + " of " + number(ui.pages);
      const items = data.items || [], signature = JSON.stringify([user, items]);
      if (signature !== ui.lastSignature) {
        ui.lastSignature = signature;
        const body = byId("audioAnalysisResults");
        body.replaceChildren(...items.map(renderTrack));
        if (!items.length) {
          const row = el("tr"), cell = el("td", "No tracks match these filters.", "analysis-empty");
          cell.colSpan = 7; row.append(cell); body.append(row);
        }
      }
      const total = Number(data.total || 0), size = Number(data.page_size) || pageSize;
      const start = total ? (ui.page - 1) * size + 1 : 0;
      summary("Showing " + number(start) + "–" + number(Math.min(total, start + items.length - 1)) +
        " of " + number(total) + " matching tracks.");
      if (writeHistory) routeWrite(route());
      delay = Number(ui.counts.queued || 0) + Number(ui.counts.running || 0) > 0 ? 5000 : 30000;
    } catch (error) {
      if (active(user, serial)) {
        byId("audioAnalysisStatus").textContent = error.message || String(error);
        byId("audioAnalysisStatus").className = "error-text";
      }
    } finally {
      if (active(user, serial)) {
        ui.loading = false; controls();
        ui.timer = setTimeout(() => { ui.timer = null; void load({background: true}); }, delay);
      }
    }
  }
  async function retry(trackId) {
    if (!visible() || !ui.user || ui.retrying) return;
    const user = ui.user, serial = ui.serial;
    ui.retrying = true; controls();
    try {
      await api("/api/audio-analysis/retry", {user_id: user, ...(trackId ? {track_id: trackId} : {})}, "POST",
        () => active(user, serial));
      if (!active(user, serial)) return;
      summary("Analysis queued for another attempt.");
      await load();
    } catch (error) {
      if (active(user, serial)) {
        byId("audioAnalysisStatus").textContent = error.message || String(error);
        byId("audioAnalysisStatus").className = "error-text";
      }
    } finally {
      if (user === ui.user) { ui.retrying = false; controls(); }
    }
  }
  async function enter() { await load(); }
  async function openRoute(value) {
    if (ui.user !== state.user) { reset(); ui.user = state.user; }
    ui.page = value.page || 1;
    byId("audioAnalysisQuery").value = value.q || "";
    byId("audioAnalysisStatusFilter").value = value.status || "all";
    if (!byId("audioAnalysisStatusFilter").value) byId("audioAnalysisStatusFilter").value = "all";
    await load();
  }
  byId("audioAnalysisFilterForm").addEventListener("submit", event => {
    event.preventDefault(); ui.page = 1; void load({writeHistory: true});
  });
  byId("audioAnalysisStatusFilter").addEventListener("change", () => {
    ui.page = 1; void load({writeHistory: true});
  });
  byId("audioAnalysisPageSize").addEventListener("change", () => {
    ui.page = 1; void load({writeHistory: true});
  });
  byId("audioAnalysisPrev").addEventListener("click", () => {
    if (ui.page > 1 && !ui.loading) { ui.page--; void load({writeHistory: true}); }
  });
  byId("audioAnalysisNext").addEventListener("click", () => {
    if (ui.page < ui.pages && !ui.loading) { ui.page++; void load({writeHistory: true}); }
  });
  byId("audioAnalysisRefresh").addEventListener("click", () => { void load(); });
  byId("audioAnalysisRetry").addEventListener("click", () => { void retry(); });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { clearTimeout(ui.timer); ui.timer = null; }
    else if (visible()) void load({background: true});
  });
  return {enter, leave, reset, openRoute, load, retry, route};
})();
