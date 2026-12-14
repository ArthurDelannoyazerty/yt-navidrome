/* Catalogue sections share navigation, but load only their visible workspace. */
"use strict";
window.CatalogueTabs = (() => {
  const sections = new Set(["search", "cache", "language", "audio-analysis", "audio-editor"]);
  const links = () => document.querySelectorAll("[data-catalogue-tab]");
  function updateLinks() {
    for (const link of links()) {
      const section = link.dataset.catalogueTab;
      const url = window.IngestorRouter?.build({user: state.user, tab: "catalogue", section});
      if (url) link.href = url;
      link.setAttribute("aria-current", section === state.catalogueView ? "page" : "false");
    }
  }
  function show(section) {
    state.catalogueView = sections.has(section) ? section : "search";
    for (const panel of document.querySelectorAll("[data-catalogue-panel]")) {
      panel.hidden = panel.dataset.cataloguePanel !== state.catalogueView;
    }
    updateLinks();
  }
  function leave() {
    window.CatalogueUI?.leave();
    window.LanguageUI?.leave();
    window.AudioAnalysisUI?.leave();
    window.AudioEditorUI?.leave();
  }
  function reset() {
    leave();
    window.AudioAnalysisUI?.reset();
    window.AudioEditorUI?.reset();
    show("search");
  }
  async function enter() {
    show(state.catalogueView);
    if (!state.user || state.tab !== "catalogue") return;
    if (state.catalogueView === "language") await window.LanguageUI?.enter();
    else if (state.catalogueView === "audio-analysis") await window.AudioAnalysisUI?.enter();
    else if (state.catalogueView === "audio-editor") await window.AudioEditorUI?.enter();
    else await window.CatalogueUI?.enter();
  }
  async function select(section, {noHistory = false, skipEnter = false} = {}) {
    if (!sections.has(section)) return;
    if (section !== state.catalogueView) leave();
    show(section);
    if (!noHistory) routeWrite(section === "language" && window.LanguageUI
      ? window.LanguageUI.route() : pageRoute("catalogue", {section}));
    if (!skipEnter) await enter();
  }
  async function openRoute(route) {
    const section = route.section || "search";
    await select(section, {noHistory: true, skipEnter: true});
    if (section === "search") await window.CatalogueUI?.openRoute(route);
    else if (section === "language") await window.LanguageUI?.openRoute(route);
    else if (section === "audio-analysis") await window.AudioAnalysisUI?.openRoute(route);
    else if (section === "audio-editor") await window.AudioEditorUI?.openRoute(route);
    else await enter();
  }
  for (const link of links()) link.addEventListener("click", event => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey ||
        (event.button != null && event.button !== 0)) return;
    event.preventDefault();
    void select(link.dataset.catalogueTab).catch(error => notice(error.message, true));
  });
  return {enter, leave, reset, select, openRoute, updateLinks};
})();
