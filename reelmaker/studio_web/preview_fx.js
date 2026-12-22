// Live preview of the reel's final look: transitions, head effects, speed ramps, push-in, motion
// blur and the film looks, drawn on a canvas from the shared reel (STUDIO.reel()).
// The filters (grade, saturation, warmth, vignette, glow, grain...) were removed from the Studio:
// effectiveLook always reports them off, and old look/fx keys for them are ignored.
//
// Mirrors the renderer (reelmaker repo):
//   vfx.head_filters  - flash, dip, whip, glitch, shutter on the first frames after a hard cut
//   edit._blend       - xfade blends centred on the cut, length min(0.30, 0.6*prev, 0.6*this)
//   motion.keyframes  - speed ramps (smash, bounce, rush), smoothstep-eased, integrated to source time
//   build_shot_plan   - vlog push-in 1.00 -> 1.04, alternating direction per shot; off when zoom is false
// Usage:  const P = new PFX.Player({canvas, getReel, clipOf});  P.frame(reelTime, playing);  P.pause();
(function () {
  const FPS = 30, XFADE_DUR = 0.30, ZOOM = [1.0, 1.04];
  // A photo's Ken Burns move (edit.build_shot_plan): zoom by KB_SPAN (vlog: (1.04-1)*1.8+0.10),
  // pan as a fraction of the zoomed headroom. kb absent: zoom in with a drift that alternates per shot.
  const KB_SPAN = (ZOOM[1] - 1) * 1.8 + 0.10, KB_PAN = 0.55;
  function kbMotion(shot, j) {
    const z1 = 1 + KB_SPAN;
    if (shot.zoom === false) return [1, 1, 0, 0];
    if (shot.kb === "out") return [z1, 1, 0, 0];
    if (shot.kb === "left") return [z1, z1, KB_PAN, -KB_PAN];
    if (shot.kb === "right") return [z1, z1, -KB_PAN, KB_PAN];
    if (shot.kb === "in") return [1, z1, 0, 0];
    const d = j % 2 === 0 ? 0.55 : -0.55;
    return [1, z1, -d * 0.5, d * 0.5];
  }
  const HEAD = { flash: 0.07, dip: 0.13, whip: 0.08, glitch: 0.09, shutter: 2 / FPS };
  // ---- the look (LOOK_FORMAT.md) -----------------------------------------------
  // Reel-wide defaults of the vlog style; /api/look_auto may replace them with the style's own.
  const DEFAULTS = { saturation: 1.08, warmth: 0.02, contrast: 1.0, brightness: 0.0, vignette: 0.12, sharpen: 0.35, glow: 0.15, grain: 0.08 };
  const FILTERS = Object.keys(DEFAULTS);
  // value of one reel-wide filter: null when switched off
  function reelValue(look, k, defs) {
    const d = (defs || DEFAULTS)[k], e = look && look[k];
    if (!e) return d;
    if (e.on === false) return null;
    return e.value != null ? +e.value : d;
  }
  // ---- colour maths matched to ffmpeg (measured on test colours, Dec 2026) ----
  // eq brightness adds a constant (+0.15 -> +43 of 255 in RGB, -0.15 -> -49);
  // eq contrast scales luma only, about mid grey; eq saturation scales chroma
  // about luma; the look's colorbalance warmth moves R and B by ~0.6-0.7 x value.
  const LUMA = [0.299, 0.587, 0.114];
  function gradeMatrix(sat, con, bri, warm) {
    const I = (i, k) => (i === k ? 1 : 0);
    const Ms = [0, 1, 2].map(i => [0, 1, 2].map(k => (1 - sat) * LUMA[k] + sat * I(i, k)));
    const Mc = [0, 1, 2].map(i => [0, 1, 2].map(k => (con - 1) * LUMA[k] + I(i, k)));
    const A = Mc.map(r => [0, 1, 2].map(k => r[0] * Ms[0][k] + r[1] * Ms[1][k] + r[2] * Ms[2][k]));
    const wo = [0.62 * warm, 0, -0.62 * warm];
    const off = [0, 1, 2].map(i => Mc[i][0] * wo[0] + Mc[i][1] * wo[1] + Mc[i][2] * wo[2] - (con - 1) * 0.51 + (bri > 0 ? 1.12 : 1.27) * bri);
    return { A, off };
  }
  // SVG filters for the canvas (ctx.filter = "url(#id)"), one per distinct setting
  const SVG_NS = "http://www.w3.org/2000/svg", svgFilters = new Map();
  let svgRoot = null, svgN = 0;
  function svgFilter(key, build) {
    if (svgFilters.has(key)) return svgFilters.get(key);
    if (!svgRoot) {
      svgRoot = document.createElementNS(SVG_NS, "svg");
      svgRoot.setAttribute("width", "0"); svgRoot.setAttribute("height", "0");
      svgRoot.style.cssText = "position:absolute;width:0;height:0;pointer-events:none";
      document.body.appendChild(svgRoot);
    }
    if (svgFilters.size > 200) { svgRoot.replaceChildren(); svgFilters.clear(); }
    const f = document.createElementNS(SVG_NS, "filter"), id = `pfx-f${++svgN}`;
    f.setAttribute("id", id); f.setAttribute("color-interpolation-filters", "sRGB");
    f.setAttribute("x", "0"); f.setAttribute("y", "0"); f.setAttribute("width", "1"); f.setAttribute("height", "1");
    build(f); svgRoot.appendChild(f);
    const url = `url(#${id})`; svgFilters.set(key, url); return url;
  }
  function el(parent, name, attrs) { const e = document.createElementNS(SVG_NS, name); for (const k in attrs) e.setAttribute(k, attrs[k]); parent.appendChild(e); return e; }
  function gradeFilter(sat, con, bri, warm) {
    if (Math.abs(sat - 1) < 0.005 && Math.abs(con - 1) < 0.005 && Math.abs(bri) < 0.003 && Math.abs(warm) < 0.002) return "";
    const { A, off } = gradeMatrix(sat, con, bri, warm);
    const vals = [0, 1, 2].map(i => [A[i][0], A[i][1], A[i][2], 0, off[i]].map(x => x.toFixed(4)).join(" ")).join(" ") + " 0 0 0 1 0";
    return svgFilter("m" + vals, f => el(f, "feColorMatrix", { type: "matrix", values: vals }));
  }
  // curves 'all=0/0 t/0 1/1': everything below t goes black, the rest stretches to white
  function thresholdFilter(t) {
    const slope = 1 / (1 - t), icpt = -t / (1 - t);
    return svgFilter("t" + t, f => { const c = el(f, "feComponentTransfer", {});
      for (const ch of ["feFuncR", "feFuncG", "feFuncB"]) el(c, ch, { type: "linear", slope: slope.toFixed(4), intercept: icpt.toFixed(4) }); });
  }
  // ---- film looks (3D LUTs bundled with reelmaker; /api/luts) ----------------
  // The reel's film look is look.film = {on, name, value}. Each clip follows it, opts out
  // (fx.lut === false) or has its own look at its own strength (fx.lut = {name, value}).
  const LUTS = new Map();                                     // name -> {size, data: Float32Array} | "loading"
  function loadLut(name) {
    if (LUTS.has(name)) return LUTS.get(name);
    LUTS.set(name, "loading");
    fetch(`/luts/${name}.cube`).then(r => r.ok ? r.text() : Promise.reject(r.status)).then(txt => {
      let size = 0; const vals = [];
      for (const line of txt.split("\n")) {
        const t = line.trim(); if (!t || t[0] === "#" || /^(TITLE|DOMAIN_)/.test(t)) continue;
        if (t.startsWith("LUT_3D_SIZE")) { size = +t.split(/\s+/)[1]; continue; }
        const v = t.split(/\s+/); if (v.length === 3) vals.push(+v[0], +v[1], +v[2]);
      }
      LUTS.set(name, size && vals.length === size * size * size * 3 ? { size, data: Float32Array.from(vals) } : "failed");
    }).catch(() => LUTS.set(name, "failed"));             // remembered: no refetch on every frame
    return "loading";
  }
  // Per clip, shot.fx.lut: undefined = the reel's look, false = none, {name, value} = the clip's own.
  function filmFor(reel, j) {
    const shot = reel && reel.shots && reel.shots[j], own = shot && shot.fx && shot.fx.lut;
    if (!shot || own === false) return null;
    const film = own && typeof own === "object" && typeof own.name === "string" && own.name ? own : reel.look && reel.look.film;  // malformed own = follow the reel
    if (!film || (film !== own && film.on === false) || typeof film.name !== "string" || !film.name) return null;
    let v = film.value == null ? 1 : +film.value;
    if (!isFinite(v)) v = 1;                                  // as the build: missing or invalid = full strength
    v = Math.max(0, Math.min(1, v));
    return v > 0.005 ? { name: film.name, value: v } : null;
  }
  // Trilinear 3D LUT on canvas pixels, mixed with the original at `strength`
  // (as the renderer's blend does). In place on an ImageData.
  function applyLut(img, lut, strength) {
    const d = img.data, n = lut.size, L = lut.data, m = n - 1, s = strength, k = 255 * s, t = 1 - s;
    const sr = 3, sg = 3 * n, sb = 3 * n * n, sc = m / 255;
    for (let p = 0; p < d.length; p += 4) {
      const r = d[p] * sc, g = d[p + 1] * sc, b = d[p + 2] * sc;
      const r0 = r | 0, g0 = g | 0, b0 = b | 0, fr = r - r0, fg = g - g0, fb = b - b0;
      const dr = r0 < m ? sr : 0, dg = g0 < m ? sg : 0, db = b0 < m ? sb : 0;
      const a = b0 * sb + g0 * sg + r0 * sr, b1 = a + dr, c1 = a + dg, e = a + dr + dg;
      const a2 = a + db, b2 = b1 + db, c2 = c1 + db, e2 = e + db;
      const w000 = (1 - fr) * (1 - fg) * (1 - fb), w100 = fr * (1 - fg) * (1 - fb), w010 = (1 - fr) * fg * (1 - fb), w110 = fr * fg * (1 - fb);
      const w001 = (1 - fr) * (1 - fg) * fb, w101 = fr * (1 - fg) * fb, w011 = (1 - fr) * fg * fb, w111 = fr * fg * fb;
      for (let c = 0; c < 3; c++) {
        const v = L[a + c] * w000 + L[b1 + c] * w100 + L[c1 + c] * w010 + L[e + c] * w110
                + L[a2 + c] * w001 + L[b2 + c] * w101 + L[c2 + c] * w011 + L[e2 + c] * w111;
        d[p + c] = d[p + c] * t + v * k;
      }
    }
    return img;
  }
  // What the preview applies to clip j besides the film look: only motion blur (blur = frames
  // blended). on is always false: the filters were removed (old look/fx filter keys are ignored).
  function effectiveLook(reel, j, auto) {
    const look = (reel && reel.look) || {}, shot = reel.shots[j], fx = shot.fx || {};
    // motion blur on sped-up clips: frames blended, as vfx.retime does (none on ramps)
    let mb = fx.motion_blur && fx.motion_blur !== "default" ? fx.motion_blur : (look.motion_blur || "auto");
    const sp = shot.speed || 1;
    const blur = shot.ramp || sp <= 1.05 || mb === "off" ? 0 : mb === "light" ? 2 : Math.max(2, Math.min(5, ((x) => { const f = Math.floor(x), d = x - f; return d > 0.5 || (d === 0.5 && f % 2) ? f + 1 : f; })(sp * 2)))  /* Python's round(): half to even */;
    return { on: false, filter: "", blur };                  // the filters were removed: never applied
  }
  const BLENDS = new Set(["fade", "fadefast", "fadeslow", "fadeblack", "fadewhite", "fadegrays", "dissolve", "radial", "circleopen", "circleclose",
    "circlecrop", "rectcrop", "distance", "pixelize", "hblur", "zoomin", "wipeleft", "wiperight", "wipeup", "wipedown", "slideleft",
    "slideright", "slideup", "slidedown", "smoothleft", "smoothright", "smoothup", "smoothdown", "squeezeh", "squeezev", "hlslice",
    "hrslice", "vuslice", "vdslice", "coverleft", "coverright", "coverup", "coverdown", "revealleft", "revealright", "revealup",
    "revealdown", "diagtl", "diagtr", "diagbl", "diagbr", "vertopen", "vertclose", "horzopen", "horzclose", "hlwind", "hrwind", "vuwind", "vdwind"]);

  // ---- speed ramps (motion.py) -------------------------------------------------
  // The keyframes and their easing are studio.js's (STUDIO.rampKeyframes / rampSpeedAt, the one port of
  // motion.py, checked against it), with the build's default fast and slow speeds.
  const keyframes = (r, d) => window.STUDIO.rampKeyframes(r, d);
  const speedAt = (kf, t) => window.STUDIO.rampSpeedAt(kf, t);
  const curveCache = new Map();
  function rampCurve(r, d) {                                  // output time -> source seconds, 1/600 s steps
    const key = [r.preset, r.hit, d].join("|");
    let c = curveCache.get(key);
    if (c) return c;
    const kf = keyframes(r, d), n = Math.max(2, Math.ceil(d * 600) + 1), x = new Float64Array(n);
    let prev = speedAt(kf, 0);
    for (let i = 1; i < n; i++) { const t = d * i / (n - 1), v = speedAt(kf, t); x[i] = x[i - 1] + (v + prev) / 2 * (d / (n - 1)); prev = v; }
    c = { kf, x, n, d, s0: kf[0][1], s1: kf[kf.length - 1][1] };
    curveCache.set(key, c);
    return c;
  }
  // The renderer's trim keeps the first frame at or after the in-point; a <video> shows the frame at
  // or before currentTime. So an in-point between frames starts on the next frame of the proxy (30 fps).
  function inPoint(t) { return Math.ceil(t * FPS - 1e-6) / FPS + 0.001; }
  // where in the clip a shot is, u seconds after its cut (u < 0: lead-in of a blend, u > dur: tail)
  function source(shot, u) {
    const t0 = inPoint(+shot.in || 0);
    if (shot.ramp) {
      const c = rampCurve(shot.ramp, shot.dur);
      if (u <= 0) return { t: t0 + u * c.s0, rate: c.s0 };
      if (u >= c.d) return { t: t0 + c.x[c.n - 1] + (u - c.d) * c.s1, rate: c.s1 };
      const f = u / c.d * (c.n - 1), i = Math.floor(f), w = f - i;
      return { t: t0 + c.x[i] * (1 - w) + c.x[Math.min(i + 1, c.n - 1)] * w, rate: speedAt(c.kf, u) };
    }
    const sp = shot.speed || 1;
    // reverse=on plays the same footage backwards: from the out-point down to the in-point
    if (shot.reverse) return { t: t0 + (shot.dur - u) * sp, rate: -sp };
    return { t: t0 + u * sp, rate: sp };
  }
  function blendDur(sh, i) {                                  // edit._blend: centred on the cut
    if (i <= 0 || !BLENDS.has(sh[i].trans)) return 0;
    const b = Math.min(XFADE_DUR, 0.6 * sh[i - 1].dur, 0.6 * sh[i].dur);
    return b >= 0.16 ? b : 0;
  }
  function cropRect(c, v, x) {
    const W = v.videoWidth || 16, H = v.videoHeight || 9;
    const manual = x && ((x.scale && x.scale > 1.001) || x.y != null);
    if (manual) {
      let cw, ch; if (W / H > 9 / 16) { cw = H * 9 / 16; ch = H; } else { cw = W; ch = W * 16 / 9; }
      const z = Math.max(1, x.scale || 1); cw /= z; ch /= z;
      return [Math.max(0, Math.min(W - cw, (x.x == null ? 0.5 : x.x) * W - cw / 2)), Math.max(0, Math.min(H - ch, (x.y == null ? 0.5 : x.y) * H - ch / 2)), cw, ch];
    }
    if (c.vertical || W / H < 0.6) { const ch = Math.min(H, W * 16 / 9); return [0, (H - ch) / 2, W, ch]; }
    const cw = H * 9 / 16;
    return [Math.max(0, Math.min(W - cw, (x.x == null ? 0.5 : x.x) * W - cw / 2)), 0, cw, H];
  }

  class Player {
    constructor(o) {
      this.cv = o.canvas; this.ctx = this.cv.getContext("2d");
      this.getReel = o.getReel; this.clipOf = o.clipOf;
      this.vids = new Map();                                  // shot index -> {v, file}
      this.rev = new Map();                                   // reversed shots: their frames, decoded once
      this.off = [document.createElement("canvas"), document.createElement("canvas"), document.createElement("canvas")];
      this.noise = null;
    }
    _vid(i, shot) {
      let e = this.vids.get(i);
      const c = this.clipOf(shot.file);
      if (!c) return null;
      // by copy, not file name: a turned or mirrored clip has its own copy (STUDIO.proxyOf)
      if (!e || e.proxy !== c.proxy) {
        if (e) { e.v.pause(); e.v.removeAttribute("src"); e.v.load(); }
        const v = document.createElement("video"); v.muted = true; v.playsInline = true; v.preload = "auto"; v.src = c.proxy;
        e = { v, file: shot.file, proxy: c.proxy }; this.vids.set(i, e);
      }
      return e.v;
    }
    // A browser video cannot play backwards, and seeking it every frame leaves it
    // with no picture while it seeks (the preview flickered to the background).
    // So a reversed shot's frames are decoded once, forwards, and drawn from memory.
    _revFrames(shot, c) {
      const sp = shot.speed || 1, key = `${c.proxy}|${shot.in}|${shot.dur}|${sp}`;
      let e = this.rev.get(key);
      if (e) return e;
      e = { key, frames: [], a: 0, w: 0, h: 0, done: false, dead: false }; this.rev.set(key, e);
      const t0 = inPoint(+shot.in || 0), pad = (XFADE_DUR / 2 + 0.1) * sp;
      e.a = Math.max(0, t0 - pad);
      (async () => {
        const v = document.createElement("video"); v.muted = true; v.preload = "auto"; v.src = c.proxy;
        try {
          await new Promise((ok, no) => { v.onloadeddata = ok; v.onerror = no; });
          const end = Math.min(t0 + shot.dur * sp + pad, (v.duration || 1e9) - 0.01);
          for (let k = 0; e.a + k / FPS <= end + 1e-6 && !e.dead; k++) {
            v.currentTime = e.a + k / FPS;
            await new Promise(r => v.addEventListener("seeked", r, { once: true }));
            e.frames.push(await createImageBitmap(v)); e.w = v.videoWidth; e.h = v.videoHeight;
          }
        } catch (err) { /* stays empty: the shot falls back to the live video */ }
        e.done = true; v.removeAttribute("src"); v.load();
      })();
      return e;
    }
    _revFrame(shot, c, u) {
      const e = this._revFrames(shot, c);
      if (!e.frames.length) return null;
      const k = Math.round((source(shot, u).t - e.a) * FPS);
      return { img: e.frames[Math.max(0, Math.min(e.frames.length - 1, k))], w: e.w, h: e.h };
    }
    _keepRev(sh) {                                            // decode ahead; drop shots no longer reversed
      const want = new Set();
      for (const s of sh) { if (!s.reverse || s.ramp) continue; const c = this.clipOf(s.file); if (c) want.add(this._revFrames(s, c).key); }
      for (const [k, e] of this.rev) if (!want.has(k)) { e.dead = true; for (const f of e.frames) f.close && f.close(); this.rev.delete(k); }
    }
    _sync(v, src, rate, playing) {
      if (!v || v.readyState < 1) return;
      const t = Math.max(0, Math.min((v.duration || 1e9) - 0.02, src));
      const d = v.currentTime - t;
      // reversed: frames come from _revFrames; keep the video only roughly in place as a fallback
      if (rate < 0) { if (Math.abs(d) > (playing ? 0.5 : 0.02) && !v.seeking) v.currentTime = t; if (!v.paused) v.pause(); return; }
      if (!playing) { if (Math.abs(d) > 0.02 && !v.seeking) v.currentTime = t; if (!v.paused) v.pause(); return; }
      if (Math.abs(d) > 0.12 && !v.seeking) v.currentTime = t;
      const r = Math.max(0.0625, Math.min(16, rate));
      if (Math.abs(v.playbackRate - r) > 0.01) v.playbackRate = r;
      if (v.paused) v.play().catch(() => {});
    }
    pause() { for (const e of this.vids.values()) e.v.pause(); }
    release() { for (const e of this.vids.values()) { e.v.pause(); e.v.removeAttribute("src"); e.v.load(); } this.vids.clear(); }
    _size() {
      const W = this.cv.width, H = this.cv.height;
      for (const o of this.off) if (o.width !== W || o.height !== H) { o.width = W; o.height = H; }
      return [W, H];
    }
    // draw shot j, u seconds after its cut, into context g
    _drawShot(g, sh, j, u, W, H, withHead) {
      if (sh[j] && sh[j].gap === true) { this._drawGap(g, sh[j], j, u, W, H, withHead); return; }
      const shot = sh[j], c = this.clipOf(shot.file), v = this.vids.get(j) && this.vids.get(j).v;
      const rf = c && shot.reverse && !shot.ramp ? this._revFrame(shot, c, u) : null;
      const img = rf ? rf.img : v;
      // While a video seeks (a loop restarting, a jump) it has no picture: keep what
      // this canvas already shows instead of flashing the dark background.
      this.held = this.held || new WeakSet();
      if (!rf && v && (v.readyState < 2 || v.seeking) && this.held.has(g.canvas)) return;
      g.save();
      g.fillStyle = "#111"; g.fillRect(0, 0, W, H);
      if (c && img && (rf || v.readyState >= 2)) {
        this.held.add(g.canvas);
        let [sx, sy, sw, sh_] = cropRect(c, rf ? { videoWidth: rf.w, videoHeight: rf.h } : v, shot);
        // vlog push-in: 1.00 -> 1.04, alternating per shot; off when zoom is false
        let z = 1, pan = 0;
        const p = Math.min(1, Math.max(0, u / Math.max(shot.dur, 1e-3)));
        const jr = shot._j != null ? shot._j : j;      // a one-shot preview carries the shot's place in the reel
        if (c.still) { const [zf, zt, pf, pt] = kbMotion(shot, jr); z = zf + (zt - zf) * p; pan = pf + (pt - pf) * p; }
        else if (shot.zoom !== false) { const [a, b] = jr % 2 === 0 ? ZOOM : [ZOOM[1], ZOOM[0]]; z = a + (b - a) * p; }
        const cw = sw / z, ch = sh_ / z; sx += (sw - cw) / 2 * (1 + pan); sy += (sh_ - ch) / 2;
        const L = effectiveLook(this.getReel(), j, this.auto);
        let f = L && L.on ? L.filter : "";
        const head = withHead && j > 0 ? shot.trans : "cut";
        g.filter = f || "none";
        g.drawImage(img, sx, sy, cw, ch, 0, 0, W, H);
        g.filter = "none";
        if (L && L.on) this._lookOn(g, L, img, sx, sy, cw, ch, W, H, true);
        // as rendered: the film look after the grade, vignette and glow, before grain and head effects
        const fm = filmFor(this.getReel(), j);
        if (fm) { const lut = loadLut(fm.name); if (typeof lut === "object") g.putImageData(applyLut(g.getImageData(0, 0, W, H), lut, fm.value), 0, 0); }
        if (L && L.on && L.grain > 0.005) this._noise(g, W, H, Math.min(0.3, L.grain * 0.25));
        if (head === "whip" && u >= 0 && u < HEAD.whip) {      // the whip blur is a head effect: after the look
          g.filter = `blur(${(34 * H / 1920 * 0.6).toFixed(1)}px)`; g.drawImage(g.canvas, 0, 0, W, H, 0, 0, W, H); g.filter = "none";
        }
        if (head === "glitch" && u >= 0 && u < HEAD.glitch) {             // rgbashift + noise, then a 0.04 s white fade
          const dx = 14 * H / 1920;
          g.globalCompositeOperation = "screen"; g.globalAlpha = 0.55;
          g.filter = "sepia(1) saturate(6) hue-rotate(-50deg)"; g.drawImage(img, sx, sy, cw, ch, -dx, 0, W, H);
          g.filter = "sepia(1) saturate(6) hue-rotate(180deg)"; g.drawImage(img, sx, sy, cw, ch, dx, 0, W, H);
          g.filter = "none"; g.globalAlpha = 1; g.globalCompositeOperation = "source-over";
          this._noise(g, W, H, 0.25);
        }
        if (withHead && j > 0) {
          let a = 0, col = null;
          if (head === "flash" && u < HEAD.flash) { a = 1 - u / HEAD.flash; col = "#fff"; }
          else if (head === "dip" && u < HEAD.dip) { a = 1 - u / HEAD.dip; col = "#000"; }
          else if (head === "shutter" && u < HEAD.shutter) { a = 1 - u / HEAD.shutter; col = "#000"; }   // fade in from black: 1 black frame, 1 half
          else if (head === "glitch" && u < 0.04) { a = 1 - u / 0.04; col = "#fff"; }
          if (a > 0 && u >= 0) { g.globalAlpha = Math.min(1, a); g.fillStyle = col; g.fillRect(0, 0, W, H); g.globalAlpha = 1; }
        }
      }
      g.restore();
    }
    // an empty slot (STUDIO.isGap): pure black, as render.py's _gap_chain makes it (no look on it);
    // a head effect into it still plays (a flash into black is a white flash fading to black)
    _drawGap(g, shot, j, u, W, H, withHead) {
      g.save(); g.fillStyle = "#000"; g.fillRect(0, 0, W, H);
      const head = withHead && j > 0 ? shot.trans : "cut";
      let a = 0, col = null;
      if (head === "flash" && u < HEAD.flash) { a = 1 - u / HEAD.flash; col = "#fff"; }
      else if (head === "glitch" && u < 0.04) { a = 1 - u / 0.04; col = "#fff"; }
      // glitch's noise (vfx: noise=alls=26 for 0.09 s) lifts the black a little in the render (Y 16 -> ~18):
      // a faint grain, drawn plainly since the shots' overlay grain does nothing on black
      if (head === "glitch" && u >= 0 && u < HEAD.glitch) { this._noise(g, W, H, 0.02, "source-over"); }
      if (a > 0 && u >= 0) { g.globalAlpha = Math.min(1, a); g.fillStyle = col; g.fillRect(0, 0, W, H); g.globalAlpha = 1; }
      g.restore();
    }
    _noise(g, W, H, alpha, op = "overlay") {
      if (!this.noise) { const n = document.createElement("canvas"); n.width = 128; n.height = 128; const x = n.getContext("2d"), d = x.createImageData(128, 128);
        for (let i = 0; i < d.data.length; i += 4) { const v = Math.random() * 255; d.data[i] = d.data[i + 1] = d.data[i + 2] = v; d.data[i + 3] = 255; } x.putImageData(d, 0, 0); this.noise = n; }
      g.globalAlpha = alpha; g.globalCompositeOperation = op;
      g.drawImage(this.noise, Math.random() * -64, Math.random() * -64, W + 64, H + 64);
      g.globalAlpha = 1; g.globalCompositeOperation = "source-over";
    }
    // the blend between A (outgoing) and B (incoming); p goes 0 -> 1 across it
    _xfade(type, A, B, p, W, H) {
      const g = this.ctx;
      p = Math.max(0, Math.min(1, p));
      const draw = (img, x = 0, y = 0, w = W, h = H) => g.drawImage(img, x, y, w, h);
      g.save();
      switch (type) {
        case "slideleft": draw(A, -p * W); draw(B, W - p * W); break;
        case "slideright": draw(A, p * W); draw(B, -W + p * W); break;
        case "slideup": draw(A, 0, -p * H); draw(B, 0, H - p * H); break;
        case "slidedown": draw(A, 0, p * H); draw(B, 0, -H + p * H); break;
        case "smoothleft": case "smoothright": case "wipeleft": case "wiperight": case "smoothup": case "smoothdown": case "wipeup": case "wipedown": {
          draw(A);
          const horiz = /left|right/.test(type), soft = type.startsWith("smooth") ? 0.12 : 0.002;
          const L = horiz ? W : H, edge = (1 + soft) * (1 - p) * L - soft * L;      // the edge travels across the frame
          const fromEnd = /left|up/.test(type);
          const m = this.off[0].getContext("2d");                                   // reuse as a mask buffer
          m.clearRect(0, 0, W, H); m.drawImage(B, 0, 0, W, H); m.globalCompositeOperation = "destination-in";
          const gr = horiz ? m.createLinearGradient(0, 0, W, 0) : m.createLinearGradient(0, 0, 0, H);
          const a = Math.max(0, Math.min(1, edge / L)), b = Math.max(0, Math.min(1, (edge + soft * L) / L));
          if (fromEnd) { gr.addColorStop(0, "rgba(0,0,0,0)"); gr.addColorStop(a, "rgba(0,0,0,0)"); gr.addColorStop(Math.max(a, b), "rgba(0,0,0,1)"); gr.addColorStop(1, "rgba(0,0,0,1)"); }
          else { gr.addColorStop(0, "rgba(0,0,0,1)"); gr.addColorStop(1 - Math.max(a, b), "rgba(0,0,0,1)"); gr.addColorStop(1 - a, "rgba(0,0,0,0)"); gr.addColorStop(1, "rgba(0,0,0,0)"); }
          m.fillStyle = gr; m.fillRect(0, 0, W, H); m.globalCompositeOperation = "source-over";
          draw(this.off[0]); break;
        }
        case "circleopen": case "circleclose": {
          const open = type === "circleopen", R = Math.hypot(W, H) / 2 * (open ? p : 1 - p);
          draw(open ? A : B); g.beginPath(); g.arc(W / 2, H / 2, Math.max(0, R), 0, Math.PI * 2); g.clip(); draw(open ? B : A); break;
        }
        case "vertopen": case "vertclose": {
          const open = type === "vertopen", w = W * (open ? p : 1 - p);
          draw(open ? A : B); g.beginPath(); g.rect(W / 2 - w / 2, 0, w, H); g.clip(); draw(open ? B : A); break;
        }
        case "horzopen": case "horzclose": {
          const open = type === "horzopen", h = H * (open ? p : 1 - p);
          draw(open ? A : B); g.beginPath(); g.rect(0, H / 2 - h / 2, W, h); g.clip(); draw(open ? B : A); break;
        }
        case "radial": {                                       // clock wipe from 12 o'clock
          draw(A); g.beginPath(); g.moveTo(W / 2, H / 2); g.arc(W / 2, H / 2, Math.hypot(W, H), -Math.PI / 2, -Math.PI / 2 + p * Math.PI * 2); g.closePath(); g.clip(); draw(B); break;
        }
        case "diagtl": case "diagtr": case "diagbl": case "diagbr": {
          // xfade: B's share is smoothstep(x*y + 2p - 1), x and y measured from the corner the name
          // gives, so B shows first in the OPPOSITE corner (diagtl: bottom right)
          const mw = Math.max(2, Math.ceil(W / 4)), mh = Math.max(2, Math.ceil(H / 4));
          if (!this.dmask) this.dmask = document.createElement("canvas");
          const dm = this.dmask; if (dm.width !== mw || dm.height !== mh) { dm.width = mw; dm.height = mh; }
          const dc = dm.getContext("2d"), id = dc.createImageData(mw, mh), fx = /r$/.test(type), fy = type.startsWith("diagb");
          for (let yy = 0; yy < mh; yy++) for (let xx = 0; xx < mw; xx++) {
            const X = (xx + 0.5) / mw, Y = (yy + 0.5) / mh, e = Math.max(0, Math.min(1, (fx ? 1 - X : X) * (fy ? 1 - Y : Y) + 2 * p - 1));
            id.data[(yy * mw + xx) * 4 + 3] = Math.round(255 * e * e * (3 - 2 * e));
          }
          dc.putImageData(id, 0, 0);
          const m = this.off[0].getContext("2d");
          m.clearRect(0, 0, W, H); m.drawImage(B, 0, 0, W, H); m.globalCompositeOperation = "destination-in";
          m.drawImage(dm, 0, 0, W, H); m.globalCompositeOperation = "source-over";
          draw(A); draw(this.off[0]); break;
        }
        case "squeezev": case "squeezeh": {                    // xfade squeezeh shrinks A's height, squeezev its width
          draw(B); const k = 1 - p;
          if (type === "squeezeh") draw(A, 0, H * (1 - k) / 2, W, H * k); else draw(A, W * (1 - k) / 2, 0, W * k, H); break;
        }
        case "pixelize": {                                     // pixels grow to the middle, then shrink on B
          const q = p < 0.5 ? p * 2 : (1 - p) * 2, blk = Math.max(1, Math.round(1 + q * 40 * H / 1920 * 4)), sw = Math.max(1, Math.round(W / blk)), shh = Math.max(1, Math.round(H / blk));
          const m = this.off[0].getContext("2d"); m.imageSmoothingEnabled = false; m.clearRect(0, 0, W, H);
          m.globalAlpha = 1; m.drawImage(A, 0, 0, sw, shh); m.globalAlpha = p; m.drawImage(B, 0, 0, sw, shh); m.globalAlpha = 1;
          g.imageSmoothingEnabled = false; g.drawImage(this.off[0], 0, 0, sw, shh, 0, 0, W, H); g.imageSmoothingEnabled = true; break;
        }
        case "hblur": {
          const q = p < 0.5 ? p * 2 : (1 - p) * 2;
          g.filter = `blur(${(q * 16 * H / 640).toFixed(1)}px)`; draw(A); g.globalAlpha = p; draw(B); g.globalAlpha = 1; g.filter = "none"; break;
        }
        case "fadewhite": case "fadeblack": {
          const col = type === "fadewhite" ? "#fff" : "#000";
          if (p < 0.5) { draw(A); g.globalAlpha = p * 2; } else { draw(B); g.globalAlpha = (1 - p) * 2; }
          g.fillStyle = col; g.fillRect(0, 0, W, H); g.globalAlpha = 1; break;
        }
        default: draw(A); g.globalAlpha = p; draw(B); g.globalAlpha = 1;  // fade and anything not drawn specially
      }
      g.restore();
    }
    // vignette, glow and grain for one clip, fitted to the renderer's filters (grade is the colour matrix)
    _lookOn(g, L, v, sx, sy, cw, ch, W, H, noGrain) {
      g.save();
      // vignette=angle=pi/5*v:mode=forward darkens by cos(angle*r)^4; measured
      // against ffmpeg, cos(1.1*angle*r)^4 with r = distance / half-diagonal fits within 0.03
      if (L.vignette > 0.01) {
        const a = Math.PI / 5 * Math.min(1, L.vignette), R = Math.hypot(W, H) / 2;
        const r = g.createRadialGradient(W / 2, H / 2, 0, W / 2, H / 2, R);
        for (let k = 0; k <= 20; k++) { const t = k / 20; r.addColorStop(t, `rgba(0,0,0,${(1 - Math.cos(Math.min(Math.PI / 2, 1.1 * a * t)) ** 4).toFixed(4)})`); }
        g.fillStyle = r; g.fillRect(0, 0, W, H);
      }
      // halation and bloom: the parts above a threshold, blurred and screened at
      // 0.45 x strength (vfx.halation; bloom is the style's wider version)
      const glows = [];
      if (L.glow > 0.01) glows.push([L.glow, 0.80, 26]);
      if (L.bloom > 0.01) glows.push([L.bloom, 0.82, 42]);
      for (const [s0, t, sigma] of glows) {
        const s = Math.min(1, s0 * L.damp); if (s <= 0.01) continue;
        g.globalCompositeOperation = "screen"; g.globalAlpha = 0.45 * s;
        g.filter = `${thresholdFilter(t)} blur(${Math.max(1, sigma * H / 1920).toFixed(1)}px)`;
        g.drawImage(v, sx, sy, cw, ch, 0, 0, W, H); g.filter = "none"; g.globalAlpha = 1;
      }
      g.globalCompositeOperation = "source-over";
      g.restore();
      // noise=alls=round(22*g): the overlay alpha is scaled to the same pixel noise
      if (!noGrain && L.grain > 0.005) this._noise(g, W, H, Math.min(0.3, L.grain * 0.25));
    }
    // Draw the reel at time t (seconds from its start). Returns the index of the shot on screen.
    frame(t, playing) {
      const reel = this.getReel(); const sh = reel && reel.shots;
      const [W, H] = this._size(), g = this.ctx;
      if (!sh || !sh.length) { g.fillStyle = "#000"; g.fillRect(0, 0, W, H); return -1; }
      this._keepRev(sh);
      const st = []; let acc = 0; for (const s of sh) { st.push(acc); acc += s.dur; }
      let i = st.findIndex((a, k) => t >= a && t < a + sh[k].dur); if (i < 0) i = t < 0 ? 0 : sh.length - 1;
      // a blend around the cut into this shot, or into the next one
      let pair = null;
      const bIn = blendDur(sh, i); if (bIn && t < st[i] + bIn / 2) pair = [i - 1, i, (t - (st[i] - bIn / 2)) / bIn];
      if (!pair && i + 1 < sh.length) { const bN = blendDur(sh, i + 1); if (bN && t >= st[i + 1] - bN / 2) pair = [i, i + 1, (t - (st[i + 1] - bN / 2)) / bN]; }
      const active = pair ? [pair[0], pair[1]] : [i];
      // keep the videos for the shots on screen in step with the reel; park the next one at its start
      for (const j of active) { const v = this._vid(j, sh[j]); const s = source(sh[j], t - st[j]); this._sync(v, s.t, s.rate, playing); }
      const nx = (pair ? pair[1] : i) + 1;
      if (nx < sh.length && st[nx] - t < 1.5) { const v = this._vid(nx, sh[nx]); const lead = blendDur(sh, nx) / 2; const s = source(sh[nx], -lead); this._sync(v, s.t, s.rate, false); }
      for (const [k, e] of this.vids) { if (!active.includes(k) && k !== nx && !e.v.paused) e.v.pause(); if (Math.abs(k - i) > 3) { e.v.pause(); e.v.removeAttribute("src"); e.v.load(); this.vids.delete(k); } }
      if (pair) {
        const [a, b, p] = pair;
        const ga = this.off[1].getContext("2d"); this._drawShot(ga, sh, a, t - st[a], W, H, true);
        const cb = this.off[2];                                 // B has its own buffer (off[0] is the wipe mask)
        this._drawShot(cb.getContext("2d"), sh, b, t - st[b], W, H, false);
        this._xfade(sh[b].trans, this.off[1], cb, p, W, H);
      } else {
        const L = effectiveLook(reel, i, this.auto), n = L.blur;
        if (n && playing) {
          // blend the last frames like tmix does: a running average over about n frames of 30 fps
          if (!this.acc) { this.acc = document.createElement("canvas"); this.accImg = document.createElement("canvas"); }
          for (const o of [this.acc, this.accImg]) if (o.width !== W || o.height !== H) { o.width = W; o.height = H; }
          const fresh = this.accShot !== i || this.accT == null || t < this.accT || t - this.accT > 0.25;
          const fi = this.accImg.getContext("2d"); this._drawShot(fi, sh, i, t - st[i], W, H, true);
          const ac = this.acc.getContext("2d");
          const a = fresh ? 1 : Math.min(1, Math.max(0.05, (t - this.accT) * FPS / n));
          ac.globalAlpha = a; ac.drawImage(this.accImg, 0, 0); ac.globalAlpha = 1;
          g.drawImage(this.acc, 0, 0);
          this.accShot = i; this.accT = t;
        } else { this._drawShot(g, sh, i, t - st[i], W, H, true); this.accShot = null; }
      }
      return i;
    }
  }
  window.PFX = { Player, kbMotion, source, inPoint, keyframes, blendDur, cropRect, HEAD, DEFAULTS, FILTERS, effectiveLook, reelValue, gradeFilter, gradeMatrix, loadLut, applyLut, filmFor, LUTS };
  // Per-clip automatic values from the Studio server (LOOK_FORMAT.md); shared by every player on the page.
  window.PFX.loadAuto = function (players) {
    return fetch("/api/look_auto").then(r => r.ok ? r.json() : null).catch(() => null)
      .then(a => { if (a) for (const p of players) if (p) p.auto = a; return a; });
  };
})();
