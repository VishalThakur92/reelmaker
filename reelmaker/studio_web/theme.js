// Studio light / dark mode. Loaded first in <head> on every page (Projects too, which has no studio.js),
// so the mode is on <html data-mode> before anything is painted: no flash of the other mode.
//
// The choice is a browser setting, not part of a reel: it lives in localStorage "studio_theme"
// ("dark" | "light" | "system"; absent = dark), which is not a section key in studio.js KEYS, so it is
// never saved into master.json and never marks anything unsaved. studio.css holds the colours
// (html[data-mode=light] overrides the Graphite tokens). Canvas drawings that paint with the tokens
// listen for the "studio-theme" event on window and re-read them.
(function () {
  const KEY = "studio_theme", MODES = ["dark", "light", "system"];
  const NAME = { dark: "Dark", light: "Light", system: "System" };
  const ICON = {
    dark: '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
    light: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    system: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/><path d="M12 7v6a3 3 0 0 0 0-6z" fill="currentColor" stroke="none"/>',
  };
  const mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;
  const pref = () => { let v = null; try { v = localStorage.getItem(KEY); } catch (e) {} return MODES.includes(v) ? v : "dark"; };
  const resolve = p => p === "system" ? (mq && mq.matches ? "light" : "dark") : p;
  const buttons = [];
  function paintButton(b) {
    const p = pref(), next = MODES[(MODES.indexOf(p) + 1) % MODES.length];
    const t = `Theme: ${NAME[p]}${p === "system" ? ` (${NAME[resolve(p)].toLowerCase()} now)` : ""}. Click for ${NAME[next]}`;
    b.innerHTML = `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON[p]}</svg>`;
    b.title = t; b.setAttribute("aria-label", t); b.dataset.mode = p;
  }
  function apply() {
    const h = document.documentElement, p = pref(), m = resolve(p), changed = h.dataset.mode !== m;
    h.dataset.mode = m; h.dataset.modePref = p;
    buttons.forEach(paintButton);
    if (changed) window.dispatchEvent(new CustomEvent("studio-theme", { detail: { mode: m, pref: p } }));
  }
  function set(p) {
    if (!MODES.includes(p)) return;
    try { if (p === "dark") localStorage.removeItem(KEY); else localStorage.setItem(KEY, p); } catch (e) {}
    apply();
  }
  // A compact icon button that cycles Dark -> Light -> System. Pages put it where they like.
  function button() {
    const b = document.createElement("button");
    b.type = "button"; b.className = "btn ghost icon studio-theme-btn";
    b.onclick = () => set(MODES[(MODES.indexOf(pref()) + 1) % MODES.length]);
    buttons.push(b); paintButton(b);
    return b;
  }
  window.STUDIO_THEME = { KEY, MODES, pref, mode: () => resolve(pref()), set, button };
  apply();
  // follow the system while on System, and a change made in another tab
  // (and on focus / becoming visible, in case the change event was missed while the tab was in the background)
  if (mq) { const f = () => { if (pref() === "system") apply(); }; mq.addEventListener ? mq.addEventListener("change", f) : mq.addListener(f);
    window.addEventListener("focus", f); document.addEventListener("visibilitychange", f); }
  window.addEventListener("storage", e => { if (e.key === KEY || e.key === null) apply(); });
})();
