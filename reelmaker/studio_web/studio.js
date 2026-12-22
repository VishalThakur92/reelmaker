// Shared by every Studio console: the top bar, one shared state, and Save to the master file.
// Loaded in <head>, before the page's own script, so saved choices are in place when the page starts.
//
// All consoles share the same browser storage, so an edit in one is seen by the others as soon as
// they are opened. The reel itself (the shot list plus its music start) lives in ONE key,
// "shots_state", which both the storyboard and the shot console read and write.
(function () {
  const PAGES = [
    ["index.html", null, "Studio"],
    ["picks.html", "picks", "1 Clips"],
    ["storyboard.html", "music", "2 Music & storyboard"],
    ["transitions.html", "transitions", "3 Transitions"],
    ["shots.html", "shots", "4 Shot console"],
    ["look.html", "shots", "5 Look"],            // the look is part of the reel, saved with it
    ["post.html", "post", "6 Post"],             // hook text, caption, hashtags: what goes on Instagram
  ];
  const KEYS = {                       // which browser-storage keys belong to each master section
    picks: k => k === "picks" || k === "hidden",
    music: k => k === "music_sec" || k.startsWith("mal4_"),   // "mal4_sec" in masters saved before the Studio was generic
    transitions: k => k === "fx_choice",
    shots: k => k === "shots_state",
    post: k => k === "post_state",
  };
  const SECTIONS = Object.keys(KEYS);
  const sectionOf = k => SECTIONS.find(s => KEYS[s](k));
  const file = (location.pathname.split("/").pop() || "index.html");
  const page = PAGES.find(p => p[0] === file) || PAGES[0];
  const section = page[1];
  window.STUDIO = { section, master: null };
  // Graphite: pages that opt in (<html data-theme="graphite">) get the new top bar, with the steps as tabs.
  // Pages not converted yet keep the old bar, so the Studio can move over one page at a time.
  const GRAPHITE = document.documentElement.dataset.theme === "graphite";
  const ICON = {
    home: '<path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/>',
    film: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 4v16M17 4v16M3 9h4M3 15h4M17 9h4M17 15h4"/>',
    music: '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
    swap: '<path d="M4 8h14l-3-3"/><path d="M20 16H6l3 3"/>',
    shots: '<rect x="3" y="5" width="5" height="14" rx="1"/><rect x="10" y="5" width="5" height="14" rx="1"/><rect x="17" y="5" width="4" height="14" rx="1"/>',
    look: '<circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 0 0 18z" fill="currentColor" stroke="none"/>',
    send: '<path d="M21 3L10 14"/><path d="M21 3l-7 18-4-7-7-4z"/>',
    grid: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
    play: '<path d="M7 4l13 8-13 8z"/>',
    up: '<path d="M12 15V3M7 8l5-5 5 5"/><path d="M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>',
    chev: '<path d="M6 9l6 6 6-6"/>',
    help: '<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6V14"/><path d="M12 17.5v.01"/>',
    x: '<path d="M6 6l12 12M18 6L6 18"/>',
    heart: '<path d="M12 20s-7-4.5-7-10a4 4 0 0 1 7-2.6A4 4 0 0 1 19 10c0 5.5-7 10-7 10z"/>',
    check: '<path d="M5 12l5 5 9-10"/>',
    alert: '<path d="M12 3l10 18H2z"/><path d="M12 10v4M12 17.5v.01"/>',
    video: '<rect x="2" y="6" width="14" height="12" rx="2"/><path d="M16 10.5l6-3.5v10l-6-3.5z"/>',
    photo: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.8"/><path d="M21 16l-5-5-10 9"/>',
    empty: '<rect x="3" y="4" width="18" height="16" rx="2" stroke-dasharray="3 2.6"/>',
    trash: '<path d="M4 7h16"/><path d="M9 7V4h6v3"/><path d="M6 7l1 13h10l1-13"/>',
  };
  const ico = n => `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON[n] || ""}</svg>`;
  window.STUDIO.icon = ico;
  window.STUDIO.graphite = GRAPHITE;
  // Hover to play: no video plays by itself. It shows its frame and plays only while the mouse is over
  // `area` (default: the video itself), then pauses where it is. Returns a function that says whether
  // it is hovered, for previews drawn on a canvas (STUDIO.hovering(el) does the same for any element).
  window.STUDIO.hoverPlay = function (v, area) {
    area = area || v;
    v.autoplay = false; v.removeAttribute("autoplay"); v.muted = true;
    if (!v.paused) v.pause();
    area.addEventListener("mouseenter", () => { area.dataset.hover = "1"; const p = v.play(); if (p) p.catch(() => {}); });
    area.addEventListener("mouseleave", () => { delete area.dataset.hover; if (v.muted) v.pause(); });   // an unmuted video was started on purpose
    return () => area.dataset.hover === "1";
  };
  window.STUDIO.hovering = function (el) {
    if (!el.dataset.hoverWired) {
      el.dataset.hoverWired = "1";
      el.addEventListener("mouseenter", () => { el.dataset.hover = "1"; });
      el.addEventListener("mouseleave", () => { delete el.dataset.hover; });
    }
    return el.dataset.hover === "1";
  };
  const RAIL = { "index.html": ["Overview", "home"], "picks.html": ["Clips", "film"], "storyboard.html": ["Music", "music"],
    "transitions.html": ["Transitions", "swap"], "shots.html": ["Shots", "shots"], "look.html": ["Look", "look"], "post.html": ["Post", "send"] };
  // The project the server had open when this page loaded (it names it on every answer). Another
  // tab, or `studio new`, can open another project later: this page then stops (staleProject).
  let pageProject = null;

  // ---- load the master synchronously so the page script sees the saved state
  try {
    const x = new XMLHttpRequest();
    x.open("GET", "/api/master", false);
    x.send();
    if (x.status === 200) { window.STUDIO.master = JSON.parse(x.responseText); pageProject = x.getResponseHeader("X-Studio-Project"); }
  } catch (e) { /* opened without the Studio server: work from browser storage only */ }
  window.STUDIO.project = pageProject;
  // Every POST from a console names that project, so the server refuses a save (or a render) meant for
  // a project that is no longer the open one instead of writing it into the other project's master.
  const origFetch = window.fetch;
  window.fetch = function (u, o) {
    if (pageProject && o && String(o.method || "").toUpperCase() === "POST") {
      const h = new Headers(o.headers || {}); h.set("X-Studio-Project", pageProject);
      o = Object.assign({}, o, { headers: h });
    }
    return origFetch.call(this, u, o);
  };
  const M = window.STUDIO.master || {};
  const dirtyKey = s => "studio_dirty_" + s;
  // A section's version: its unique save id (rev), or its save time for masters saved before
  // revs existed. The time alone is to the second, so the server's automatic reel fix right after
  // your save looked identical to your save, and the console kept (and re-sent) the old reel.
  const stamp = x => x ? String(x.rev || x.saved || "") : "";
  // Does browser storage hold exactly this saved state? A section with no unsaved edits must, so a
  // difference means the master was changed outside the Studio (its stamp alone can miss that).
  const sameState = (s, saved) => { const ks = Object.keys(localStorage).filter(KEYS[s]), o = saved || {};
    return ks.length === Object.keys(o).length && ks.every(k => k in o && String(o[k]) === localStorage.getItem(k)); };
  // The unpatched storage calls (the patch that marks sections unsaved is installed below): restoring
  // a saved state is not an edit.
  const orig = Storage.prototype.setItem, origRemove = Storage.prototype.removeItem;
  // Put a section's saved state from the master back into browser storage, exactly: its keys, nothing
  // else, and the stamp of the save it came from. Page load, a save pulled from another tab and Discard use it.
  const putBack = (s, sec) => { Object.keys(localStorage).filter(KEYS[s]).forEach(k => origRemove.call(localStorage, k));
    for (const [k, v] of Object.entries(sec.state || {})) orig.call(localStorage, k, v);
    orig.call(localStorage, "studio_loaded_" + s, stamp(sec)); };
  const clearSection = s => { Object.keys(localStorage).filter(KEYS[s]).forEach(k => localStorage.removeItem(k));
    localStorage.removeItem(dirtyKey(s)); localStorage.removeItem("studio_loaded_" + s); };
  // Browser storage belongs to the address (127.0.0.1:port), not to the project, so another project
  // served on the same port inherited this one's reel and saved it into its own master. Tie the
  // stored state to the project: the server's project id if it sends one, else the picker's catalogue.
  let myPid = "", restored = [];
  const explicit = id => !!id && !id.startsWith("clips:");    // a project id, not the catalogue-size guess
  if (window.STUDIO.master) {
    let pid = M.project ? String(M.project) : "";
    if (!pid) try { const x = new XMLHttpRequest(); x.open("HEAD", "clips.json", false); x.send();
      pid = x.status === 200 && x.getResponseHeader("Content-Length") ? "clips:" + x.getResponseHeader("Content-Length") : ""; } catch (e) {}
    const had = localStorage.getItem("studio_project"), kept = [];   // no catalogue = unknown, not another project
    if (pid && had && had !== pid && explicit(pid) && explicit(had)) {
      // Another project. Its unsaved edits (clip ids, a music section: all about ITS footage and song)
      // must not become this one's: they are put aside for it and come back when it is opened again.
      const d = SECTIONS.filter(s => localStorage.getItem(dirtyKey(s)));
      if (d.length) {
        const st = {};
        d.forEach(s => st[s] = { state: state(s), loaded: localStorage.getItem("studio_loaded_" + s) });
        localStorage.setItem("studio_stash_" + had, JSON.stringify({ put: new Date().toISOString(), sections: st }));
      }
      SECTIONS.forEach(clearSection);
      let back = null;
      try { back = JSON.parse(localStorage.getItem("studio_stash_" + pid) || "null"); } catch (e) {}
      if (back && back.sections) {
        for (const [s, v] of Object.entries(back.sections)) {
          if (!KEYS[s]) continue;
          for (const [k, val] of Object.entries(v.state || {})) if (KEYS[s](k)) localStorage.setItem(k, val);
          localStorage.setItem(dirtyKey(s), "1");
          if (v.loaded != null) localStorage.setItem("studio_loaded_" + s, v.loaded);   // so a newer save of the master still shows as a clash
          kept.push(s); restored.push(s);
        }
      }
      localStorage.removeItem("studio_stash_" + pid);
    } else if (pid && had && had !== pid) {
      // The catalogue-size id also changes inside one project (catalogue rebuilt), so unsaved edits are asked about.
      const d = SECTIONS.filter(s => localStorage.getItem(dirtyKey(s)));
      const keep = d.length && confirm("This looks like a different project (or its clip catalogue changed) since this browser last opened the Studio.\n\nUnsaved edits in: " + d.join(", ") + ".\n\nOK keeps them for this project; Cancel discards them and loads this project's master file.");
      SECTIONS.forEach(s => { if (keep && d.includes(s)) kept.push(s); else clearSection(s); });
    }
    if (pid) localStorage.setItem("studio_project", pid);
    myPid = pid;
    // A section this browser loaded or saved that the master does not have came from another master.
    for (const s of SECTIONS) if (!M[s] && !kept.includes(s) && localStorage.getItem("studio_loaded_" + s)) clearSection(s);
  }
  // Every section (not only this page's) is refreshed from the master unless it has unsaved edits,
  // so a save made on another page or another browser shows up here.
  for (const s of SECTIONS) {
    if (!M[s] || localStorage.getItem(dirtyKey(s))) continue;
    const saved = M[s].state || {};
    if (localStorage.getItem("studio_loaded_" + s) === stamp(M[s]) && sameState(s, saved)) continue;   // already in sync
    putBack(s, M[s]);
  }
  // A regrid (song.json "regrid": a newer beat tracker remade the grid, and the server moved a music start that sat on
  // the old one) cannot reach unsaved edits in this browser. Edits made before it (their section loaded from an older
  // save) that still start within 2 ms of the old start follow it here, and stay unsaved: saving them put the old
  // start back (or left the reel and the music section disagreeing). The server does the same on save (follow_regrid).
  let regridMoved = null;
  const preRegrid = ["music", "shots"].filter(s => M[s] && localStorage.getItem(dirtyKey(s)) && localStorage.getItem("studio_loaded_" + s) !== stamp(M[s]));
  if (preRegrid.length) try {
    const x = new XMLHttpRequest(); x.open("GET", "/api/song", false); x.send();
    const R = x.status === 200 ? (JSON.parse(x.responseText) || {}).regrid : null;
    if (R && isFinite(R.from) && isFinite(R.to)) {
      const near = o => o && typeof o.start === "number" && Math.abs(o.start - R.from) < 0.002;
      for (const k of preRegrid.flatMap(s => s === "music" ? ["music_sec", "mal4_sec"] : ["shots_state"])) {
        let v = null; try { v = JSON.parse(localStorage.getItem(k) || "null"); } catch (e) {}
        const o = k === "shots_state" ? v && v.music : v;
        if (near(o)) { o.start = R.to; orig.call(localStorage, k, JSON.stringify(v)); regridMoved = R; }
      }
    }
  } catch (e) {}

  // mark a section dirty whenever any page writes one of its keys
  // Browser storage is shared by every tab. Once a page of another project has loaded (it put this
  // project's edits aside), an edit made here would become that project's: refuse it.
  const takenOver = () => explicit(myPid) && explicit(localStorage.getItem("studio_project") || "") && localStorage.getItem("studio_project") !== myPid;
  Storage.prototype.setItem = function (k, v) {
    if (this === localStorage && sectionOf(k) && window.STUDIO.discarding) return;   // discarded: the page is reloading
    if (this === localStorage && sectionOf(k) && (window.STUDIO.stale || takenOver())) { staleProject(); return; }
    const same = this.getItem(k) === String(v);        // writing the same value is not an edit
    orig.call(this, k, v);
    const s = !same && this === localStorage && sectionOf(k);
    if (s) { orig.call(this, dirtyKey(s), "1"); window.STUDIO.paint && window.STUDIO.paint(); }
  };
  Storage.prototype.removeItem = function (k) {
    if (this === localStorage && sectionOf(k) && window.STUDIO.discarding) return;
    if (this === localStorage && sectionOf(k) && (window.STUDIO.stale || takenOver())) { staleProject(); return; }
    const had = this.getItem(k) !== null;
    origRemove.call(this, k);
    const s = had && this === localStorage && sectionOf(k);
    if (s) { orig.call(this, dirtyKey(s), "1"); window.STUDIO.paint && window.STUDIO.paint(); }
  };

  // ---- the shared reel, for pages that want it
  window.STUDIO.reel = function () {
    const sh = (window.STUDIO.master || {}).shots;      // the master as last read, not as at page load
    // The reel's music start follows the master's if the reel has none of its own yet. (Done here,
    // not by rewriting browser storage, which would then differ from the saved state.)
    // Likewise its song file: the reel's own, else the saved reel's, else the master's chosen song (a master
    // with no saved reel has only that one).
    const song = r => { const mf = (sh && sh.music && sh.music.file) || ((window.STUDIO.master || {}).music || {}).file;
      if (r && r.music && !r.music.file && mf) r.music = Object.assign({}, r.music, { file: mf }); return r; };
    try { const r = JSON.parse(localStorage.getItem("shots_state") || "null"); if (r) { if (!r.music && sh && sh.music) r.music = sh.music; return song(r); } } catch (e) {}
    return sh ? song({ shots: JSON.parse(JSON.stringify(sh.shots || [])), music: sh.music,
                  look: sh.look ? JSON.parse(JSON.stringify(sh.look)) : undefined }) : null;
  };
  window.STUDIO.setReel = function (r) { localStorage.setItem("shots_state", JSON.stringify(r)); };
  window.STUDIO.dirty = () => SECTIONS.filter(s => localStorage.getItem(dirtyKey(s)));
  // The clips marked Love or Maybe in the picker (saved or not), one entry per file.
  // Every console builds its clip choices from this, so changing picks reaches all of them.
  // Make sure every picked clip has a browser preview copy; the server makes missing ones on request.
  // Runs one at a time in the background and reports progress to an optional callback.
  window.STUDIO.warmProxies = async function (clips, onProgress) {
    const missing = [], failed = [];
    let have = null;            // one question for the lot (a HEAD per missing copy shows up as a console error)
    try { const r = await fetch("/api/files?dir=proxy", { cache: "no-store" }); if (r.ok) have = new Set((await r.json()).files); } catch (e) {}
    for (const c of clips) {
      if (have) { if (!have.has(c.proxy.replace(/^proxy\//, ""))) missing.push(c); continue; }
      try { const r = await fetch(c.proxy, { method: "HEAD" }); if (!r.ok) missing.push(c); } catch (e) {}
    }
    for (let i = 0; i < missing.length; i++) {
      onProgress && onProgress(missing[i], i, missing.length);
      try { const r = await fetch(missing[i].proxy, { headers: { Range: "bytes=0-0" } }); if (!r.ok) failed.push(missing[i]); }
      catch (e) { failed.push(missing[i]); }
    }
    onProgress && onProgress(null, missing.length, missing.length);
    // say which clips have no preview, instead of leaving their players black with no reason
    if (failed.length) toast(`Could not prepare a preview of <b>${failed.map(c => c.file).join(", ")}</b>: the source clip is missing or unreadable. Those shots stay black here; check the footage folder.`);
    return missing.length;
  };
  // The browser copy of a catalogue file: proxy/<file minus extension>.mp4, or proxy/<file>.mp4 when
  // another file shares the stem (A.MOV and A.MP4), so each has its own. Same rule as studio.py proxy_name.
  const stemOf = f => String(f).replace(/\.[^./]+$/, "");
  // A turned or mirrored clip's copy adds its orientation (proxy/IMG_1@t270.mp4, studio.py orient_tag).
  window.STUDIO.proxyOf = function (file, catalogue) {
    const s = stemOf(file).toLowerCase();
    const clash = (catalogue || []).some(i => i.file !== file && stemOf(i.file).toLowerCase() === s);
    const o = window.STUDIO.orientOf(file, catalogue);
    const tag = (o.turn || o.flip) ? "@" + (o.turn ? "t" + o.turn : "") + (o.flip ? "h" : "") : "";
    return "proxy/" + (clash ? file : stemOf(file)) + tag + ".mp4";
  };
  // A clip's orientation fix {turn: 0|90|180|270 clockwise, flip}: the first shot of the reel
  // that sets "turn"/"flip" (the Shots page's Rotate/Mirror), else its catalogue entry.
  // studio.py file_orients is the same rule; the build writes it as turn=/flip=.
  // A whole number of degrees counts modulo 360 (-90 is 270), as studio.py orient_of reads it.
  const orientIn = d => { let t = typeof d.turn === "number" && Number.isInteger(d.turn) ? ((d.turn % 360) + 360) % 360 : 0;
    return { turn: [90, 180, 270].includes(t) ? t : 0, flip: d.flip === true || d.flip === "h" || d.flip === "H" }; };
  const hasOrient = d => d && ("turn" in d || "flip" in d);
  window.STUDIO.orientOf = function (file, catalogue, shots) {
    if (!shots) { const r = window.STUDIO.reel(); shots = r && r.shots; }
    const s = (shots || []).find(x => x && x.file === file && hasOrient(x));
    if (s) return orientIn(s);
    const e = (catalogue || []).find(i => i.file === file && hasOrient(i));
    return e ? orientIn(e) : { turn: 0, flip: false };
  };
  // A point (fractions of width, height) of the upright picture on the picture turned by o:
  // each clockwise quarter turn takes (x, y) to (1 - y, x), the mirror x to 1 - x
  // (studio_setup.turn_point). unturn is the way back.
  const turnPoint = (x, y, o) => { for (let k = 0; k < (o.turn || 0) / 90; k++) [x, y] = [1 - y, x]; return [o.flip ? 1 - x : x, y]; };
  const unturn = (x, y, o) => { if (o.flip) x = 1 - x; for (let k = 0; k < (o.turn || 0) / 90; k++) [x, y] = [y, 1 - x]; return [x, y]; };
  window.STUDIO.turnPoint = turnPoint;
  // A shot's crop centre set on the picture turned by a, on the picture turned by b (studio.py
  // remap_xy): null stays null; a window placed by x alone (y null) keeps its place under a
  // mirror and goes back to automatic framing under a turn.
  window.STUDIO.remapXY = function (x, y, a, b) {
    const r3 = v => +v.toFixed(3);
    if ((a.turn || 0) === (b.turn || 0) && !!a.flip === !!b.flip || x == null) return [x, y];
    if (y == null) return (a.turn || 0) !== (b.turn || 0) ? [null, null] : [!!a.flip !== !!b.flip ? r3(1 - x) : x, null];
    const [ux, uy] = unturn(x, y, a), [nx, ny] = turnPoint(ux, uy, b);
    return [r3(nx), r3(ny)];
  };
  // Portrait as the reel sees it: a quarter turn swaps the catalogue's "vertical" (default framing:
  // x null for portrait, 0.5 for landscape).
  window.STUDIO.isVertical = (it, catalogue) => !!it.vertical !== !!(window.STUDIO.orientOf(it.file, catalogue).turn % 180);
  window.STUDIO.pickedClips = function (catalogue) {
    let st = {};
    try { st = JSON.parse(localStorage.getItem("picks") || "{}"); } catch (e) {}
    const by = {};
    for (const it of catalogue) {
      const mark = st[it.id];
      if (mark !== "love" && mark !== "ok") continue;
      let d = by[it.file];
      if (!d) {
        const o = window.STUDIO.orientOf(it.file, catalogue);
        d = by[it.file] = { file: it.file, proxy: window.STUDIO.proxyOf(it.file, catalogue), dur: it.dur,
          vertical: window.STUDIO.isVertical(it, catalogue), hdr: it.hdr, light: it.light, subject: it.subject, ids: [], windows: [], previews: [], love: false };
        if (o.turn || o.flip) Object.assign(d, o);
      }
      d.ids.push(it.id); d.windows.push([it.start, it.end]); d.previews.push(it.clip); d.love = d.love || mark === "love";
      if (it.still) window.STUDIO.asStill(d, it, catalogue);
    }
    return Object.values(by).sort((a, b) => (b.love - a.love) || (a.ids[0] - b.ids[0]));
  };
  // Photos. A catalogue entry with still:true is a photo: its window is the hold (0..end),
  // crop {x,y} the centre of its 9:16 window (optional scale 1-4 tightens it; at scale 1 the
  // window is the photo's full height, so only x moves it), kenburns its move (in, out, left, right, off).
  // Its browser copy is a still video PROXY_STILL s long, so every page seeks and crops it
  // like a clip; dur is set to that length so no page slows or trims a photo to fit.
  const STILL_RE = /\.(jpe?g|png|webp|tiff?|bmp|heic|heif|hif|avif|dng|cr2|cr3|nef|arw|raf|orf|rw2|pef|srw)$/i;
  window.STUDIO.PROXY_STILL = 10;
  window.STUDIO.KB = ["in", "out", "left", "right"];
  window.STUDIO.isStill = f => STILL_RE.test(String(f || ""));
  // The catalogue keeps crop on the upright picture (setup's, and what a reviewer sees), so a turn
  // or mirror added later cannot leave it on the wrong picture; d.crop is it on the clip's turned
  // picture (studio_setup.turned_crop), which is what a shot's x/y are on.
  window.STUDIO.asStill = function (d, it, catalogue) {
    const o = window.STUDIO.orientOf(it.file, catalogue || [it]);
    let cr = it.crop || null;
    if (cr && (o.turn || o.flip)) { const [x, y] = turnPoint(cr.x == null ? 0.5 : +cr.x, cr.y == null ? 0.5 : +cr.y, o);
      cr = Object.assign({}, cr, { x: +x.toFixed(4), y: +y.toFixed(4) }); }
    d.still = true; d.hold = +(it.end - it.start).toFixed(3); d.crop = cr; d.kenburns = it.kenburns || "in";
    d.dur = window.STUDIO.PROXY_STILL;
    return d;
  };
  // The shot keys a photo sets when it goes into a shot (studio.py still_shot is the same rule).
  window.STUDIO.stillShot = function (c) {
    const cr = c.crop || {}, kb = c.kenburns || "in", z = Math.min(4, Math.max(1, +cr.scale || 1));
    const o = { file: c.file, in: 0, speed: 1, ramp: null, reverse: false, scale: z > 1.0005 ? +z.toFixed(3) : null,
                x: +(cr.x == null ? 0.5 : cr.x).toFixed(3), y: +(cr.y == null ? 0.5 : cr.y).toFixed(3) };
    if (window.STUDIO.KB.includes(kb)) Object.assign(o, { kb, zoom: true });
    else if (kb === "off") Object.assign(o, { kb: null, zoom: false });
    else Object.assign(o, { kb: null, zoom: true });
    return o;
  };
  // A small "Photo" badge for a preview (Graphite: one quiet label, no colour).
  // photo or video, at a glance: a small camera or picture icon for a clip's badge (the Music page's tiles, tray and board)
  window.STUDIO.kindIcon = still => `<svg class="ico kind-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" role="img" aria-label="${still ? "Photo" : "Video"}"><title>${still ? "Photo" : "Video"}</title>${ICON[still ? "photo" : "video"]}</svg>`;
  // An empty slot of the reel ("Delete from reel" on the Music page): {gap: true, in: 0, dur[, trans]}, no file.
  // It keeps its place, its length and the transition into it; the build renders it black (studio.is_gap,
  // edit.GAP_NAME) with the music going on. Every page that reads shot.file asks isGap first.
  window.STUDIO.isGap = s => !!(s && s.gap === true);
  window.STUDIO.gapOf = s => { const g = { gap: true, in: 0, dur: +s.dur }; if (s.trans) g.trans = s.trans; return g; };
  // the icon an empty slot carries where a clip shows its photo or video icon
  window.STUDIO.gapIcon = () => `<svg class="ico kind-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" role="img" aria-label="Empty"><title>Empty: plays black</title>${ICON.empty}</svg>`;
  // a shot's badge icon: empty slot, photo or video (isPhoto: the page's own test, which knows the clip list)
  window.STUDIO.shotIcon = (s, isPhoto) => window.STUDIO.isGap(s) ? window.STUDIO.gapIcon() : window.STUDIO.kindIcon(!!isPhoto);
  window.STUDIO.photoBadge = () => '<span class="photo-badge" title="A photo: held on screen with a slow Ken Burns move">Photo</span>';

  // ---- speed ramps: how much of its clip a shot plays (the one copy for every page and the preview).
  // motion.keyframes / speed_at / source_curve / source_span, ported line for line: the same 1/1200 s
  // trapezoid sum in the same order, so the pages agree with the build (measured: guide 9.5). A build
  // plays only preset@hit (studio.shot_lines writes the hit with 3 decimals and the length with 4), so
  // the default fast and slow speeds apply; a ramp sets the shot's speed, so the shot's own speed is
  // ignored, as the engine ignores it. No hit: the build puts it on a beat; 45% of the shot here, and
  // fitRamp writes that hit into the shot, so the build plays what the page checked (the pre-check,
  // studio.ramp_problems, checks a hit-less ramp at the hit the engine could pick that needs the most).
  const RAMP = { EASE: 0.28, FAST: 2.2, SLOW: 0.4, STEP: 1 / 1200, PRESETS: ["smash", "bounce", "rush"] };
  function rampKeyframes(r, d) {
    const h = Math.min(Math.max(r.hit != null ? +r.hit : d * 0.45, 0), d), e = Math.min(RAMP.EASE, Math.max(0.05, h * 0.6));
    const f = RAMP.FAST, s = RAMP.SLOW;
    let kf;
    if (r.preset === "smash") kf = [[0, f], [h - e, f], [h, s], [d, s]];
    else if (r.preset === "bounce") {
      const hold = Math.min(0.45, (d - h) * 0.4), back = Math.min(RAMP.EASE, Math.max(0.05, (d - h - hold) * 0.8));
      kf = [[0, f], [h - e, f], [h, s], [h + hold, s], [h + hold + back, f], [d, f]];
    } else kf = [[0, 1], [h, 1], [d, f]];
    const out = [];
    for (let [t, v] of kf) {
      t = Math.min(Math.max(t, 0), d);
      if (out.length && t <= out[out.length - 1][0] + 1e-6) out[out.length - 1] = [out[out.length - 1][0], v];
      else out.push([t, v]);
    }
    return out;
  }
  function rampSpeedAt(kf, t) {                     // numpy's masks: a later piece wins at a shared knot
    let v = t <= kf[0][0] ? kf[0][1] : kf[kf.length - 1][1];
    for (let k = 0; k + 1 < kf.length; k++) {
      const [t0, v0] = kf[k], [t1, v1] = kf[k + 1];
      if (t >= t0 && t <= t1) { const u = (t - t0) / Math.max(t1 - t0, 1e-9); v = v0 + (v1 - v0) * (u * u * (3 - 2 * u)); }
    }
    return v;
  }
  const spanCache = new Map();
  function rampSpan(r, d) {                         // source seconds a ramp plays in d seconds
    const key = r.preset + "|" + r.hit + "|" + d;
    if (spanCache.has(key)) return spanCache.get(key);
    const kf = rampKeyframes(r, d), n = Math.max(2, Math.ceil(d / RAMP.STEP) + 1), dt = d / (n - 1);
    let x = 0, tp = 0, vp = rampSpeedAt(kf, 0);
    for (let i = 1; i < n; i++) { const t = i === n - 1 ? d : i * dt, v = rampSpeedAt(kf, t); x += (v + vp) / 2 * (t - tp); tp = t; vp = v; }
    if (spanCache.size > 500) spanCache.clear();
    spanCache.set(key, x);
    return x;
  }
  // the ramp as the build reads it: 3-decimal hit, 4-decimal length (shot_lines); null on a photo
  const rampOf = s => s && s.ramp && RAMP.PRESETS.includes(s.ramp.preset) && !window.STUDIO.isStill(s.file)
    ? { preset: s.ramp.preset, hit: s.ramp.hit == null ? null : +(+s.ramp.hit).toFixed(3) } : null;
  const lenOf = s => +(+s.dur || 0).toFixed(4);
  window.STUDIO.rampKeyframes = (r, d) => rampKeyframes({ preset: r.preset, hit: r.hit }, d);
  window.STUDIO.rampSpeedAt = rampSpeedAt;
  window.STUDIO.rampSpan = (r, d) => rampSpan({ preset: r.preset, hit: r.hit == null ? null : +(+r.hit).toFixed(3) }, +(+d).toFixed(4));
  // Source seconds a shot plays: a ramped shot's ramp decides (= studio.src_span), else length x speed.
  window.STUDIO.srcSpan = function (s) {
    const r = rampOf(s);
    return r ? rampSpan(r, lenOf(s)) : (+s.dur || 0) * (+s.speed || 1);
  };
  // Blends: any transition but a cut and the head effects (vfx.HEAD_EFFECTS); their length is the
  // reel style's (styles.py xfade_dur; Studio builds pass -s <style>, default vlog).
  const HEADS = new Set(["cut", "flash", "dip", "whip", "glitch", "shutter"]);
  const XFADE = { punchy: 0.18, hype: 0.12, cinematic: 0.55, vlog: 0.30, story: 0.60 };
  window.STUDIO.isBlend = t => !!t && !HEADS.has(String(t).toLowerCase());
  window.STUDIO.xfadeDur = () => { const st = ((window.STUDIO.master || {}).shots || {}).style || "vlog"; return XFADE[st] || XFADE.vlog; };
  // A blend out of a ramped shot plays on past the ramp at its last speed, and the engine sizes that
  // blend before the ramp (edit._blend, from in + length x speed), so a ramped shot keeps the most it
  // could take free after its ramp (= studio.ramp_tail): half the blend, at the ramp's last speed.
  window.STUDIO.rampTail = function (shots, i) {
    const s = shots[i], r = rampOf(s), nx = shots[i + 1];
    if (!r || !nx || !window.STUDIO.isBlend(nx.trans)) return 0;
    const d = lenOf(s), half = Math.max(0, Math.min(window.STUDIO.xfadeDur(), 0.6 * d, 0.6 * (+nx.dur || 0)) / 2), kf = rampKeyframes(r, d);
    return half * kf[kf.length - 1][1];
  };
  window.STUDIO.SRC_MARGIN = 0.02;                  // the pages keep a shot this far inside its clip's end
  // what shot i needs of its clip from its in-point, and the latest in-point that leaves it (may be < 0)
  window.STUDIO.srcNeed = (shots, i) => window.STUDIO.srcSpan(shots[i]) + window.STUDIO.rampTail(shots, i);
  window.STUDIO.maxIn = (shots, i, clipDur) => clipDur - window.STUDIO.srcNeed(shots, i) - window.STUDIO.SRC_MARGIN;
  // Keep a ramped shot inside its clip: move its in-point back just enough (its end lands on the clip's
  // end, as near its old place as it can be). Returns {note} with note "" when nothing needs saying;
  // when even an in-point of 0 is too late it does not move the shot and says so (short: true), and the
  // page decides (put the old ramp back, or drop the ramp). The build itself never changes an edit.
  // A ramp without a hit gets one first, at 45% of the shot (what the Shots page writes for a new
  // ramp; pinned: true): the engine would put it on a beat, which can need far more footage (a 2 s
  // smash: 1.45 s of source with the hit at 25%, 3.25 s at 75%), so the pages fit the hit the build plays.
  window.STUDIO.fitRamp = function (shots, i, clipDur) {
    const s = shots[i];
    if (!rampOf(s)) return { note: "" };
    let pinned = false;
    if (s.ramp.hit == null) { s.ramp.hit = +((+s.dur || 0) * 0.45).toFixed(2); pinned = true; }
    const r = rampOf(s), pin = pinned ? `Shot ${i + 1}: its ${r.preset} ramp had no hit, so it now hits at ${r.hit.toFixed(2)} s (45% of the shot).` : "";
    if (!(clipDur > 0) || !isFinite(clipDur)) return { note: pin, pinned };
    const need = window.STUDIO.srcNeed(shots, i), tail = window.STUDIO.rampTail(shots, i), m = window.STUDIO.maxIn(shots, i, clipDur);
    const what = `its ${r.preset} ramp needs ${need.toFixed(2)} s of ${s.file}` + (tail > 0.005 ? ` (with ${tail.toFixed(2)} s for the blend into shot ${i + 2})` : "");
    if (m < 0) return { short: true, pinned, need, note: (pin ? pin + " " : "") + `Shot ${i + 1}: ${what}, which is only ${clipDur.toFixed(2)} s long.` };
    if ((+s.in || 0) <= m + 1e-9) return { note: pin, pinned };
    const was = +s.in || 0;
    s.in = Math.floor(m * 1000) / 1000;
    let note = (pin ? pin + " " : "") + `Shot ${i + 1} now starts at ${s.in.toFixed(2)} s instead of ${was.toFixed(2)} s: ${what}, and the clip ends at ${clipDur.toFixed(2)} s.`;
    // A blend into this shot overlaps it with footage from before its in-point, which a ramp's lead-in
    // plays at its first speed (2.2x for smash and bounce): edit._blend shortens the blend to what is
    // there, or plays a cut when under min(0.08, half the style's blend) of a side would be left.
    const pv = shots[i - 1];
    if (pv && window.STUDIO.isBlend(s.trans)) {
      const kf = rampKeyframes(r, lenOf(s)), xf = window.STUDIO.xfadeDur();
      const half = Math.min(xf, 0.6 * (+pv.dur || 0), 0.6 * lenOf(s)) / 2, lead = s.in / kf[0][1];
      if (lead < half - 1e-6) note += lead < Math.min(0.08, xf / 2) - 1e-9
        ? ` That leaves ${lead < 0.005 ? "no" : "too little"} footage before it for the blend into it (${s.trans}), so the render plays a cut there.`
        : ` That leaves ${lead.toFixed(2)} s of footage before it for the blend into it (${s.trans}), so the render shortens that blend.`;
    }
    return { moved: true, pinned, note };
  };
  // Every ramped shot of a reel, as the pages load it: a placement the build would refuse is moved
  // (or, when the clip is too short for the ramp at all, left for the build's pre-check to explain),
  // and a ramp without a hit gets one. Returns one {i, note, moved | short | pinned} per shot it changed
  // or could not fit.
  window.STUDIO.fitRamps = function (shots, durOf) {
    const out = [];
    (shots || []).forEach((s, i) => { if (!rampOf(s)) return; const f = window.STUDIO.fitRamp(shots, i, durOf(s.file)); if (f.moved || f.short || f.pinned) out.push(Object.assign({ i }, f)); });
    return out;
  };

  function state(s) {
    const o = {};
    Object.keys(localStorage).filter(KEYS[s]).forEach(k => o[k] = localStorage.getItem(k));
    return o;
  }
  // What each section writes besides its raw state. Pages can add to their own section with
  // window.studioExport; the reel is always exported the same way, whichever page saves it.
  async function payload(s) {
    const body = { state: state(s) };
    const cur = (window.STUDIO.master || {})[s] || {};    // the master as last read, not as at page load
    if (s !== section || !window.studioExport) {
      // Saved from another console: keep the section's summary fields (song, moments, ...) rather
      // than drop them; the picks summary is rebuilt from the picks themselves.
      for (const [k, v] of Object.entries(cur)) if (!["state", "saved", "rev"].includes(k)) body[k] = v;
      if (s === "picks") try {
        const cat = await (await fetch("clips.json")).json(), st = JSON.parse(body.state.picks || "{}");
        const L = k => cat.filter(i => st[i.id] == k).map(i => ({ id: i.id, file: i.file, start: i.start, end: i.end }));
        Object.assign(body, { love: L("love"), maybe: L("ok"), no: L("no") });
      } catch (e) {}
      // Fields that restate the state are rebuilt from it, so a stale copy cannot outvote the edit
      // being saved (the build reads transitions.motion for punch-in, music.start for the song).
      if (s === "transitions") try {
        const st = JSON.parse(body.state.fx_choice || "{}"), lab = {};
        (cur.transitions || []).forEach(t => lab[t.name] = t.label);
        Object.assign(body, { pacing: st.pace == null ? null : st.pace, motion: Object.keys(st.motion || {}),
          transitions: Object.entries(st.fx || {}).map(([k, u]) => ({ name: k, label: lab[k] || k, use: u })) });
      } catch (e) {}
      if (s === "music") try {
        const S = JSON.parse(body.state.music_sec || body.state.mal4_sec || "null");
        if (S && isFinite(S.start) && isFinite(S.len)) Object.assign(body, { start: +(+S.start).toFixed(3),
          end: +(+S.start + +S.len).toFixed(3), length: +(+S.len).toFixed(3), snap: S.snap });
      } catch (e) {}
    }
    if (s === "shots") {
      const r = window.STUDIO.reel() || { shots: [] };
      const base = Object.assign({}, cur);
      delete base.state; delete base.saved; delete base.rev;
      // the reel's music keeps the master's song file if the reel's copy has none (a reel stored before a song was chosen)
      Object.assign(body, base, { shots: r.shots, music: r.music ? Object.assign({}, base.music || {}, r.music) : base.music });
      if (r.look && Object.keys(r.look).length) body.look = r.look; else delete body.look;   // see LOOK_FORMAT.md
    }
    if (s === "post") try {                              // the post texts, readable by the build (hook text)
      Object.assign(body, JSON.parse(body.state.post_state || "{}"));
    } catch (e) {}
    if (s === section && window.studioExport) {
      try { Object.assign(body, window.studioExport() || {}); } catch (e) { console.log(e); }
      body.state = state(s);
    }
    return body;
  }
  // Saves run one at a time: Ctrl+S, Apply, Render and Export all call save(), and two
  // overlapping saves used to race on the server. A save asked for while one runs waits for it.
  // `saving` counts the saves running or queued here (saveGen's odd/even state is not reliable once a
  // second save is queued). Saves and Discard keep out of each other's way, also across tabs (browser
  // storage is shared): a saving tab keeps a "studio_saving_<tab>" time stamp fresh while it saves, a
  // discarding tab a "studio_discarding" one. Neither key belongs to a section; a stamp older than
  // MARK_MS is a tab that closed mid-way and is ignored.
  let saveChain = Promise.resolve(), saveGen = 0, saving = 0, discardBusy = false;
  const MARK_MS = 20000, SAVING = "studio_saving_" + Math.random().toString(36).slice(2);
  const fresh = k => { const t = +localStorage.getItem(k) || 0; return t > 0 && Date.now() - t < MARK_MS; };
  const othersSaving = () => Object.keys(localStorage).filter(k => k.startsWith("studio_saving_") && k !== SAVING)
    .some(k => fresh(k) || (origRemove.call(localStorage, k), false));
  const discardOpen = () => !!document.querySelector("#studioPop.discard");
  const DISCARDING = "Not saved: another Studio tab is discarding the unsaved changes right now.";
  function save() {
    if (discardBusy || window.STUDIO.discarding) return saveChain;      // Discard is under way: the page reloads next
    if (discardOpen()) { toast("Not saved: the Discard dialog is open. Choose Keep editing first."); return saveChain; }
    if (fresh("studio_discarding")) { toast(DISCARDING); return saveChain; }
    saveGen++; saving++;
    saveChain = saveChain.then(saveNow, saveNow).finally(() => { saving--; saveGen++; });
    return saveChain;
  }
  async function saveNow() {
    const btn = document.getElementById("studioSave");
    window.STUDIO.lastChanges = [];
    // Only sections with unsaved edits are written (plus this page's, the first time it is saved):
    // a Save with nothing changed used to rewrite the master, add a history copy and, on a page
    // that owns a section, revert an outside edit to it.
    if (window.STUDIO.stale || takenOver()) { staleProject(); return; }
    const todo = window.STUDIO.dirty().concat(section && !(window.STUDIO.master || {})[section] && !window.STUDIO.dirty().includes(section) && Object.keys(state(section)).length ? [section] : []);
    if (!todo.length) { paint(); return; }
    // Mark first, then look: a tab that confirms Discard does the same the other way round, so one of the two sees the other.
    orig.call(localStorage, SAVING, String(Date.now()));
    if (!discardBusy && fresh("studio_discarding")) { origRemove.call(localStorage, SAVING); toast(DISCARDING); return; }
    btn.disabled = true; btn.textContent = "Saving...";
    try {
      for (const s of todo) {
        const body = await payload(s);
        orig.call(localStorage, SAVING, String(Date.now()));
        const r = await fetch("/api/master/" + s, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
        const j = await r.json();
        if (j.project_changed) { staleProject(); throw new Error(j.error); }
        if (!r.ok) throw new Error(j.error || r.status);
        if (j.changes && j.changes.length) window.STUDIO.lastChanges = (window.STUDIO.lastChanges || []).concat(j.changes);
        localStorage.removeItem(dirtyKey(s));
        window.STUDIO.master = window.STUDIO.master || {};
        window.STUDIO.master[s] = Object.assign(body, { saved: j.saved, rev: j.rev });
        orig.call(localStorage, "studio_loaded_" + s, stamp(j));
      }
      await pullFromMaster();
      paint();
      if (window.STUDIO.lastChanges && window.STUDIO.lastChanges.length) toast(window.STUDIO.lastChanges.join("<br>"));
    } catch (e) {
      alert("Could not save: " + e.message + "\nIs the Studio window still open?");
    } finally { origRemove.call(localStorage, SAVING); }
    btn.disabled = false; btn.textContent = GRAPHITE ? "Save" : "💾 Save to master";
  }
  // Reload any section the server changed after a save (it keeps the reel in line with the picks).
  // Returns the sections that changed here (a new save, or state that differed).
  async function pullFromMaster(m) {
    const upd = [];
    try {
      if (!m) {
        const r = await fetch("/api/master", { cache: "no-store" });
        if (otherProject(r)) return upd;
        m = await r.json();
      }
      if (window.STUDIO.stale) return upd;
      window.STUDIO.master = m;
      for (const s of SECTIONS) {
        if (!m[s] || localStorage.getItem(dirtyKey(s))) continue;
        const saved = m[s].state || {}, same = sameState(s, saved);
        if (localStorage.getItem("studio_loaded_" + s) === stamp(m[s]) && same) continue;
        upd.push(s);
        orig.call(localStorage, "studio_loaded_" + s, stamp(m[s]));
        if (same) continue;                              // a new save of what this browser already has
        putBack(s, m[s]);
        if (!window.studioRefresh && s === section) { window.STUDIO.navigating = true; location.reload(); return upd; }
        for (const k of Object.keys(saved)) if (window.studioRefresh) try { window.studioRefresh(k); } catch (e) { console.log(e); }
      }
    } catch (e) { console.log(e); }
    return upd;
  }
  window.STUDIO.pull = pullFromMaster;
  // ---- Discard: throw away every unsaved edit and go back to what the master has saved.
  // Nothing is written to the server. A section the master has is put back with putBack, as page load
  // and a save pulled from another tab do; a section never saved goes back to empty (each page then
  // starts from its defaults). Other reels' put-aside edits (studio_stash_<id>) are theirs and are left
  // alone. Then this page reloads, and so does every other open Studio tab (the "studio_discard" key,
  // which belongs to no section). The page's refresh hooks are not run first: one could write a key
  // again and mark it unsaved before the reload, so section writes are ignored from here on.
  const fmtSaved = x => x && x.saved ? String(x.saved).slice(0, 16).replace("T", " ") : "";
  const DNAMES = { picks: "Clip picks", music: "Music section", transitions: "Transitions", shots: "Reel (shots and look)", post: "Post texts" };
  // The dialog lists the unsaved sections and the save each goes back to; Discard changes passes that list
  // and those saves (their stamps) to discard(), which goes ahead only if they are still what it would do.
  function discardDialog(again) {
    if (window.STUDIO.stale || takenOver()) { staleProject(); return; }
    const d = window.STUDIO.dirty();
    if (!d.length) { paint(); return; }
    closePop();
    const M2 = window.STUDIO.master || {}, esc = t => String(t).replace(/&/g, "&amp;").replace(/</g, "&lt;");
    const w = document.createElement("div"); w.id = "studioPop"; w.className = "dialog discard";
    w.setAttribute("role", "alertdialog"); w.setAttribute("aria-modal", "true"); w.setAttribute("aria-labelledby", "studioDiscardH");
    w.innerHTML = `<div class="box"><div class="h" id="studioDiscardH">Discard unsaved changes?</div>
      ${again ? `<p class="again">${again}</p>` : ""}<p>These go back to the last save. Your edits to them are thrown away and <b>cannot be brought back</b>.</p>
      <ul>${d.map(s => `<li><b>${DNAMES[s]}</b> <span class="mut">${fmtSaved(M2[s]) ? "back to the save of " + esc(fmtSaved(M2[s])) : M2[s] ? "back to the saved version" : "never saved: back to empty"}</span></li>`).join("")}</ul>
      <div class="row"><button class="x">Keep editing</button><button class="go danger">Discard changes</button></div></div>`;
    w.onclick = e => { if (e.target === w && !discardBusy) closePop(); };
    document.body.appendChild(w);
    w.querySelector(".x").onclick = closePop;
    const shown = {}; d.forEach(s => shown[s] = stamp(M2[s]));
    w.querySelector(".go").onclick = async () => { w.querySelectorAll("button").forEach(b => b.disabled = true); await discard(d, shown); };
    w.querySelector(".x").focus();                     // the safe choice has the focus: Enter keeps your edits
  }
  async function discard(listed, shown) {
    // No save may run from here on (this tab refuses them, other tabs see the stamp). One already running
    // or queued, here or in another tab, is waited for: it may be saving the very edits being discarded.
    discardBusy = true;
    const mark = () => orig.call(localStorage, "studio_discarding", String(Date.now()));
    const end = () => { discardBusy = false; origRemove.call(localStorage, "studio_discarding"); };
    mark();
    let m;
    try {
      for (;;) {
        if (saving) { await saveChain.catch(() => {}); mark(); continue; }
        if (othersSaving()) { await new Promise(r => setTimeout(r, 250)); mark(); continue; }
        // the master as saved now (another tab may have saved since this page read it)
        const r = await fetch("/api/master", { cache: "no-store" });
        if (otherProject(r)) { end(); closePop(); return; }
        if (!r.ok) throw new Error(r.status);
        m = await r.json();
        if (!saving && !othersSaving()) break;        // one started while the answer was on its way: wait, read again
      }
    } catch (e) { end(); closePop(); alert("Could not discard: the Studio did not answer (" + e.message + "). Nothing was changed."); return; }
    if (window.STUDIO.stale || takenOver()) { end(); closePop(); staleProject(); return; }
    // Only what the dialog listed is thrown away, and only back to the saves it named. If a save ran, or
    // another tab changed a section, while it was open, ask again with what is true now.
    const now = window.STUDIO.dirty();
    if (now.length !== listed.length || now.some(s => !listed.includes(s)) || listed.some(s => stamp(m[s]) !== shown[s])) {
      end(); window.STUDIO.master = m; paint();
      if (!now.length) { closePop(); toast("A save ran while the Discard dialog was open, so everything is saved and nothing was discarded."); return; }
      discardDialog("A save ran, or another tab changed the reel, while this was open. Nothing was discarded: this is what is unsaved now.");
      return;
    }
    window.STUDIO.navigating = true;                   // the reload below must not ask "leave the page?"
    window.STUDIO.discarding = true;
    for (const s of now) {
      origRemove.call(localStorage, dirtyKey(s));
      if (m[s]) putBack(s, m[s]);
      else { Object.keys(localStorage).filter(KEYS[s]).forEach(k => origRemove.call(localStorage, k)); origRemove.call(localStorage, "studio_loaded_" + s); }
    }
    window.STUDIO.master = m;
    origRemove.call(localStorage, "studio_discarding");
    orig.call(localStorage, "studio_discard", String(Date.now()));    // other tabs reload (storage event)
    location.reload();
  }
  window.STUDIO.discard = discardDialog;
  // Keep every open console current: check the master every few seconds. A section that changed
  // in the master (a save from another tab or browser, or an update made for you) reloads by itself;
  // if you have unsaved edits to that section, you are asked which version to keep.
  const NAMES = { picks: "clip picks", music: "music section", transitions: "transitions", shots: "reel", post: "post texts" };
  let asked = {};
  async function watchMaster() {
    try {
      const gen = saveGen;
      const r = await fetch("/api/master", { cache: "no-store" });
      if (otherProject(r)) { setTimeout(watchMaster, 4000); return; }
      const m = await r.json();
      // A save started or finished while this was in flight: what came back may predate it.
      if (gen !== saveGen) { setTimeout(watchMaster, 4000); return; }
      // Changed: a new save (its rev), or different content under the same stamp (an outside edit).
      const prev = window.STUDIO.master || {}, ck = x => JSON.stringify(x || null);
      const changed = SECTIONS.filter(s => m[s] && (localStorage.getItem("studio_loaded_" + s) !== stamp(m[s]) || ck(m[s]) !== ck(prev[s])));
      const clash = changed.filter(s => localStorage.getItem(dirtyKey(s)) && asked[s] !== ck(m[s]));
      // Always keep the latest master, so 'All saved HH:MM' follows a save made in another tab.
      const upd = await pullFromMaster(m);
      paint();
      if (upd.length) toast("Updated from the master: " + upd.map(s => NAMES[s]).join(", ") + ".");
      for (const s of clash) { asked[s] = ck(m[s]); conflict(s, m[s].saved); }   // one prompt per section
    } catch (e) {}
    setTimeout(watchMaster, 4000);
  }
  // Is this answer from another project than the one this page loaded? Then the page stops: it
  // must not pull that project's sections into the shared storage, show them under this one's
  // catalogue, or save into its master. (If the first project is opened again, the page carries on.)
  function otherProject(r) {
    const sp = r.headers.get("X-Studio-Project");
    if (!pageProject || !sp) return false;
    if (sp !== pageProject) { staleProject(); return true; }
    if (window.STUDIO.stale && !takenOver()) { window.STUDIO.stale = false; const o = document.getElementById("studioStale"); if (o) o.remove(); }
    return !!window.STUDIO.stale;
  }
  function staleProject() {
    window.STUDIO.stale = true;
    if (document.getElementById("studioStale") || !document.body) return;
    const o = document.createElement("div"); o.id = "studioStale";
    let d = window.STUDIO.dirty();
    if (takenOver()) try { d = Object.keys((JSON.parse(localStorage.getItem("studio_stash_" + myPid) || "{}") || {}).sections || {}); } catch (e) { d = []; }   // already put aside by the other reel's page
    const nm = window.STUDIO.projectName ? `<b>${String(window.STUDIO.projectName).replace(/&/g, "&amp;").replace(/</g, "&lt;")}</b>` : "another reel";
    o.innerHTML = `<div class="box"><div class="h">Another reel is open in the Studio now</div>
      <p>This tab was showing ${nm}, but another reel has been opened since (in another tab, or from the command line). This page is stopped so nothing from it is saved into the other reel.</p>
      ${d.length && explicit(myPid) ? `<p>Unsaved edits made here (${d.map(x => NAMES[x]).join(", ")}) stay in this browser for ${nm} and come back when you open it again.</p>` : ""}
      <div class="row"><button data-a="here">Open the current reel here</button><a href="projects.html">Projects</a></div></div>`;
    o.querySelector('[data-a="here"]').onclick = () => { window.STUDIO.navigating = true; location.reload(); };
    o.querySelector("a").onclick = () => { window.STUDIO.navigating = true; };
    document.body.appendChild(o);
  }
  function conflict(s, when) {
    let box = document.getElementById("studioConflict");
    if (!box) { box = document.createElement("div"); box.id = "studioConflict"; document.body.appendChild(box); }
    let t = box.querySelector(`[data-s="${s}"]`);
    if (t) t.remove();
    t = document.createElement("div"); t.className = "c"; t.dataset.s = s;
    t.innerHTML = `<b>The master has a newer ${NAMES[s]}</b> (saved ${String(when || "").slice(11, 16) || "outside the Studio"}), but this browser has unsaved edits to it.
      <div style="margin-top:8px;display:flex;gap:8px;justify-content:flex-end"><button data-a="load">Load the master's version</button><button data-a="keep">Keep my edits</button></div>`;
    t.querySelector('[data-a="load"]').onclick = async () => { origRemove.call(localStorage, dirtyKey(s)); orig.call(localStorage, "studio_loaded_" + s, ""); await pullFromMaster(); paint(); t.remove(); };
    t.querySelector('[data-a="keep"]').onclick = () => t.remove();
    box.appendChild(t);
  }
  function toast(html) {
    let t = document.getElementById("studioToast");
    if (!t) { t = document.createElement("div"); t.id = "studioToast"; document.body.appendChild(t); }
    t.innerHTML = html + '<div style="text-align:right;margin-top:6px"><button>OK</button></div>';
    t.querySelector("button").onclick = () => t.remove();
    clearTimeout(toast.h); if (/^Updated from the master/.test(html)) toast.h = setTimeout(() => t.remove(), 5000);
  }
  // ---- the rendered reel: status in the bar, and a player
  let lastVersion = null, pollTimer = null;
  // One label for the Watch chip, whatever the last job was (a render, or an export since).
  const watchLabel = st => { const l = st.watch_label || "", w = [/Quick/.test(l) ? "quick preview" : /Best/.test(l) ? "best quality" : "", (st.finished || "").slice(11, 16)].filter(Boolean);
    return (GRAPHITE ? ico("play") + " Watch reel" : `\u25B6 Watch reel`) + (w.length ? ` <span style="opacity:.7">(${w.join(", ")})</span>` : ""); };
  async function pollRender(soon) {
    clearTimeout(pollTimer);
    let st = null;
    try { st = await (await fetch("/api/render")).json(); } catch (e) {}
    const el = document.getElementById("studioRender");
    if (el && st) {
      if (st.state === "queued" || st.state === "rendering") {
        // time left, from the render's own progress; a bar shows how far along it is
        const left = st.seconds_left, el2 = st.elapsed || 0;
        const fmtT = s => s >= 60 ? `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, "0")}` : `${Math.max(1, Math.round(s))} s`;
        let what = (st.label ? (st.kind === "export" ? "export: " : "") + st.label.replace(/:.*| \(.*\)/, "") + " \u00B7 " : "") + (st.state === "queued" ? "starting" : st.stage === "shots" ? `shots ${st.shots_done}/${st.shots_total}` : st.stage === "join" ? `joining ${st.percent_joined || 0}%` : "preparing") + (n => n > 0 ? ` \u00B7 ${n} queued` : "")((st.queued || []).length - (st.state === "queued" ? 1 : 0));   // while queued, the list holds this job too
        const pct = left != null ? Math.min(99, Math.round(100 * el2 / Math.max(1, el2 + left))) : null;
        el.innerHTML = `<span class="spin"></span> Rendering your reel \u2014 <b>${left != null ? fmtT(left) + " left" : "estimating\u2026"}</b> <span style="opacity:.75">(${what})</span>` +
          (pct != null ? `<span class="pbar"><i style="width:${pct}%"></i></span>` : "");
        el.title = el.textContent.replace(/\s+/g, " ").trim() + ` \u00B7 running for ${fmtT(el2)}`;   // the full text, if the bar cuts it short
        el.className = "busy";
      } else if (st.state === "exported") {
        el.innerHTML = st.file ? watchLabel(st) : "No render yet";
        el.className = st.file ? "ready" : ""; el.title = "";
        if (lastVersion !== null && st.version !== lastVersion && st.export)
          toast(`Exported <b>${st.export.path.split(/[\\/]/).pop()}</b> (${st.export.size_mb} MB, ${st.export.seconds} s). <a href="#" onclick="STUDIO.reveal(${JSON.stringify(st.export.path).replace(/"/g, "&quot;")});return false" style="color:#45b3e0">Show in folder</a>`);
      } else if (st.state === "done") {
        el.innerHTML = watchLabel(st);
        el.className = "ready"; el.title = "";
        if (lastVersion !== null && st.version !== lastVersion) toast("Your reel has been re-rendered with the latest save. <a href='#' onclick='STUDIO.watch();return false' style='color:#45b3e0'>Watch it</a>");
      } else if (st.state === "error") {
        // the failed job's video was not made, but the previous reel is still there to watch. The reason
        // is shown once per failure ("failed", its id) wherever the Studio is open, and again on a click
        // on the chip: a bare "Render failed" with the reason only in a tooltip told the user nothing.
        el.innerHTML = `${GRAPHITE ? ico("alert") : "\u26A0"} ${st.kind === "export" ? "Export" : "Render"} failed` + (st.file ? ` <span style="opacity:.8">\u00B7 ${GRAPHITE ? "" : "\u25B6 "}watch the previous reel</span>` : "");
        el.className = "err" + (st.file ? " watch" : ""); el.title = (st.message || "") + " (click for details)";
        lastError = st;
        if (st.failed && localStorage.getItem("studio_failed_seen") !== st.failed) { orig.call(localStorage, "studio_failed_seen", st.failed); failToast(st); }
      } else { el.innerHTML = "No render yet"; el.className = ""; el.title = ""; }
      lastVersion = st.version;
    }
    const busy = st && (st.state === "queued" || st.state === "rendering");
    const rb = document.getElementById("studioRenderBtn");
    const bk = st && st.kind === "export" ? "export" : "render";
    if (rb && GRAPHITE) { rb.dataset.busy = busy ? "1" : ""; rb.dataset.kind = bk; rb.innerHTML = busy ? `${ico("x")} Cancel ${bk}` : `${ico("play")} Render ${ico("chev")}`; }
    else if (rb) { rb.dataset.busy = busy ? "1" : ""; rb.dataset.kind = bk; rb.innerHTML = busy ? `\u2716 Cancel ${bk}` : "\uD83C\uDFAC Render \u25BE"; rb.style.background = busy ? "#555" : "#e0457b"; }
    if (el && st && st.state === "done" && st.message === "render cancelled") el.title = "The last render was cancelled; this is the previous video.";
    pollTimer = setTimeout(pollRender, busy || soon ? 2500 : 10000);
  }
  // Why the last render or export failed: the engine's (or the build pre-check's) own words.
  let lastError = null;
  function failToast(st) {
    const esc = t => String(t).replace(/&/g, "&amp;").replace(/</g, "&lt;");
    const why = String(st.message || "").replace(/^(render|export) failed:\s*/i, "") || "no reason was given (see studio/render.log)";
    toast(`<b>${st.kind === "export" ? "Export" : "Render"} failed.</b><div style="margin-top:6px;white-space:pre-line">${esc(why)}</div>` +
      (st.file ? `<div style="margin-top:6px"><a href="#" onclick="document.getElementById('studioToast').remove();STUDIO.watch();return false" style="color:#45b3e0">Watch the previous reel</a></div>` : ""));
  }
  window.STUDIO.watch = function () {
    let w = document.getElementById("studioWatch");
    if (w) w.remove();
    w = document.createElement("div"); w.id = "studioWatch";
    w.innerHTML = `<div class="box"><video src="/render/latest.mp4?v=${lastVersion || Date.now()}" controls autoplay playsinline></video>
      <div class="row"><a href="/render/latest.mp4?v=${lastVersion || Date.now()}" target="_blank">Open full size</a><button>Close</button></div></div>`;
    w.onclick = e => { if (e.target === w) w.remove(); };
    w.querySelector("button").onclick = () => w.remove();
    document.body.appendChild(w);
  };
  // Render: save anything unsaved first, so the video matches what you see, then ask the server.
  async function render() {
    const b = document.getElementById("studioRenderBtn");
    if (b.dataset.busy) {                               // it's a Cancel button right now
      const kind = b.dataset.kind || "render";           // cancel only this kind of job; the other kind keeps going
      if (!confirm(kind === "export" ? "Cancel the export (and any exports queued after it)? Your render and earlier exports stay as they are." : "Cancel the render? Your previous video stays as it was.")) return;
      b.disabled = true; let msg = "";
      try { const r = await fetch("/api/render/cancel", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ kind }) }); const j = await r.json(); const c = j && j.cancel;
        msg = !c ? "" : !c.cancelled ? "Nothing to cancel: it had already finished." : c.message.charAt(0).toUpperCase() + c.message.slice(1) + (c.kind === "render" ? ". Your previous video is unchanged." : ".");
      } catch (e) { msg = "Could not reach the Studio to cancel."; }
      b.disabled = false; toast(msg || "Cancelled."); pollRender(true); return;
    }
    renderMenu(b);
  }
  // The Render pop-up: a quick look, or the reel at Instagram's best settings.
  function renderMenu(anchor) {
    closePop();
    const m = document.createElement("div"); m.id = "studioPop"; m.className = "menu";
    m.innerHTML = `<div class="h">Render your reel</div>
      <button data-p="preview"><b>${GRAPHITE ? "" : "\u26A1 "}Quick preview</b><span>Low resolution, fast encode. Look and timing are final; sharpness is not. For checking the edit.</span></button>
      <button data-p="best"><b>${GRAPHITE ? "" : "\u2728 "}Best quality</b><span>Exactly the Instagram best export: 1440 \u00D7 2560 (2K), 60 fps, two-pass, 23 Mbps. How the reel really looks.</span></button>`;
    const r = anchor.getBoundingClientRect();
    m.style.top = (r.bottom + 6) + "px"; m.style.right = Math.max(8, innerWidth - r.right) + "px";
    m.querySelectorAll("button").forEach(btn => btn.onclick = () => { closePop(); startJob("/api/render", { profile: btn.dataset.p }); });
    document.body.appendChild(m);
    setTimeout(() => document.addEventListener("click", outside, { once: true }), 0);
  }
  function outside(e) { const p = document.getElementById("studioPop"); if (p && !p.contains(e.target)) closePop(); else if (p) document.addEventListener("click", outside, { once: true }); }
  function closePop() { const p = document.getElementById("studioPop"); if (p) p.remove(); }
  async function startJob(url, body) {
    if (window.STUDIO.dirty().length) await save();
    if (window.STUDIO.dirty().length) return;          // the save failed; save() already said why
    try {
      const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || r.status);
      if (j.state !== "rendering" && j.queued && j.queued.length > 1) toast("Queued: it starts when the current job finishes.");
    } catch (e) { alert("Could not start: " + e.message + "\nIs the Studio window still open?"); }
    pollRender(true);
  }
  // The Export pop-up: presets for posting and keeping, or custom settings.
  // [id, name, text, average Mbps of video + audio, for the size estimate]. The VBV buffer bounds the
  // average, not every second: measured 1-second peaks run 30-34 Mbps on the 23 Mbps presets.
  const PRESETS = [
    ["instagram_best", "Instagram best (recommended)", "1440 \u00D7 2560 (2K), 60 fps, H.264, two-pass, 23 Mbps average (VBV 25 Mbps; single seconds can peak near 30), SDR. Instagram's own recommendation; plays everywhere.", 23.19],
    ["instagram_best_hevc", "Instagram best, HEVC", "The same, encoded as HEVC (H.265) at the same 23 Mbps average: higher quality for the size (measured VMAF 97.1 vs 95.5). Takes several minutes longer to export.", 23.19],
    ["instagram_best_nomusic", "Instagram best, no music", "The same as Instagram best but with no song in the file. Add the song from Instagram's music library when you post, so it is licensed there and cannot be muted for copyright. The Post page shows the start time to set.", 23.0],
    ["instagram_standard", "Instagram standard", "1080 \u00D7 1920, 30 fps, H.264, two-pass, 14 Mbps average (VBV 16 Mbps). The classic Reels size; smaller file.", 14.19],
    ["master_4k", "4K master", "2160 \u00D7 3840, 60 fps, H.264, two-pass, 60 Mbps. For keeping, or for finishing in Edits. Above Instagram's 25 Mbps / 1920-wide API limits, so not for direct upload.", 60.32],
    ["phone", "Phone copy", "1080 \u00D7 1920, 30 fps, H.264, two-pass, 8 Mbps. Small and quick to send to your phone or share.", 8.16],
    ["custom", "Custom", "Choose the size, frame rate, bitrate, codec and audio yourself (always two-pass)."]];
  async function exportDialog() {
    closePop();
    const w = document.createElement("div"); w.id = "studioPop"; w.className = "dialog";
    let secs = 0; try { secs = (window.STUDIO.reel() || { shots: [] }).shots.reduce((a, x) => a + (+x.dur || 0), 0); } catch (e) {}
    const size = mb => secs ? ` About ${Math.max(1, Math.round(secs * mb / 8))} MB for this ${secs.toFixed(0)} s reel (estimate).` : "";
    w.innerHTML = `<div class="box"><div class="h">Export your reel</div>
      <div class="opts">${PRESETS.map((p, i) => `<label class="opt"><input type="radio" name="xp" value="${p[0]}" ${i ? "" : "checked"}><b>${p[1]}</b><span>${p[2]}${p[3] ? size(p[3]) : ""}</span></label>`).join("")}</div>
      <div class="custom" style="display:none">
        <label>Size <select id="xSize"><option value="1080x1920">1080 \u00D7 1920</option><option value="1440x2560" selected>1440 \u00D7 2560 (2K)</option><option value="2160x3840">2160 \u00D7 3840 (4K)</option><option value="720x1280">720 \u00D7 1280</option></select></label>
        <label>Frame rate <select id="xFps"><option>24</option><option>25</option><option>30</option><option>50</option><option selected>60</option></select></label>
        <label>Bitrate <input id="xMbps" type="number" min="2" max="150" step="1" value="25"> Mbps</label>
        <label>Codec <select id="xCodec"><option value="h264" selected>H.264 (plays everywhere)</option><option value="hevc">HEVC / H.265 (smaller)</option></select></label>
        <label>Audio <select id="xAudio"><option value="128">128 kbps</option><option value="192" selected>192 kbps</option><option value="320">320 kbps</option></select></label>
      </div>
      <div class="note">Before posting: in Instagram, turn on <i>Settings \u2192 Data usage and media quality \u2192 Upload at highest quality</i>, and move the file to your phone without re-compressing it (USB, AirDrop or Drive, not WhatsApp).</div>
      <div class="row">${GRAPHITE ? '<button class="x">Close</button><button class="go">Export</button>' : '<button class="go">\u2B06 Export</button><button class="x">Close</button>'}</div>
      <div class="recent"><div class="h2">Recent exports</div><div id="xList" class="mut">loading\u2026</div></div></div>`;
    w.onclick = e => { if (e.target === w) closePop(); };
    document.body.appendChild(w);
    const radios = [...w.querySelectorAll("input[name=xp]")];
    radios.forEach(r => r.onchange = () => { w.querySelector(".custom").style.display = r.value === "custom" && r.checked ? "grid" : (radios.find(x => x.checked).value === "custom" ? "grid" : "none"); });
    w.querySelector(".x").onclick = closePop;
    w.querySelector(".go").onclick = () => {
      const preset = radios.find(x => x.checked).value;
      const body = { preset };
      if (preset === "custom") {
        const [wd, ht] = w.querySelector("#xSize").value.split("x").map(Number);
        body.custom = { width: wd, height: ht, fps: +w.querySelector("#xFps").value, mbps: +w.querySelector("#xMbps").value,
          codec: w.querySelector("#xCodec").value, audio_kbps: +w.querySelector("#xAudio").value };
      }
      closePop(); startJob("/api/export", body);
    };
    try {
      const j = await (await fetch("/api/exports")).json();
      const el = w.querySelector("#xList");
      el.innerHTML = j.exports.length ? j.exports.map(f => `<div class="xf"><span>${f.name}</span><span class="mut">${f.size_mb} MB \u00B7 ${f.made}</span><a href="#" data-path="${encodeURIComponent(f.path)}">Show in folder</a></div>`).join("") : "None yet.";
      el.querySelectorAll("a[data-path]").forEach(a => a.onclick = ev => { ev.preventDefault(); reveal(decodeURIComponent(a.dataset.path)); });
    } catch (e) {}
  }
  async function reveal(path) {
    try { await fetch("/api/reveal", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path }) }); } catch (e) {}
  }
  window.STUDIO.reveal = reveal;
  window.STUDIO.render = render;
  function paint() {
    const s = document.getElementById("studioStatus");
    if (!s) return;
    const d = window.STUDIO.dirty();
    const names = { picks: "clips", music: "music", transitions: "transitions", shots: "reel", post: "post" };
    if (GRAPHITE) paintRail(d);
    const db = document.getElementById("studioDiscard");    // Discard shows only while something is unsaved
    if (db) { db.hidden = !d.length || !!window.STUDIO.stale;
      const ls = d.map(x => NAMES[x]), list = ls.length > 1 ? ls.slice(0, -1).join(", ") + " and " + ls[ls.length - 1] : ls.join("");
      db.title = d.length ? "Throw away unsaved changes to the " + list + " and go back to the last save" : ""; }
    if (GRAPHITE) {
      const m = window.STUDIO.master && section && window.STUDIO.master[section];
      s.className = d.length ? "dirty" : "";
      s.textContent = d.length ? "Unsaved: " + d.map(x => names[x]).join(", ") : m && m.saved ? "Saved " + m.saved.slice(11, 16) : (section ? "Not saved yet" : "All saved");
      return;
    }
    if (d.length) { s.textContent = "Unsaved: " + d.map(x => names[x]).join(", "); s.style.color = "#f3c37a"; }
    else {
      const m = window.STUDIO.master && section && window.STUDIO.master[section];
      s.textContent = m && m.saved ? "All saved " + m.saved.slice(11, 16) + " ✓" : (section ? "Not saved yet" : "All saved ✓");
      s.style.color = m && m.saved || !section ? "#7fd18b" : "#999";
    }
  }
  // Graphite steps: a dot per step. Filled grey = saved to the master, accent = unsaved edits, empty = not saved yet.
  function paintRail(d) {
    document.querySelectorAll("#studioSteps a.step[data-step]:not([data-step=\"\"])").forEach(a => {
      const s = a.dataset.step, dot = a.querySelector(".dot"), m = window.STUDIO.master && window.STUDIO.master[s];
      const st = d.includes(s) ? "dirty" : m ? "saved" : "";
      dot.className = "dot " + st;
      const nm = (RAIL[a.getAttribute("href")] || [""])[0];
      a.title = nm + " \u00B7 " + RAIL_TIP[st]; a.setAttribute("aria-label", a.title);
    });
  }
  const RAIL_TIP = { dirty: "Unsaved edits", saved: "Saved to the master", "": "Not saved yet" };
  window.STUDIO.paint = paint;
  window.STUDIO.save = save;

  // Graphite chrome: one top bar. Reel name, the steps as tabs, then the reel's actions (Render is the one main button).
  function graphiteChrome() {
    const bar = document.createElement("div");
    bar.id = "studioBar";
    const help = document.querySelector(".help");
    bar.innerHTML = `<a class="proj" href="projects.html" title="All your reels: open another one or start a new one">${ico("grid")}<span class="v" id="studioReelName">Reels</span></a>` +
      `<nav id="studioSteps" aria-label="Studio steps">` +
      PAGES.map(p => `<a class="step${p === page ? " on" : ""}${p[1] ? "" : " home"}" href="${p[0]}" data-step="${p[1] || ""}" title="${RAIL[p[0]][0]}"${p === page ? ' aria-current="page"' : ""}>${ico(RAIL[p[0]][1])}${p[1] ? `<span class="lbl">${RAIL[p[0]][0]}</span><span class="dot"></span>` : ""}</a>`).join("") +
      `</nav><span class="sp"></span>` +
      (help ? `<button class="btn ghost icon" id="studioHelp" title="How this page works" aria-label="How this page works" aria-expanded="false">${ico("help")}</button>` : "") +
      `<span id="studioRender" role="button" tabindex="0">...</span><span id="studioStatus"></span>` +
      `<button class="btn ghost" id="studioDiscard" hidden>Discard</button>` +
      `<button class="btn ghost" id="studioSave" title="Saves every unsaved change, on every console (Ctrl+S)">Save</button>` +
      `<button class="btn" id="studioExportBtn" title="Export files for Instagram or for keeping">${ico("up")}<span class="lbl">Export</span></button>` +
      `<button class="btn primary" id="studioRenderBtn" title="Render the reel to watch here: quick preview or best quality">${ico("play")} Render ${ico("chev")}</button>`;
    document.body.prepend(bar);
    // light / dark (theme.js): a small icon button beside the help button
    if (window.STUDIO_THEME) { const tb = window.STUDIO_THEME.button(); tb.id = "studioTheme"; document.getElementById("studioRender").before(tb); }
    if (help) {
      const hb = document.getElementById("studioHelp");
      const show = on => { document.querySelectorAll(".help").forEach(h => h.hidden = !on); hb.setAttribute("aria-expanded", on ? "true" : "false"); hb.classList.toggle("on", on); };
      show(sessionStorage.getItem("studio_help") === "1");
      hb.onclick = () => { const on = hb.getAttribute("aria-expanded") !== "true"; sessionStorage.setItem("studio_help", on ? "1" : ""); show(on); };
    }
    const nm = document.getElementById("studioReelName");
    fetch("/api/project", { cache: "no-store" }).then(r => r.ok ? r.json() : null).then(p => { if (p && p.name) { nm.textContent = p.name; nm.title = p.name; } }).catch(() => {});
  }

  document.addEventListener("DOMContentLoaded", () => {
    if (GRAPHITE) graphiteChrome(); else {
    const bar = document.createElement("div");
    bar.id = "studioBar";
    bar.innerHTML = `<style>
      #studioBar{position:fixed;top:0;left:0;right:0;height:42px;background:#0b0b0b;border-bottom:1px solid #333;display:flex;align-items:center;gap:4px;padding:0 10px;z-index:9999;font:13px system-ui,Segoe UI,sans-serif}
      #studioBar a{color:#bbb;text-decoration:none;padding:6px 10px;border-radius:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:2.5em;flex-shrink:.2}#studioBar a:hover{background:#222;color:#fff}@media (max-width:1200px){#studioBar a{padding:6px 6px}}
      #studioBar a.on{background:#eee;color:#111;font-weight:700}
      #studioBar .sp{flex:1}#studioBar button{background:#3fa66b;color:#fff;border:0;border-radius:6px;padding:7px 12px;font-weight:700;cursor:pointer;white-space:nowrap;flex-shrink:0}
      #studioStatus{margin-right:10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:5.5em;flex-shrink:2}body{padding-top:54px!important}
      #studioRender{margin-right:10px;padding:6px 10px;border-radius:6px;color:#bbb;cursor:default;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:9em;flex-shrink:3}
      #studioRender.ready{background:#173a4a;color:#8fd6f3;cursor:pointer;font-weight:700}#studioRender.busy{background:#3a2f17;color:#f3c37a}#studioRender.err{background:#4a1717;color:#f39a9a;cursor:help}#studioRender.err.watch{cursor:pointer}
      #studioRender .pbar{display:inline-block;width:70px;height:6px;background:#0006;border-radius:3px;margin-left:8px;vertical-align:1px;overflow:hidden}#studioRender .pbar i{display:block;height:100%;background:#f3c37a}
      #studioRender .spin{display:inline-block;width:10px;height:10px;border:2px solid #f3c37a;border-right-color:transparent;border-radius:50%;animation:sp 0.9s linear infinite;vertical-align:-1px}
      @keyframes sp{to{transform:rotate(360deg)}}
      #studioToast{position:fixed;top:52px;right:12px;max-width:420px;background:#111;border:1px solid #45b3e0;border-radius:10px;padding:12px 14px;z-index:10000;font:13px system-ui;color:#eee;box-shadow:0 6px 30px #000}
      #studioConflict{position:fixed;top:52px;left:50%;transform:translateX(-50%);width:max-content;max-width:min(520px,94vw);z-index:10002;display:flex;flex-direction:column;gap:8px}
      #studioConflict .c{background:#2a1f0c;border:1px solid #f3c37a;border-radius:10px;padding:12px 14px;font:13px system-ui;color:#eee;box-shadow:0 6px 30px #000}
      #studioConflict button{background:#f3c37a;color:#000;border:0;border-radius:6px;padding:6px 12px;cursor:pointer;font-weight:700}#studioConflict button[data-a=keep]{background:#333;color:#eee}
      #studioPop.menu{position:fixed;z-index:10003;width:340px;background:#141414;border:1px solid #444;border-radius:10px;padding:8px;box-shadow:0 10px 40px #000;font:13px system-ui;color:#eee}
      #studioPop .h{font-weight:700;margin:2px 4px 8px}#studioPop.menu button{display:block;width:100%;text-align:left;background:#1e1e1e;border:1px solid #333;color:#eee;border-radius:8px;padding:9px 10px;margin-top:6px;cursor:pointer}
      #studioPop.menu button:hover{border-color:#e0457b}#studioPop.menu button b{display:block;font-size:14px}#studioPop.menu button span{color:#aaa;font-size:12px}
      #studioPop.dialog{position:fixed;inset:0;z-index:10003;background:#000b;display:flex;align-items:center;justify-content:center;font:13px system-ui;color:#eee}
      #studioPop.dialog .box{width:min(560px,94vw);max-height:90vh;overflow:auto;background:#141414;border:1px solid #444;border-radius:12px;padding:16px}
      #studioPop.dialog .opt{display:block;background:#1e1e1e;border:1px solid #333;border-radius:8px;padding:9px 10px 9px 34px;margin-top:6px;cursor:pointer;position:relative}
      #studioPop.dialog .opt input{position:absolute;left:10px;top:11px}#studioPop.dialog .opt b{display:block;font-size:14px}#studioPop.dialog .opt span{color:#aaa;font-size:12px}
      #studioPop.dialog .custom{grid-template-columns:1fr 1fr;gap:8px;margin-top:10px;background:#1a1a1a;border-radius:8px;padding:10px}
      #studioPop.dialog .custom select,#studioPop.dialog .custom input{background:#000;color:#eee;border:1px solid #555;border-radius:6px;padding:4px 6px;margin-left:4px}
      #studioPop.dialog .custom input{width:64px}#studioPop.dialog .note{margin-top:10px;color:#aaa;font-size:12px}
      #studioPop.dialog .row{display:flex;gap:8px;margin-top:12px}#studioPop.dialog .go{background:#45b3e0;color:#000;border:0;border-radius:6px;padding:8px 16px;font-weight:700;cursor:pointer}
      #studioPop.dialog .x{background:#333;color:#eee;border:0;border-radius:6px;padding:8px 14px;cursor:pointer}
      #studioPop.dialog .recent{margin-top:14px;border-top:1px solid #333;padding-top:8px}#studioPop.dialog .h2{font-weight:700;margin-bottom:6px}
      #studioPop.dialog .xf{display:flex;gap:10px;align-items:center;padding:3px 0}#studioPop.dialog .xf span:first-child{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}#studioPop.dialog .xf a{color:#45b3e0}
      #studioToast button,#studioWatch button{background:#333;color:#eee;border:0;border-radius:6px;padding:5px 12px;cursor:pointer}
      #studioStale{position:fixed;inset:0;background:#000d;z-index:10010;display:flex;align-items:center;justify-content:center;font:14px system-ui;color:#eee}
      #studioStale .box{width:min(520px,94vw);background:#141414;border:1px solid #f3c37a;border-radius:12px;padding:16px 18px}#studioStale .h{font-weight:700;font-size:16px;color:#f3c37a}
      #studioStale .row{display:flex;gap:14px;align-items:center;margin-top:12px}#studioStale button{background:#f3c37a;color:#000;border:0;border-radius:6px;padding:8px 14px;font-weight:700;cursor:pointer}#studioStale a{color:#45b3e0}
      #studioWatch{position:fixed;inset:0;background:#000c;z-index:10001;display:flex;align-items:center;justify-content:center}
      #studioWatch .box{background:#111;border-radius:12px;padding:12px}#studioWatch video{height:min(80vh,860px);aspect-ratio:9/16;background:#000;border-radius:8px;display:block}
      #studioWatch .row{display:flex;justify-content:space-between;align-items:center;margin-top:8px;font:13px system-ui}#studioWatch a{color:#45b3e0}</style>` +
      `<a href="projects.html" title="All your reels: open another one or start a new one">\u2630 Projects</a>` +
      PAGES.map(p => `<a href="${p[0]}" class="${p === page ? "on" : ""}">${p[2]}</a>`).join("") +
      `<span class="sp"></span><span id="studioRender" role="button" tabindex="0">...</span><span id="studioStatus"></span><button id="studioDiscard" hidden style="background:#333;margin-right:6px">Discard</button><button id="studioSave" title="Saves every unsaved change, on every console (Ctrl+S)">💾 Save to master</button><button id="studioRenderBtn" title="Render the reel to watch here: quick preview or best quality" style="background:#e0457b;margin-left:6px">🎬 Render \u25BE</button><button id="studioExportBtn" title="Export files for Instagram or for keeping" style="background:#45b3e0;color:#000;margin-left:6px">\u2B06 Export \u25BE</button>`;
    document.body.prepend(bar);
    }
    document.getElementById("studioSave").onclick = save;
    document.getElementById("studioDiscard").onclick = e => { e.stopPropagation();
      if (saving || othersSaving()) toast("A save is running. Discard once it has finished."); else discardDialog(); };
    document.getElementById("studioRenderBtn").onclick = e => { e.stopPropagation(); render(); };
    document.getElementById("studioExportBtn").onclick = e => { e.stopPropagation(); exportDialog(); };
    const chip = document.getElementById("studioRender");
    chip.onclick = () => { if (/\berr\b/.test(chip.className) && lastError) failToast(lastError); else if (/\b(ready|watch)\b/.test(chip.className)) window.STUDIO.watch(); };
    chip.onkeydown = e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); chip.click(); } };
    pollRender();
    setTimeout(watchMaster, 1500);
    document.addEventListener("keydown", e => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); save(); } });
    // Escape closes the Render menu, the Export and Discard dialogs and the player (capture: before the page's own keys).
    // While a dialog is open it is modal: Tab and Shift+Tab stay inside it, and no key reaches the page's
    // own shortcuts or Ctrl+S (a save behind the Discard dialog saved the edits it was about to throw away).
    document.addEventListener("keydown", e => { const p = document.getElementById("studioPop"), w = document.getElementById("studioWatch");
      const dlg = p && p.classList.contains("dialog") ? p : null;
      if (e.key === "Escape") { if (p || w) { if (!(dlg && discardBusy)) closePop(); if (w) w.remove(); e.stopPropagation(); } return; }
      if (!dlg) return;
      e.stopPropagation();                             // default actions (typing, Enter on a button) still happen
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); return; }
      if (e.key !== "Tab") return;
      const f = [...dlg.querySelectorAll("button, input, select, a[href], [tabindex]:not([tabindex='-1'])")].filter(x => !x.disabled && x.offsetParent);
      if (!f.length) { e.preventDefault(); return; }
      const i = f.indexOf(document.activeElement);
      if (e.shiftKey ? i <= 0 : i === -1 || i === f.length - 1) { e.preventDefault(); f[e.shiftKey ? f.length - 1 : 0].focus(); }
    }, true);
    // a tab closed or reloaded half-way through a save or a Discard leaves no mark behind (other tabs would wait for it)
    window.addEventListener("pagehide", () => { origRemove.call(localStorage, SAVING); if (discardBusy) origRemove.call(localStorage, "studio_discarding"); });
    window.addEventListener("beforeunload", e => { if (window.STUDIO.dirty().length && !window.STUDIO.navigating) { e.preventDefault(); e.returnValue = ""; } });
    // moving between consoles keeps unsaved edits (they live in shared storage), so don't warn then
    // (any link to another console, the bar's or the hub's cards)
    document.addEventListener("click", e => { const a = e.target.closest && e.target.closest("a[href]");
      if (a && !e.defaultPrevented && !a.target && !(e.ctrlKey || e.metaKey || e.shiftKey) && !a.getAttribute("href").startsWith("#") && a.origin === location.origin && (a.pathname.split("/").pop() === "projects.html" || PAGES.some(p => p[0] === a.pathname.split("/").pop()))) window.STUDIO.navigating = true; });
    // another tab changed shared state: refresh this page's view if it can
    window.addEventListener("storage", e => { if (window.STUDIO.stale || takenOver()) return;
      if (e.key === "studio_discard") { closePop(); window.STUDIO.navigating = window.STUDIO.discarding = true; location.reload(); return; }   // another tab discarded: show the saved state
      if (e.key && sectionOf(e.key) && window.studioRefresh) window.studioRefresh(e.key); paint(); });
    if (window.STUDIO.stale) staleProject();            // stopped before the page had a body to show it in
    fetch("/api/project", { cache: "no-store" }).then(r => !otherProject(r) && r.ok ? r.json() : null).then(p => { if (p) window.STUDIO.projectName = p.name; }).catch(() => {});
    const msgs = [];
    if (restored.length) msgs.push("Brought back your unsaved edits to the " + restored.map(s => NAMES[s]).join(", ") + " of this reel, from when it was last open in this browser. Save them, or reload a section's saved version when asked.");
    // the Music page says it in its own grid note (until its OK); elsewhere, or once that note is gone, a toast
    if (regridMoved && (section !== "music" || localStorage.getItem("sb_regrid_" + (regridMoved.made || "")))) {
      const mmss = t => `${Math.floor(t / 60)}:${(t % 60).toFixed(3).padStart(6, "0")}`;
      msgs.push(`<b>The beat grid was remade</b> by a better beat tracker, so the music start in your unsaved edits moved from ${mmss(regridMoved.from)} to ${mmss(regridMoved.to)}, as the saved reel's did: it stays on the bar. Your edits are kept; save them as usual.`);
    }
    if (msgs.length) toast(msgs.join("<br><br>"));
    paint();
  });
})();
