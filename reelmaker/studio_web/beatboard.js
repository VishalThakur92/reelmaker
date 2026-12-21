// Count & cut: the beat board on the Music page (storyboard.html).
// For someone who is not a musician: the song's beats as dots you can count (1 2 3 4, one row per part of
// the song), the reel's shots under them, and every cut drawn where it lands. Pick a pattern per part, snap
// the cuts onto the beats, click beats to add or remove cuts, drag cuts, or tap the cuts in while the music
// plays. Every change goes through the page's own storeReel(), so Save, Discard and the other tabs see it
// like any Music page edit; view settings use "beat_*" keys, which belong to no master section.
//
// Two halves. PURE (top): plain functions over arrays (grid, parts, patterns, snapping, taps, re-slotting the
// shots); node loads this file as a module to check them against known numbers. UI (bottom): the board,
// mounted by storyboard.html through window.SB once the song and the reel are loaded.
(function (root) {
  "use strict";
  // ------------------------------------------------------------------ PURE
  const MIN = 0.4;        // shortest shot a board edit makes (s)
  const ON = 0.040;       // a cut within 40 ms of a beat is on the beat
  const TAP_TOL = 0.080;  // a tap within 80 ms of a beat goes onto it
  const TAP_GAP = 0.4;    // a tap this close to the one before is ignored
  const KEY_GAP = 0.12;   // key presses closer than this are key bounce / repeat
  const EPS = 0.0015;     // "the same cut" (s)
  const r4 = v => Math.round(v * 1e4) / 1e4;
  const clone = o => JSON.parse(JSON.stringify(o));
  function nearest(arr, t) {
    const n = arr.length; if (!n) return -1; if (t <= arr[0]) return 0; if (t >= arr[n - 1]) return n - 1;
    let lo = 0, hi = n - 1; while (hi - lo > 1) { const m = (lo + hi) >> 1; arr[m] <= t ? lo = m : hi = m; }
    return t - arr[lo] <= arr[hi] - t ? lo : hi;
  }
  // fractional beat index of a time (beats keep their own spacing; outside the song the edge spacing goes on)
  function fracBeat(BT, t) {
    const n = BT.length; if (n < 2) return 0;
    if (t <= BT[0]) return (t - BT[0]) / (BT[1] - BT[0]);
    if (t >= BT[n - 1]) return n - 1 + (t - BT[n - 1]) / (BT[n - 1] - BT[n - 2]);
    let lo = 0, hi = n - 1; while (hi - lo > 1) { const m = (lo + hi) >> 1; BT[m] <= t ? lo = m : hi = m; }
    return lo + (t - BT[lo]) / (BT[lo + 1] - BT[lo]);
  }
  function timeAt(BT, u) {
    const n = BT.length; if (u <= 0) return BT[0] + u * (BT[1] - BT[0]);
    if (u >= n - 1) return BT[n - 1] + (u - n + 1) * (BT[n - 1] - BT[n - 2]);
    const i = Math.floor(u); return BT[i] + (u - i) * (BT[i + 1] - BT[i]);
  }
  // where each shot starts in the reel, rounded to 0.1 ms; the last entry is the reel's length
  function positions(shots) { const P = [0]; for (const x of shots) P.push(r4(P[P.length - 1] + (+x.dur || 0))); return P; }
  function offBeat(BT, t) { const i = nearest(BT, t); return i < 0 ? Infinity : t - BT[i]; }
  // the bars the reel covers: the bar holding the start (a start within 20 ms after a downbeat is on it), to
  // the bar holding the end. b0: index of the bar's first beat; n: its beats (from the grid, so 3- or 5-beat
  // bars keep their own count)
  function reelBars(BT, DB, s0, e) {
    if (!DB.length || BT.length < 2) return [];
    let i = 0; while (i + 1 < DB.length && DB[i + 1] <= s0 + 0.02) i++;
    const out = [];
    for (; i < DB.length && DB[i] < e - 0.02; i++) {
      const t0 = DB[i], t1 = i + 1 < DB.length ? DB[i + 1] : t0 + (i > 0 ? DB[i] - DB[i - 1] : 4 * (BT[1] - BT[0]));
      const b0 = nearest(BT, t0); let n = 0; while (b0 + n < BT.length && BT[b0 + n] < t1 - 0.02) n++;
      out.push({ si: i, t0, t1, b0, n: Math.max(1, n), partial: t1 > e + 0.02 || t0 < s0 - 0.02 });
    }
    return out;
  }
  const PART_NAME = { quiet: "Bass out", build: "Build", drop: "The drop", groove: "Groove" };
  // The parts (rows): runs of the same section kind per bar; the 4 bars from each drop are their own part;
  // runs over 4 bars split into 4-bar phrases counted from the drop (or bar 1); a piece under 2 whole bars
  // (and the partial bar at the end) joins the part before it. own: the first bar (0-based) of each part,
  // when the user split or joined parts. Returns [{a, b, kind, name, drop}] with bars [a, b).
  function makeParts(bars, kinds, drops, own) {
    const n = bars.length; if (!n) return [];
    const K = j => (kinds && kinds[bars[j].si]) || "groove";
    const ds = []; bars.forEach((b, j) => { if ((drops || []).includes(b.si) && b.t0 >= bars[0].t0) ds.push(j); });
    const dropOf = new Array(n).fill(-1); ds.forEach(d => { for (let j = d; j < Math.min(n, d + 4); j++) if (dropOf[j] < 0) dropOf[j] = d; });
    const full = p => bars.slice(p.a, p.b).filter(b => !b.partial).length;
    let starts;
    if (own && own.length) starts = [...new Set([0, ...own.filter(j => j > 0 && j < n)])].sort((x, y) => x - y);
    else {
      const runs = [];
      for (let j = 0; j < n; j++) {
        const key = dropOf[j] >= 0 ? "D" + dropOf[j] : K(j), last = runs[runs.length - 1];
        if (!last || last.key !== key) runs.push({ key, a: j, b: j + 1, drop: dropOf[j] >= 0 }); else last.b = j + 1;
      }
      const anchor = ds.length ? ds[0] : 0, pieces = [];
      runs.forEach(r => {
        if (r.drop) { pieces.push({ a: r.a, b: r.b, drop: true }); return; }
        let a = r.a; for (let j = r.a + 1; j < r.b; j++) if ((((j - anchor) % 4) + 4) % 4 === 0) { pieces.push({ a, b: j }); a = j; }
        pieces.push({ a, b: r.b });
      });
      const out = [];
      for (const p of pieces) { if (!p.drop && full(p) < 2 && out.length) out[out.length - 1].b = p.b; else out.push(Object.assign({}, p)); }
      starts = out.map(p => p.a);
    }
    const parts = starts.map((a, k) => ({ a, b: k + 1 < starts.length ? starts[k + 1] : n }));
    parts.forEach(p => {
      p.drop = ds.includes(p.a);
      const cnt = {}; for (let j = p.a; j < p.b; j++) cnt[K(j)] = (cnt[K(j)] || 0) + 1;
      p.kind = p.drop ? "drop" : Object.keys(cnt).sort((x, y) => cnt[y] - cnt[x])[0];
      p.name = PART_NAME[p.kind] || "Groove";
    });
    parts[parts.length - 1].name += " + end";
    return parts;
  }
  // the time span of each part: the first starts at the reel start, the last ends at the reel end
  function partTimes(parts, bars, s0, e) {
    parts.forEach((p, k) => { p.t0 = k === 0 ? s0 : bars[p.a].t0; p.t1 = k + 1 < parts.length ? bars[parts[k + 1].a].t0 : e; });
    return parts;
  }
  const PATTERNS = ["beat", "two", "bar", "twobar", "build"];
  const PAT_NAME = { beat: "Every beat", two: "Every 2 beats", bar: "Every bar", twobar: "Every 2 bars", build: "Build-up", tap: "Tap" };
  // The cuts a pattern puts inside a part (song times, strictly inside (t0, t1)); the part's start and end
  // are cuts as well, unless they are the reel's start or end. A beat that would leave less than MIN to the
  // part's start or end is not used (the partial beat at the reel's end joins the shot before it).
  function patternCuts(BT, bars, part, pat) {
    const t0 = part.t0, t1 = part.t1, pb = bars.slice(part.a, part.b), N = pb.length, out = [];
    let q = 0;   // beats counted from the part's first downbeat
    pb.forEach((bar, k) => {
      let step;
      if (pat === "beat") step = 1; else if (pat === "two") step = 2; else if (pat === "bar") step = bar.n;
      else if (pat === "twobar") step = k % 2 === 0 ? bar.n : 0;
      else if (pat === "build") step = N >= 2 && k === N - 1 ? 1 : k < Math.ceil(N / 2) ? bar.n : 2;
      for (let i = 0; i < bar.n; i++, q++) {
        const ok = step && (pat === "two" ? q % 2 === 0 : i % step === 0);
        const t = BT[bar.b0 + i]; if (ok && t !== undefined) out.push(t);
      }
    });
    return out.filter(t => t > t0 + MIN - 1e-6 && t < t1 - MIN + 1e-6);
  }
  // shortest shot a set of cuts makes in [t0, t1]
  function shortest(t0, inner, t1) { const s = [t0, ...inner, t1]; let m = Infinity; for (let i = 1; i < s.length; i++) m = Math.min(m, s[i] - s[i - 1]); return m; }
  // do the cuts in [t0, t1) match these (the part's own start counts when it is not the reel's start)?
  function sameCuts(have, want) { if (have.length !== want.length) return false; for (let i = 0; i < have.length; i++) if (Math.abs(have[i] - want[i]) > 0.005) return false; return true; }
  // Snap: each cut to its nearest target (positions in the reel). The reel's start and end never move. A
  // cut whose target is taken (or would leave a shot under MIN) takes the next target; if that runs into
  // the cut after it, it stays where it is.
  function snapPlan(P, targets, min) {
    min = min || MIN;
    const T = P[P.length - 1], cuts = P.slice(1, -1), out = [], stays = [];
    let prev = 0, coll = 0;
    for (let k = 0; k < cuts.length; k++) {
      const c = cuts[k], nxt = k + 1 < cuts.length ? cuts[k + 1] : T, lo = prev + min - 1e-6, hi = T - min + 1e-6;
      let i = nearest(targets, c), t = i < 0 ? c : targets[i];
      if (t < lo) {
        coll++; let j = i; while (j < targets.length && targets[j] < lo) j++;
        t = targets[j];
        if (t === undefined || t >= nxt - 1e-6 || t > hi) { stays.push(k); t = c; }
      } else if (t > hi) {
        let j = i; while (j >= 0 && targets[j] > hi) j--;
        if (j >= 0 && targets[j] >= lo) t = targets[j]; else { stays.push(k); t = c; }
      }
      out.push(r4(t)); prev = t;
    }
    return { cuts: out, stays, collisions: coll };
  }
  function snapTargets(BT, s0, T, half) {
    const out = [];
    for (let i = 0; i < BT.length; i++) {
      const p = BT[i] - s0; if (p > 0 && p < T) out.push(r4(p));
      if (half && i + 1 < BT.length) { const h = (BT[i] + BT[i + 1]) / 2 - s0; if (h > 0 && h < T) out.push(r4(h)); }
    }
    return out.sort((a, b) => a - b);
  }
  // Taps (song times, the tap delay already taken off): within tol of a beat a tap goes onto it, else it
  // stays exact; one closer than gap to the one kept before it is ignored ("too close").
  function snapTaps(raw, BT, opt) {
    const o = Object.assign({ tol: TAP_TOL, gap: TAP_GAP, snap: true }, opt || {});
    const out = []; let last = -Infinity;
    for (const t of raw.slice().sort((a, b) => a - b)) {
      const i = nearest(BT, t), off = t - BT[i], on = o.snap && Math.abs(off) <= o.tol, tt = on ? BT[i] : t;
      if (tt - last < o.gap - 1e-6) { out.push({ raw: t, t: tt, ignored: true, beat: i, off }); continue; }
      out.push({ raw: t, t: tt, on, beat: i, off }); last = tt;
    }
    return out;
  }
  // a shot's piece from `off` seconds into it, as its own shot: its content stays with the music
  function contFrom(x, off, ctx) {
    const y = clone(x);
    if (ctx.still(y)) y.in = 0; else y.in = +((+x.in || 0) + off * (+x.speed || 1)).toFixed(3);
    if (y.ramp) y.ramp = null; y.trans = "cut"; return y;
  }
  function growBack(x, ext, ctx) { const y = clone(x); if (!ctx.still(y)) y.in = +Math.max(0, (+x.in || 0) - ext * (+x.speed || 1)).toFixed(3); return y; }
  const CONTENT = ["file", "in", "x", "y", "scale", "speed", "zoom", "note", "fx", "kb", "turn", "flip", "reverse"];
  // Re-cut part [a, b) (song times) at `inner` cuts. The part's own shots (those starting in it) fill the new
  // slots in order, each keeping its clip and its centre; extra shots leave the reel; missing ones come
  // from ctx.pick(len). A shot from before the part that runs into it is cut at a; one that runs past b keeps
  // its piece after b, its in-point moved on by the overlap (a piece under MIN goes to its neighbour instead).
  // Cuts belong to the music: a slot starting on an old cut keeps that cut's transition and ramp, a new cut
  // is a plain cut. ctx: {span(x), clipDur(file), still(x), pick(len) -> shot | null}.
  function fillPart(shots, s0, a, b, inner, ctx) {
    const P = positions(shots), T = P[P.length - 1];
    let A = r4(a - s0), B = r4(b - s0); if (A < EPS) A = 0; if (B > T - EPS) B = T;
    const it = shots.map((x, k) => ({ x: clone(x), st: P[k], en: P[k + 1], st0: P[k], k }));
    const before = it.filter(o => o.st < A - EPS), part = it.filter(o => o.st >= A - EPS && o.st < B - EPS), after = it.filter(o => o.st >= B - EPS);
    const notes = [];
    const lp = part[part.length - 1];
    if (lp && lp.en > B + EPS) {
      if (lp.en - B >= MIN - 1e-6) { part.pop(); after.unshift({ x: contFrom(lp.x, B - lp.st, ctx), st: B, en: lp.en }); }
      else if (after.length) { const n1 = after[0]; n1.x = growBack(n1.x, n1.st - B, ctx); n1.st = B; lp.en = B; }
      else { B = T; lp.en = T; }
    }
    const L = before[before.length - 1];
    if (L && L.en > A + EPS) {
      if (L.en > B + EPS) after.unshift({ x: contFrom(L.x, B - L.st, ctx), st: B, en: L.en });
      if (A - L.st >= MIN - 1e-6) L.en = A;
      else { before.pop(); if (L.en <= B + EPS) part.unshift(L); const L2 = before[before.length - 1]; if (L2) L2.en = A; else A = 0; }
    }
    const ins = inner.map(t => r4(t - s0)).filter(p => p > A + MIN - 1e-6 && p < B - MIN + 1e-6).sort((x, y) => x - y);
    const S = [A]; for (const p of ins) if (p - S[S.length - 1] >= MIN - 1e-6) S.push(p);
    S.push(B);
    for (const o of it) if (o.x.ramp && o.st0 >= A - EPS && o.st0 < B - EPS && !S.some(st => Math.abs(st - o.st0) < EPS))
      notes.push(`Shot ${o.k + 1}'s ${o.x.ramp.preset} ramp sat on a cut this removes, so it is gone`);   // ramps belong to their cut
    const n = S.length - 1, m = part.length, out = [];
    let missing = 0;
    for (let j = 0; j < n; j++) {
      const st = S[j], d = r4(S[j + 1] - st), old = it.find(o => Math.abs(o.st0 - st) < EPS);
      let y;
      if (j < m) {
        const src = part[j].x; y = {}; CONTENT.forEach(k => { if (src[k] !== undefined) y[k] = clone(src[k]); });
        const slot = old ? old.x : null;
        y.dur = d; y.trans = slot ? slot.trans || "cut" : "cut"; y.ramp = slot && slot.ramp && !ctx.still(y) ? clone(slot.ramp) : null;
        // the other slot keys (anything not content) come with the slot, as moveShot keeps them
        if (slot) for (const k of Object.keys(slot)) if (!CONTENT.includes(k) && !(k in y)) y[k] = clone(slot[k]);
        if (ctx.still(y)) y.in = 0;
        else { const mid = (+src.in || 0) + ctx.span(src) / 2, cd = ctx.clipDur(y.file), sp = ctx.span(y);
          y.in = +Math.max(0, Math.min((isFinite(cd) ? cd : 1e9) - sp - 0.05, mid - sp / 2)).toFixed(3); }
      } else {
        y = ctx.pick(d); if (!y) { missing++; continue; }
        y.dur = d; y.trans = old ? old.x.trans || "cut" : "cut";
      }
      out.push(y);
    }
    if (missing) return { ok: false, need: n - m, missing, slots: n, was: m };
    const fin = o => { o.x.dur = r4(o.en - o.st); return o.x; };
    const res = [...before.map(fin), ...out, ...after.map(fin)].filter(x => x.dur > 0.0005);
    return { ok: true, shots: res, leaving: part.slice(n).map(o => o.x.file), added: Math.max(0, n - m), slots: n, was: m, notes };
  }
  // a cut at song time t: the shot under it splits; the piece after it is the next pick, or the same clip
  function splitAt(shots, s0, t, ctx) {
    const P = positions(shots), p = r4(t - s0);
    const k = P.findIndex((q, i) => i < P.length - 1 && p > q + EPS && p < P[i + 1] - EPS);
    if (k < 0) return { ok: false, why: "There is already a cut there." };
    if (p - P[k] < MIN - 1e-6 || P[k + 1] - p < MIN - 1e-6) return { ok: false, why: `A cut there would leave a shot under ${MIN} s.` };
    const sh = clone(shots), x = sh[k], d2 = r4(P[k + 1] - p);
    let y = ctx.pick ? ctx.pick(d2) : null, same = false;
    if (!y) { y = contFrom(x, p - P[k], ctx); same = true; }
    y.dur = d2; y.trans = "cut"; x.dur = r4(p - P[k]);
    sh.splice(k + 1, 0, y);
    return { ok: true, shots: sh, k: k + 1, same };
  }
  // remove cut k (the start of shot k): the shot before grows over shot k, whose clip leaves the reel
  function joinAt(shots, k) {
    if (k < 1 || k >= shots.length) return { ok: false, why: "No cut there." };
    const sh = clone(shots), P = positions(shots); sh[k - 1].dur = r4(P[k + 1] - P[k - 1]);
    const [gone] = sh.splice(k, 1);
    return { ok: true, shots: sh, leaving: [gone.file] };
  }
  // move cut k to reel position p: both shots keep their in-points (their tails grow or shrink)
  function moveCut(shots, k, p) {
    const P = positions(shots); if (k < 1 || k >= shots.length) return { ok: false, why: "No cut there." };
    const lo = P[k - 1] + MIN, hi = P[k + 1] - MIN;
    if (hi < lo) return { ok: false, why: "No room to move this cut." };
    const q = r4(Math.max(lo, Math.min(hi, p))), sh = clone(shots);
    sh[k - 1].dur = r4(q - P[k - 1]); sh[k].dur = r4(P[k + 1] - q);
    return { ok: true, shots: sh, p: q, clamped: Math.abs(q - p) > 1e-4 };
  }
  // the reel's shots at new cut positions (same count): every shot keeps its in-point
  function retime(shots, cuts) { const P = positions(shots), Q = [0, ...cuts, P[P.length - 1]], sh = clone(shots); sh.forEach((x, i) => { x.dur = r4(Q[i + 1] - Q[i]); }); return sh; }
  // the delay from taps against known click times: median offset of the last 12 taps, refused when uneven
  function tapDelayFrom(taps, clicksAt, per) {
    const off = taps.map(t => { const i = nearest(clicksAt, t); return t - clicksAt[i]; }).filter(o => Math.abs(o) < per / 2).slice(-12);
    if (off.length < 8) return { ok: false, why: off.length ? "Too few taps, try again" : "No taps heard, try again" };
    const med = a => { const s = a.slice().sort((x, y) => x - y), n = s.length; return n % 2 ? s[(n - 1) / 2] : (s[n / 2 - 1] + s[n / 2]) / 2; };
    const d = med(off), mad = med(off.map(o => Math.abs(o - d)));
    if (mad > 0.035) return { ok: false, why: "Too uneven, try again", mad };
    return { ok: true, delay: d, mad };
  }
  const PURE = { MIN, ON, TAP_TOL, TAP_GAP, KEY_GAP, r4, nearest, fracBeat, timeAt, positions, offBeat, reelBars, makeParts, partTimes,
    PATTERNS, PAT_NAME, patternCuts, shortest, sameCuts, snapPlan, snapTargets, snapTaps, tapDelayFrom, fillPart, splitAt, joinAt, moveCut, retime };
  if (typeof module !== "undefined" && module.exports) { module.exports = PURE; return; }

  // ------------------------------------------------------------------ UI
  const LS = { get: k => { try { return localStorage.getItem(k); } catch (e) { return null; } }, set: (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} } };
  const Q = s => String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;");
  const fmt2 = t => { t = Math.max(0, t); return `${Math.floor(t / 60)}:${(t % 60).toFixed(2).padStart(5, "0")}`; };
  const ms = v => Math.round(v * 1000);
  const reduceMotion = () => window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  const CSS = `
#bbSw{display:inline-flex;border:1px solid var(--line-2);border-radius:var(--r);overflow:hidden;height:32px}
#bbSw button{background:transparent;border:0;color:var(--tx-2);font:inherit;font-size:13px;padding:0 12px;cursor:pointer}
#bbSw button+button{border-left:1px solid var(--line-2)}
#bbSw button.on{background:var(--ac-soft);color:var(--ac-tx);font-weight:600}
#bbSw[hidden]{display:none}
#cutView[hidden],#secView[hidden]{display:none}
.bb-tools{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:2px 0 14px;min-height:36px}
.bb-tools .btn{height:32px;padding:0 10px;font-size:13px}
.bb-tools .btn.on{background:var(--ac-soft);border-color:var(--ac);color:var(--ac-tx)}
.bb-tools .btn:disabled{opacity:.45;cursor:default}
.bb-tools .sep{width:1px;height:22px;background:var(--line-2);margin:0 6px}
.bb-tools .lbl{color:var(--mu);font-size:12px}
.bb-seg{display:inline-flex;border:1px solid var(--line-2);border-radius:var(--r);overflow:hidden}
.bb-seg button{background:transparent;border:0;color:var(--tx-2);font:inherit;font-size:12px;height:30px;padding:0 10px;cursor:pointer}
.bb-seg button+button{border-left:1px solid var(--line-2)}.bb-seg button.on{background:var(--ac-soft);color:var(--ac-tx);font-weight:600}
.bb-hint{color:var(--mu);font-size:12px}
.bb-meter{margin-left:auto;display:flex;align-items:center;gap:10px;font-size:13px;color:var(--tx-2)}
.bb-meter b{color:var(--tx);font-weight:600}
.bb-ticks{display:flex;gap:2px}.bb-ticks i{width:6px;height:12px;border:1px solid var(--line-3);border-radius:1px;cursor:pointer}
.bb-ticks i.on{background:var(--ac);border-color:var(--ac)}.bb-ticks i.hl{outline:1px solid var(--tx);outline-offset:1px}
.bb-notes .gnote{margin:0 0 12px}
.bb-take{display:flex;align-items:center;gap:10px;min-height:40px;border:1px solid var(--ac);border-radius:var(--r);padding:4px 6px 4px 12px;margin:0 0 12px;font-size:13px;color:var(--tx-2);background:var(--panel)}
.bb-take b{color:var(--tx);font-weight:600}.bb-take span.t{flex:1}.bb-take label{display:flex;gap:5px;align-items:center;font-size:12px;color:var(--tx-2);cursor:pointer}
.bb-main{display:grid;grid-template-columns:272px minmax(0,1fr);gap:20px;align-items:start}
.bb-left{position:sticky;top:64px;display:flex;flex-direction:column;gap:12px}
.bb-count{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:12px 14px;height:132px}
.bb-count .l{font-size:12px;color:var(--mu);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.bb-count .l b{color:var(--tx);font-weight:600}
.bb-cs{display:flex;justify-content:space-between;margin:8px 0}
.bb-cs i{width:52px;height:52px;border-radius:50%;border:1px solid var(--line-3);display:flex;align-items:center;justify-content:center;font:600 20px var(--font);font-style:normal;color:var(--tx-2)}
.bb-cs i.on{background:var(--ac);border-color:var(--ac);color:var(--bg)}.bb-cs i.ready{border-color:var(--ac);color:var(--ac-tx)}
.bb-sq{display:flex;gap:3px;flex-wrap:wrap}.bb-sq i{width:8px;height:8px;border-radius:1px}.bb-sq i.on{background:var(--ac)!important}
.bb-pv{position:relative;width:270px;height:480px;border-radius:var(--r);overflow:hidden;background:#000}
.bb-pv canvas{width:270px!important;height:480px!important;display:block;border-radius:0!important}
.bb-pv .ov{position:absolute;left:0;right:0;bottom:0;padding:22px 10px 8px;font-size:12px;color:var(--media-tx);background:linear-gradient(transparent,rgba(0,0,0,.75));pointer-events:none}
.bb-delay{font-size:12px;color:var(--mu)}.bb-delay a{cursor:pointer}.bb-delay.need{color:var(--ac-tx)}
.bb-grid{min-width:0}
.bb-head{display:flex;justify-content:space-between;align-items:center;font-size:12px;color:var(--mu);margin:0 0 8px;width:232px}
.bb-head a{cursor:pointer;font-size:12px}
.bb-row{display:grid;grid-template-columns:232px minmax(0,1fr);gap:12px;margin:0 0 18px}
.bb-card{position:relative;background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:10px 10px 10px 14px;cursor:pointer;align-self:start}
.bb-card.sel{border-color:var(--ac)}
.bb-card .stripe{position:absolute;left:0;top:8px;bottom:8px;width:3px;border-radius:2px}
.bb-card .ti{font-size:13px;font-weight:600;color:var(--tx);margin:0 0 7px}.bb-card .ti span{font-weight:400;color:var(--mu)}
.bb-chips{display:grid;grid-template-columns:1fr 1fr;gap:5px}
.bb-chip{height:24px;display:flex;align-items:center;gap:6px;padding:0 7px;border:1px solid var(--line-2);border-radius:6px;background:transparent;color:var(--tx-2);font:inherit;font-size:11px;cursor:pointer;white-space:nowrap;overflow:hidden}
.bb-chip:hover:not(:disabled){border-color:var(--line-5);color:var(--tx)}
.bb-chip.lit{background:var(--ac-soft);border-color:var(--ac);color:var(--ac-tx);font-weight:600}
.bb-chip:disabled,.bb-chip.no{opacity:.4;cursor:not-allowed}
.bb-gl{display:inline-flex;gap:1px;align-items:flex-end;height:10px;flex:none}.bb-gl i{width:2px;height:4px;background:currentColor;opacity:.45}.bb-gl i.c{height:10px;opacity:1}
.bb-card .meta{font:11px var(--mono);color:var(--mu);margin-top:7px;line-height:1.5}.bb-card .meta a{cursor:pointer;font-family:var(--font)}
.bb-card .bad{color:var(--bad)}
.bb-bars{display:flex;flex-wrap:wrap;gap:12px 8px;align-content:flex-start}
.bb-bar{position:relative;flex:none}
.bb-lab{height:18px;display:flex;align-items:center;gap:6px;font-size:10px;color:var(--mu);white-space:nowrap;position:relative}
.bb-lab span.l{flex:none}.bb-lab.taps span.l{opacity:.2}.bb-lab.bb-ldrop{color:var(--tx);font-weight:600}
.bb-lab .x{display:none;margin-left:auto;font-size:10px;color:var(--tx-2);border:1px solid var(--line-2);border-radius:4px;padding:0 5px;background:var(--panel);cursor:pointer;line-height:14px}
.bb-lab:hover .x{display:inline-block}.bb-lab .x:hover{color:var(--tx);border-color:var(--line-5)}
.bb-call{position:absolute;top:-21px;left:0;z-index:2;white-space:nowrap;height:18px;display:inline-flex;align-items:center;gap:4px;padding:0 6px;border-radius:8px;border:1px solid var(--ac);color:var(--ac-tx);font-size:10px;font-weight:600;background:var(--ac-soft)}
.bb-call button{border:0;background:transparent;color:var(--ac-tx);font:inherit;text-decoration:underline;cursor:pointer;padding:0}
.bb-box{position:relative;background:var(--panel);border:1px solid var(--line);border-radius:6px}
.bb-bar.bb-drop .bb-box{border-color:var(--tx)}.bb-bar.now .bb-box{outline:1px solid var(--ac);outline-offset:1px}
.bb-dots{position:relative;height:40px}
.bb-dot{position:absolute;border-radius:50%;background:var(--tx);cursor:pointer;transition:transform .1s}
.bb-dot.guess{background:transparent!important;border:1.5px solid var(--tx)}
.bb-dot.beat{transform:scale(1.25)}
.bb-dot:hover{outline:2px solid var(--line-5);outline-offset:2px}
.bb-hd{position:absolute;top:18.5px;width:3px;height:3px;border-radius:50%;background:var(--line-3);pointer-events:none}
.bb-nums{position:relative;height:13px;font:10px var(--mono);color:var(--mu)}.bb-nums span{position:absolute;width:40px;text-align:center;top:-2px}.bb-nums span.one{font-weight:600;color:var(--tx-2)}
.bb-drums{position:relative;height:14px;border-top:1px solid var(--line)}.bb-drums i{position:absolute;bottom:2px;width:4px;background:var(--tx-2);border-radius:1px}
.bb-hatch{position:absolute;top:0;bottom:0;background:repeating-linear-gradient(45deg,var(--line) 0 2px,transparent 2px 7px);pointer-events:none}
.bb-strip{position:relative;height:56px;margin-top:4px;border-radius:4px;background:var(--panel-2);overflow:hidden}
.bb-strip .e{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:11px;color:var(--mu);text-align:center;padding:0 6px}
.bb-sh{position:absolute;top:0;bottom:0;background-color:#000;background-repeat:repeat-x;background-size:auto 100%;border-right:1px solid var(--bg);cursor:pointer}
.bb-sh .n{position:absolute;left:2px;bottom:2px;font:10px var(--mono);color:var(--media-tx);background:rgba(0,0,0,.6);padding:0 3px;border-radius:3px}
.bb-sh .d{position:absolute;right:3px;bottom:2px;font:10px var(--mono);color:var(--media-tx);background:rgba(0,0,0,.6);padding:0 3px;border-radius:3px}
.bb-sh.hov{box-shadow:inset 0 0 0 2px var(--tx)}
.bb-ov{position:absolute;inset:0;pointer-events:none}
.bb-cut{position:absolute;width:0;border-left:2px solid var(--ac)}
.bb-cut.off{border-left-style:dashed}.bb-cut.sel{border-left-width:3px;box-shadow:0 0 0 4px var(--ac-soft)}
.bb-cut.ghost{border-left:2px dashed var(--ac);opacity:.6}.bb-cut.gone{opacity:.25}
.bb-cut.hl{box-shadow:0 0 0 4px var(--ac-soft)}
.bb-ring{position:absolute;border:2px solid var(--ac);border-radius:50%;pointer-events:none}
.bb-dia{position:absolute;width:8px;height:8px;border:2px solid var(--ac);transform:rotate(45deg);background:var(--panel)}
.bb-hit{position:absolute;width:12px;pointer-events:auto;cursor:ew-resize}.bb-dia.bb-hit{width:8px}
.bb-end{position:absolute;width:0;border-left:2px solid var(--tx)}.bb-end span{position:absolute;top:-1px;left:4px;font-size:10px;color:var(--tx);white-space:nowrap;background:var(--panel);padding:0 2px}
.bb-arrow{position:absolute;height:2px;background:var(--ac);opacity:.8}.bb-arrow::after{content:"";position:absolute;top:-3px;border:4px solid transparent}
.bb-arrow.r::after{right:-6px;border-left-color:var(--ac)}.bb-arrow.l::after{left:-6px;border-right-color:var(--ac)}
.bb-arrow span{position:absolute;top:-13px;left:0;font-size:10px;color:var(--mu);white-space:nowrap}
.bb-tap{position:absolute;width:10px;height:10px;transform:rotate(45deg);pointer-events:auto}
.bb-tap.on{background:var(--ac)}.bb-tap.ex{border:2px solid var(--ac);background:var(--panel)}.bb-tap.ig{background:var(--line-3)}
.bb-ph{position:absolute;width:2px;background:var(--tx);pointer-events:none}
#bbTip{position:fixed;z-index:120;background:var(--panel);border:1px solid var(--line-2);border-radius:6px;padding:4px 8px;font-size:12px;color:var(--tx);pointer-events:none;box-shadow:var(--shadow);white-space:nowrap}
#bbStat{float:right;color:var(--tx-2);max-width:60%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#bbToast{position:fixed;bottom:60px;left:50%;transform:translateX(-50%);z-index:99;background:var(--panel);border:1px solid var(--line-2);border-radius:12px;padding:8px 10px 8px 14px;font-size:13px;color:var(--tx);box-shadow:var(--shadow);display:flex;gap:10px;align-items:center;max-width:80vw}
#bbToast .btn{height:28px;padding:0 10px;font-size:12px}
#bbPop{position:fixed;inset:0;z-index:150;background:var(--scrim);display:flex;align-items:center;justify-content:center}
#bbPop .bx{background:var(--panel);border:1px solid var(--line-2);border-radius:12px;padding:18px 20px;width:380px;box-shadow:var(--shadow-lg)}
#bbPop h3{margin:0 0 6px;font-size:15px}#bbPop p{margin:0 0 12px;color:var(--tx-2);font-size:13px}#bbPop .row2{display:flex;gap:8px;justify-content:flex-end;margin-top:12px}
#bbPop .big{font:600 28px var(--mono);text-align:center;margin:8px 0;color:var(--tx)}#bbPop .bad{color:var(--bad)}
@media (max-width:1199px){.bb-row{grid-template-columns:minmax(0,1fr);gap:6px}.bb-head{width:auto}
 .bb-card{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;padding:6px 10px 6px 14px;min-height:28px}
 .bb-card .ti{margin:0}.bb-chips{display:flex;flex-wrap:wrap;gap:4px}.bb-chip{height:22px}.bb-card .meta{margin:0}}
@media (max-width:900px){.bb-main{grid-template-columns:minmax(0,1fr)}.bb-left{position:static;flex-direction:row;flex-wrap:wrap}}
`;
  let SB = null, active = false, M = null, selPart = null, selCut = null, hoverPrev = null, hoverTick = null;
  let undo = [], redo = [], snapHalf = false, drums = LS.get("beat_drums") === "1", clickOn = LS.get("beat_click") === "1";
  let take = null, skipMeasure = false, userScrolled = false, autoScrolling = false, lastKey = -1, clicks = [], hoverShot = null, drag = null;
  const tapDelay = () => { const v = parseFloat(LS.get("beat_tap_delay")); return isFinite(v) ? v : null; };
  const $ = id => document.getElementById(id);
  const viewKey = "beat_view";

  // ---- the model of what is on the board, made fresh on every render
  function model() {
    const D = SB.D, G = SB.G, BT = G.beats, R = SB.REEL, S = SB.S;
    const s0 = +S.start, T = R.shots.length ? positions(R.shots).pop() : +S.len, e = s0 + T;
    const bars = reelBars(BT, G.downbeats, s0, e);
    const pkey = `${D.file || D.song}|${s0.toFixed(2)}`;
    let own = null; try { own = (JSON.parse(LS.get("beat_parts") || "{}") || {})[pkey] || null; } catch (err) {}
    const parts = partTimes(makeParts(bars, D.kind, D.drops, own ? own.map(b => b - 1) : null), bars, s0, e);
    const P = positions(R.shots), cuts = P.slice(1, -1).map(p => s0 + p);
    const st = G.strength && G.strength.low ? G.strength : null, sv = [];
    if (st) bars.forEach(b => { for (let i = 0; i < b.n; i++) { const k = b.b0 + i; if (BT[k] >= s0 - 0.02 && BT[k] <= e) sv.push(Math.max(st.low[k] || 0, st.mid[k] || 0, st.high[k] || 0)); } });
    sv.sort((x, y) => x - y);
    const p95 = sv.length ? Math.max(1e-6, sv[Math.min(sv.length - 1, Math.floor(sv.length * 0.95))]) : 1;
    const drops = (D.drops || []).map(i => G.downbeats[i]).filter(t => t > s0 + 0.02 && t < e - 0.02);
    const guess = typeof G.confidence == "number" && G.confidence < 0.5;
    return { D, G, BT, R, s0, T, e, bars, parts, P, cuts, st, p95, drops, guess, pkey, own: !!own, beat: 60 / (G.bpm || 120) };
  }
  const onBeatT = t => Math.abs(offBeat(M.BT, t)) <= ON + 1e-9;
  function halfOff(t) { const u = fracBeat(M.BT, t), h = Math.round(u * 2) / 2; return h % 1 ? Math.abs(t - timeAt(M.BT, h)) : Infinity; }
  // where a time sits: box j (by beat), x in px inside it
  function boxOf(t) {
    const u = fracBeat(M.BT, t);
    for (let j = 0; j < M.bars.length; j++) { const b = M.bars[j]; if (u >= b.b0 - 0.5 - 1e-9 && u < b.b0 + b.n - 0.5 - 1e-9) return j; }
    return u < M.bars[0].b0 ? 0 : M.bars.length - 1;
  }
  const xIn = (j, t) => 40 * (fracBeat(M.BT, t) - M.bars[j].b0) + 20;
  const boxT0 = j => timeAt(M.BT, M.bars[j].b0 - 0.5), boxT1 = j => timeAt(M.BT, M.bars[j].b0 + M.bars[j].n - 0.5);
  function where(t) { const j = boxOf(t), u = fracBeat(M.BT, t) - M.bars[j].b0; return { bar: j + 1, beat: u + 1 }; }
  function whereTx(t, exactIfOff) {
    const w = where(t), rb = Math.round(w.beat);
    if (Math.abs(offBeat(M.BT, t)) <= ON) return `bar ${w.bar}, on ${rb}`;
    if (exactIfOff) { const i = Math.max(0, Math.floor(fracBeat(M.BT, t) + 1e-9)), wb = where(M.BT[i]); return `bar ${wb.bar}, ${ms(t - M.BT[i])} ms after beat ${Math.round(wb.beat)}`; }
    return `bar ${w.bar}, beat ${w.beat.toFixed(1)}`;
  }
  const partOf = t => { for (let k = 0; k < M.parts.length; k++) if (t >= M.parts[k].t0 - EPS && t < M.parts[k].t1 - EPS) return k; return M.parts.length - 1; };
  function partCuts(p) { return M.cuts.filter(t => t >= p.t0 - 0.005 && t < p.t1 - 0.005); }
  function patternFor(p, pat) { const inner = patternCuts(M.BT, M.bars, p, pat); return { inner, want: (p.t0 > M.s0 + EPS ? [p.t0] : []).concat(inner), min: shortest(p.t0, inner, p.t1) }; }

  // ---- operations: plan on a copy, preview on hover, apply on click (with undo)
  function ctx(used) {
    const R = SB.REEL, files = used || new Set(R.shots.map(x => x.file));
    const pool = SB.PICKED.map(c => SB.CAT.find(i => i.id == c.ids[0])).filter(Boolean).filter(i => SB.clipDur(i.file) > 0.6 || i.still);
    return {
      span: x => STUDIO.srcSpan(x), clipDur: f => SB.clipDur(f), still: x => SB.isPhoto(x),
      left: () => pool.filter(i => !files.has(i.file)).length,
      pick: d => { const it = pool.find(i => !files.has(i.file) && (i.still || SB.clipDur(i.file) - 0.05 >= d)); if (!it) return null; files.add(it.file);
        const room = SB.clipDur(it.file) - 0.05, inn = Math.max(0, Math.min(room - d, it.start + Math.max(0, ((it.end - it.start) - d) / 2)));
        const nx = { file: it.file, in: +inn.toFixed(3), dur: d, x: STUDIO.isVertical(it, SB.CAT) ? null : 0.5, zoom: true, speed: 1, trans: "cut", ramp: null, note: "added by pattern" };
        if (it.still) Object.assign(nx, STUDIO.stillShot(STUDIO.asStill({ file: it.file }, it, SB.CAT)));
        return nx; },
    };
  }
  // the page's own fitting (clip ends, speed, ramps) on the planned shots, with what it says
  function fitAll(shots, before) {
    const R = SB.REEL, keep = R.shots, notes = [], moved = [], same = new Set(before.map(o => JSON.stringify(o)));
    R.shots = shots;
    try {
      shots.forEach((x, i) => {
        if (same.has(JSON.stringify(x))) return;   // a shot the edit did not touch (it may only have moved along) is left as it was
        const was = +x.in || 0, f = SB.fitShot(x, i);
        if (f.slowed) notes.push(`Shot ${i + 1} (${x.file}) is slowed to ${x.speed}x so it fits its clip.`);
        if (f.note) notes.push(f.note);
        if (!x.ramp && !SB.isPhoto(x) && Math.abs((+x.in || 0) - was) > 0.004) moved.push(`Shot ${i + 1} needs ${((was - x.in) * 1).toFixed(2)} s more footage, so its in-point moves earlier.`);
        SB.refitAround(i, notes, false);
      });
    } finally { R.shots = keep; }
    const xf = STUDIO.xfadeDur(), blends = shots.map((x, i) => i > 0 && STUDIO.isBlend(x.trans) && (x.dur < 2 * xf || shots[i - 1].dur < 2 * xf) ? i + 1 : 0).filter(Boolean);
    if (blends.length) notes.push(`Shot${blends.length > 1 ? "s" : ""} ${blends.join(", ")}: the blend into ${blends.length > 1 ? "them is" : "it is"} long for so short a shot (${xf.toFixed(2)} s blend).`);
    return [...moved, ...[...new Set(notes)]];
  }
  function finish(res, before) { if (!res.ok) return res; res.notes = (res.notes || []).concat(fitAll(res.shots, before)); res.after = positions(res.shots).slice(1, -1).map(p => M.s0 + p); return res; }
  function planPattern(k, pat) {
    const p = M.parts[k], R = SB.REEL, pf = patternFor(p, pat);
    if (pf.min < MIN - 1e-6) return { ok: false, why: `Shots would be ${pf.min.toFixed(2)} s, under the ${MIN} s minimum`, dis: true };
    if (!R.shots.length) return planEmpty(pat);
    const before = clone(R.shots), c = ctx(), res = fillPart(before, M.s0, p.t0, p.t1, pf.inner, c);
    if (!res.ok) return { ok: false, why: `Needs ${res.missing} more clip${res.missing > 1 ? "s" : ""}; ${c.left()} left in your picks. Pick more in Clips, or choose a slower pattern.`, bad: true };
    res.text = `${p.name.replace(" + end", "")}: ${PAT_NAME[pat].toLowerCase()} · ${res.slots} shot${res.slots > 1 ? "s" : ""} (was ${res.was})` + (res.leaving.length ? ` · ${res.leaving.length > 1 ? "Shots" : "Shot"} with ${res.leaving.join(", ")} left the reel` : "") + (res.added ? ` · ${res.added} added from your picks` : "");
    return finish(res, before);
  }
  // an empty reel: the pattern in every part builds the reel from the picks
  function planEmpty(pat) {
    let inner = [];
    for (const p of M.parts) { const pf = patternFor(p, pat); if (pf.min < MIN - 1e-6) return { ok: false, why: `Shots would be ${pf.min.toFixed(2)} s, under the ${MIN} s minimum`, dis: true }; inner = inner.concat(pf.want); }
    const ts = [...inner.filter(t => t > M.s0 + MIN - 1e-6 && t < M.e - MIN + 1e-6), M.e], c = ctx(new Set()), sh = []; let prev = M.s0;
    for (const t of ts) { const y = c.pick(r4(t - prev)); if (!y) return { ok: false, why: `Needs ${ts.length - sh.length} more clips; ${c.left()} left in your picks. Pick more in Clips, or choose a slower pattern.`, bad: true }; y.dur = r4(r4(t - M.s0) - r4(prev - M.s0)); sh.push(y); prev = t; }
    return finish({ ok: true, shots: sh, leaving: [], text: `Built the reel from your picks: ${PAT_NAME[pat].toLowerCase()} · ${sh.length} shots` }, []);
  }
  function planSnap(half) {
    const R = SB.REEL; if (R.shots.length < 2) return { ok: false, why: "No cuts to snap." };
    const P = positions(R.shots), sp = snapPlan(P, snapTargets(M.BT, M.s0, M.T, half), MIN), before = clone(R.shots);
    const res = { ok: true, shots: retime(before, sp.cuts), leaving: [], stays: sp.stays, collisions: sp.collisions };
    const mv = sp.cuts.map((c, k) => c - P[k + 1]), moved = mv.filter(v => Math.abs(v) > 0.001).map(Math.abs).sort((a, b) => a - b);
    res.moves = sp.cuts.map((c, k) => ({ from: M.s0 + P[k + 1], to: M.s0 + c })).filter(m => Math.abs(m.to - m.from) > 0.001);
    res.text = moved.length ? `Snap ${moved.length} cut${moved.length > 1 ? "s" : ""} to the ${half ? "½ beat" : "beat"}: median move ${ms(moved.length % 2 ? moved[(moved.length - 1) / 2] : (moved[moved.length / 2 - 1] + moved[moved.length / 2]) / 2)} ms, up to ${ms(moved[moved.length - 1])} ms` : `Every cut is already on the ${half ? "½ beat" : "beat"}.`;
    if (sp.stays.length) res.text += ` · ${sp.stays.map(k => `Cut ${k + 1} stays: no room`).join(", ")}`;
    return finish(res, before);
  }
  function planSplit(t) { const before = clone(SB.REEL.shots), c = ctx(), res = splitAt(before, M.s0, t, c); if (!res.ok) return res;
    const y = res.shots[res.k]; res.text = res.same ? `New cut at ${whereTx(t)} · no unused picks left, so shot ${res.k + 1} continues ${y.file}` : `New cut at ${whereTx(t)} · new shot from ${y.file} · drag a clip from Your clips onto it to change`;
    res.leaving = []; res.sel = res.k; return finish(res, before); }
  function planJoin(k) { const before = clone(SB.REEL.shots), res = joinAt(before, k); if (!res.ok) return res;
    res.text = `Cut ${k} removed (${whereTx(M.cuts[k - 1])}) · shot ${k} grows over shot ${k + 1}; ${res.leaving[0]} goes back to Your clips`; return finish(res, before); }
  function planMove(k, t) { const before = clone(SB.REEL.shots), res = moveCut(before, k, r4(t - M.s0)); if (!res.ok) return res;
    res.text = `Cut ${k} to ${whereTx(M.s0 + res.p)}` + (res.clamped ? ` (as far as it goes: shots stay ${MIN} s or longer)` : ""); res.sel = k; return finish(res, before); }
  function planTake() {
    if (!take) return { ok: false, why: "No taps." };
    const kept = tapsOf(take).filter(x => !x.ignored); if (!kept.length) return { ok: false, why: "No taps to use." };
    const R = SB.REEL; if (!R.shots.length) return { ok: false, why: "The reel has no shots yet: pick a pattern first." };
    const ks = [...new Set(kept.map(x => partOf(x.t)))], before = clone(R.shots), c = ctx();
    let sh = before, was = 0, now = 0, leaving = [], notes = [];
    for (const k of ks) { const p = M.parts[k], ts = kept.map(x => x.t).filter(t => t >= p.t0 - 1e-6 && t < p.t1);
      const res = fillPart(sh, M.s0, p.t0, p.t1, ts, c);
      if (!res.ok) return { ok: false, why: `Needs ${res.missing} more clips; ${c.left()} left in your picks.`, bad: true };
      sh = res.shots; was += res.was; now += res.slots; leaving = leaving.concat(res.leaving); notes = notes.concat(res.notes); }
    const bars = ks.map(k => `${M.parts[k].a + 1}–${M.parts[k].b}`).join(", ");
    return finish({ ok: true, shots: sh, leaving, notes, text: `Taps used in bars ${bars} · ${now} shots (was ${was})` + (leaving.length ? ` · ${leaving.join(", ")} left the reel` : "") }, before);
  }
  function apply(res, label) {
    if (!res || !res.ok) { if (res && res.why) say(res.why, true); return false; }
    const R = SB.REEL;
    undo.push({ shots: JSON.stringify(R.shots), music: JSON.stringify(R.music), sel: selCut }); if (undo.length > 30) undo.shift(); redo = [];
    R.shots = res.shots; selCut = res.sel != null ? res.sel : null; hoverPrev = null;
    SB.storeReel(); SB.load(); SB.render();
    const t = [res.text || label, ...(res.notes || [])].filter(Boolean).join(" · ");
    toast(Q(t), true); say(t);
    return true;
  }
  function restore(from, to) {
    if (!from.length) return; const R = SB.REEL, s = from.pop();
    to.push({ shots: JSON.stringify(R.shots), music: JSON.stringify(R.music), sel: selCut });
    R.shots = JSON.parse(s.shots); R.music = JSON.parse(s.music); selCut = s.sel; hoverPrev = null;
    SB.storeReel(); SB.load(); SB.render(); const w = from === undo ? "Undone" : "Redone"; toast(w); say(w);
  }

  // ---- status, toasts, tooltip
  function say(t, bad) { const el = $("bbStat"); if (el) { el.textContent = t || ""; el.style.color = bad ? "var(--bad)" : ""; el.title = t || ""; } }
  function toast(html, withUndo, btn) {
    let el = $("bbToast"); if (!el) { el = document.createElement("div"); el.id = "bbToast"; document.body.appendChild(el); }
    el.innerHTML = `<span>${html}</span>` + (btn ? `<button class="btn" id="bbTB">${btn[0]}</button>` : "") + (withUndo ? `<button class="btn" id="bbTU" title="Ctrl+Z">Undo</button>` : "");
    if (withUndo) $("bbTU").onclick = () => { restore(undo, redo); el.remove(); };
    if (btn) $("bbTB").onclick = () => { btn[1](); el.remove(); };
    clearTimeout(el.h); el.h = setTimeout(() => el.remove(), Math.max(3500, html.length * 45));
  }
  function tip(e, t) { let el = $("bbTip"); if (!t) { if (el) el.remove(); return; } if (!el) { el = document.createElement("div"); el.id = "bbTip"; document.body.appendChild(el); }
    el.textContent = t; const w = el.offsetWidth; el.style.left = Math.min(innerWidth - w - 8, e.clientX + 12) + "px"; el.style.top = (e.clientY + 16) + "px"; }

  // ---- drawing
  function kcolVar(k) { return k == "drop" ? "var(--tx)" : k == "build" ? "var(--tx-2)" : k == "quiet" ? "var(--line-2)" : "var(--mu)"; }
  function glyph(pat) { const g = { beat: "11111111", two: "10101010", bar: "10001000", twobar: "10000000", build: "10001011" }[pat]; return g ? `<span class="bb-gl">${[...g].map(c => `<i class="${c == "1" ? "c" : ""}"></i>`).join("")}</span>` : STUDIO.icon("play").replace('class="ico"', 'class="ico" style="width:11px;height:11px"'); }
  function perRow(el) { const w = (el && el.clientWidth) || 840; return Math.max(1, Math.min(5, Math.floor((w + 8) / 168))); }
  function renderTools() {
    const t = $("bbTools"), playing = SB.playing && SB.mode === "shots";
    t.innerHTML = `<button class="btn" id="bbPlay" title="Space">${STUDIO.icon("play")}${playing ? "Stop" : "Play section"} <kbd>Space</kbd></button>
<button class="btn${take ? " on" : ""}" id="bbTapB" title="Tap T while the music plays: each tap is a cut"><span style="color:var(--ac)">●</span>Tap <kbd>T</kbd></button>
<button class="btn" id="bbUndo" title="Undo (Ctrl+Z)"${undo.length ? "" : " disabled"}>↶</button><button class="btn" id="bbRedo" title="Redo (Ctrl+Y)"${redo.length ? "" : " disabled"}>↷</button>
<span class="sep"></span><span class="lbl">Snap cuts to</span><span class="bb-seg"><button data-h="0" class="${snapHalf ? "" : "on"}">Beat</button><button data-h="1" class="${snapHalf ? "on" : ""}">½ beat</button></span>
<button class="btn" id="bbSnap"></button><span class="bb-hint" id="bbSnapH"></span>
<span class="sep"></span>${M.st ? `<button class="btn${drums ? " on" : ""}" id="bbDrums" title="Kick, clap and hat lanes under the dots (D). The clap row also picks up vocals and synths.">Drums</button>` : ""}<button class="btn${clickOn ? " on" : ""}" id="bbClick" title="A click on every beat while playing, louder on 1">Click</button>
<div class="bb-meter" id="bbMeter"></div>`;
    $("bbPlay").onclick = playToggle; $("bbTapB").onclick = () => tapKey(null, true);
    $("bbUndo").onclick = () => restore(undo, redo); $("bbRedo").onclick = () => restore(redo, undo);
    t.querySelectorAll("[data-h]").forEach(b => b.onclick = () => { snapHalf = b.dataset.h === "1"; render(); });
    const sn = $("bbSnap"), pl = planSnap(snapHalf), n = pl.ok ? (pl.moves || []).length : 0;
    sn.textContent = n ? `Snap ${n} cut${n > 1 ? "s" : ""}` : "All snapped"; sn.disabled = !n;
    const mv = (pl.moves || []).map(m => Math.abs(m.to - m.from)); $("bbSnapH").textContent = n ? `up to ${ms(Math.max(...mv))} ms` : "";
    sn.onmouseenter = () => preview(pl); sn.onmouseleave = () => preview(null); sn.onclick = () => apply(planSnap(snapHalf));
    if ($("bbDrums")) $("bbDrums").onclick = () => { drums = !drums; LS.set("beat_drums", drums ? "1" : "0"); render(); };
    $("bbClick").onclick = () => { clickOn = !clickOn; LS.set("beat_click", clickOn ? "1" : "0"); if (SB.playing) scheduleClicks(); render(); };
  }
  function renderMeter(after) {
    const el = $("bbMeter"); if (!el) return; const cuts = after || M.cuts;
    if (!M.R.shots.length || !M.cuts.length) { el.innerHTML = ""; return; }
    const on = cuts.map(onBeatT), n = on.filter(Boolean).length, half = cuts.filter((t, i) => !on[i] && halfOff(t) <= ON).length, now = M.cuts.filter(onBeatT).length;
    const w = M.guess ? "Near a beat" : "On the beat";
    el.innerHTML = `<span>${w} ${after ? `${now} → ` : ""}<b>${n}</b> of ${cuts.length}${half ? ` <span class="bb-hint">· ${half} on a ½ beat</span>` : ""}</span><span class="bb-ticks">${on.map((o, i) => `<i data-k="${i + 1}" class="${o ? "on" : ""}" title="Cut ${i + 1}: ${whereTx(cuts[i], true)}"></i>`).join("")}</span>`;
    el.querySelectorAll("i[data-k]").forEach(i => { const k = +i.dataset.k;
      i.onmouseenter = () => { hoverTick = k; renderMarks(hoverPrev); }; i.onmouseleave = () => { hoverTick = null; renderMarks(hoverPrev); };
      i.onclick = () => { selCut = k; render(); const c = document.querySelector(`.bb-cut[data-k="${k}"]`); if (c) c.closest(".bb-bar").scrollIntoView({ block: "center", behavior: "smooth" }); }; });
  }
  function renderNotes() {
    const out = [];
    if (M.guess) out.push(`<div class="gnote">${STUDIO.icon("alert")}<span><b>This song has no clear beat;</b> the dots are a guess. Check cuts by ear.</span></div>`);
    if (!M.st) out.push(`<div class="gnote">${STUDIO.icon("music")}<span>This song was analysed by an older beat tracker, so the dots cannot show how hard each beat hits.</span><button class="btn" id="bbRegrid">Re-analyse the song</button></div>`);
    if (take) out.push(takeBar());
    $("bbNotes").innerHTML = out.join("");
    if ($("bbRegrid")) $("bbRegrid").onclick = async () => { try { await fetch("/api/setup/run", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ steps: ["song"] }) }); toast("Re-analysing the song; the page reloads when it is done."); setTimeout(function w() { fetch("/api/setup", { cache: "no-store" }).then(r => r.json()).then(j => { if (j && j.state === "running") setTimeout(w, 1500); else { STUDIO.navigating = true; location.reload(); } }); }, 1500); } catch (e) { say("Could not start the analysis: " + e.message, true); } };
    if (take) wireTake();
  }
  function renderCounter(pl) {
    const p = pl || null, el = $("bbCount");
    const j = p ? p.j : -1, bar = M.bars[Math.max(0, j)] || M.bars[0], n = bar ? Math.min(7, bar.n) : 4;
    let line;
    if (p && p.ready) line = `<b>Get ready</b> · ${M.parts[take.part] ? M.parts[take.part].name : "the section"}`;
    else if (p) line = `Playing · <b>bar ${j + 1}</b> of ${M.bars.length} · ${Q(M.parts[partOf(p.t)].name)}`;
    else line = `Bar 1 of ${M.bars.length}` + (selPart != null ? ` · ${Q(M.parts[selPart].name)} selected` : "");
    el.innerHTML = `<div class="l">${line}</div><div class="bb-cs">${Array.from({ length: n }, (_, i) => `<i class="${p && p.beat === i ? (p.ready ? "ready" : "on") : ""}">${i + 1}</i>`).join("")}</div>
<div class="bb-sq">${M.bars.map((b, k) => `<i class="${k === j ? "on" : ""}" style="background:${kcolVar((M.D.kind || [])[b.si])}" title="bar ${k + 1}"></i>`).join("")}</div>`;
  }
  function renderLeft() {
    const pv = $("bbPv"), cv = $("cv");
    if (cv && cv.parentElement !== pv) pv.insertBefore(cv, pv.firstChild);
    const d = tapDelay(); $("bbDelay").className = "bb-delay" + (d == null ? " need" : "");
    $("bbDelay").innerHTML = d == null ? `Tap delay not measured · <a id="bbMeas">Measure</a>` : `Tap delay ${ms(d)} ms · <a id="bbMeas">Measure</a>`;
    $("bbMeas").onclick = () => measure();
    pvText();
  }
  function pvText(t) {
    const el = $("bbPvT"), R = M.R; if (!el) return;
    if (!R.shots.length) { el.textContent = "No shots yet"; return; }
    if (t == null) { el.textContent = `${R.shots.length} shots · hover a shot to see it`; return; }
    const P = positions(R.shots); let i = P.findIndex((p, k) => k < P.length - 1 && t - M.s0 < P[k + 1] - 1e-6); if (i < 0) i = R.shots.length - 1;
    const nx = M.cuts.find(c => c > t + 0.01);
    el.textContent = `Shot ${i + 1} of ${R.shots.length}` + (nx != null ? ` · next cut ${whereTx(nx)}` : " · last shot");
  }
  function renderGrid() {
    const g = $("bbGrid"), R = M.R, BT = M.BT, P = M.P;
    const pr = perRow({ clientWidth: Math.max(160, g.clientWidth - (innerWidth < 1200 ? 0 : 244)) });
    const head = `<div class="bb-head"><span>${M.parts.length} part${M.parts.length > 1 ? "s" : ""} of the song</span>${M.own ? `<a id="bbResetParts">Reset parts</a>` : ""}</div>`;
    const rows = M.parts.map((p, k) => {
      const have = partCuts(p), nsh = R.shots.length ? P.slice(0, -1).filter(q => M.s0 + q >= p.t0 - 0.005 && M.s0 + q < p.t1 - 0.005).length : 0;
      const pats = PATTERNS.map(pat => { const pf = patternFor(p, pat); return { pat, pf, lit: R.shots.length && sameCuts(have, pf.want), dis: pf.min < MIN - 1e-6 }; });
      const lens = R.shots.length ? (() => { const ts = [p.t0, ...have.filter(t => t > p.t0 + 0.005), p.t1], ls = []; for (let i = 1; i < ts.length; i++) ls.push(ts[i] - ts[i - 1]); const a = Math.min(...ls), b = Math.max(...ls); return Math.abs(a - b) < 0.006 ? `${a.toFixed(2)} s` : `${a.toFixed(2)}–${b.toFixed(2)} s`; })() : "";
      const own = R.shots.length && !pats.some(x => x.lit);
      const tempos = (M.G.tempos || []).filter(x => x[0] < p.t1), tA = tempos.length ? tempos[tempos.length - 1] : null, tB = (M.G.tempos || []).filter(x => x[0] <= p.t0).pop();
      const tempoTx = tA && tB && Math.abs(tA[1] - tB[1]) > 0.5 ? ` · ${Math.round(tB[1])} → ${Math.round(tA[1])} BPM` : "";
      const allDis = pats.every(x => x.dis);
      let endTx = "";
      if (k === M.parts.length - 1) { const i = nearest(BT, M.e), lb = BT[i] <= M.e + 1e-6 ? BT[i] : BT[i - 1], o = M.e - lb; if (o > 0.04 && M.e - o - M.s0 >= 4) endTx = `<br><a data-end="${lb}">Ends ${o.toFixed(2)} s after a beat · End on the beat</a>`; }
      const card = `<div class="bb-card${selPart === k ? " sel" : ""}" data-p="${k}"><span class="stripe" style="background:${kcolVar(p.kind)}"></span>
<div class="ti">${Q(p.name)} <span>bars ${p.a + 1}–${p.b}${tempoTx}</span></div>
<div class="bb-chips">${pats.map((x, i) => `<button class="bb-chip${x.lit ? " lit" : ""}" data-pat="${x.pat}" data-p="${k}"${x.dis ? ` disabled title="Shots would be ${x.pf.min.toFixed(2)} s, under the ${MIN} s minimum"` : ` title="${PAT_NAME[x.pat]} (${i + 1})"`}>${glyph(x.pat)}${PAT_NAME[x.pat].replace(" beats", "")}</button>`).join("")}<button class="bb-chip${take && take.part === k ? " lit" : ""}" data-tap="${k}" title="Play this part and tap the cuts in (6)">${glyph("tap")}Tap it</button></div>
<div class="meta">${allDis ? `<span>Too fast for patterns here; tap it or click beats</span><br>` : ""}${R.shots.length ? `${own ? "Your own cuts · " : ""}${nsh} shot${nsh === 1 ? "" : "s"} · ${lens}` : "no shots yet"}${endTx}</div></div>`;
      const boxes = [];
      for (let j = p.a; j < p.b; j++) boxes.push(barHtml(j));
      return `<div class="bb-row" data-p="${k}">${card}<div class="bb-bars" style="max-width:${pr * 168 - 8}px">${boxes.join("")}</div></div>`;
    });
    g.innerHTML = head + rows.join("");
    wireGrid(g);
    loadThumbs();
  }
  function barHtml(j) {
    const b = M.bars[j], BT = M.BT, W = b.n * 40, drop = M.drops.find(t => Math.abs(t - b.t0) < 0.01) != null;
    const dots = [], nums = [], dr = [];
    for (let i = 0; i < b.n; i++) {
      const k = b.b0 + i, t = BT[k]; if (t === undefined) continue;
      const out = t < M.s0 - 0.02 || t > M.e + 0.001;
      const s = M.st ? Math.max(0, Math.min(1, Math.max(M.st.low[k] || 0, M.st.mid[k] || 0, M.st.high[k] || 0) / M.p95)) : 0.375;
      const d = M.st ? 12 + 16 * s : 18, x = 40 * i + 20;
      if (!out) dots.push(`<i class="bb-dot${M.guess ? " guess" : ""}" data-b="${k}" style="left:${x - d / 2}px;top:${20 - d / 2}px;width:${d}px;height:${d}px;opacity:${(0.30 + 0.60 * s).toFixed(2)}"></i>`);
      nums.push(`<span class="${i === 0 ? "one" : ""}" style="left:${40 * i}px">${out ? "" : i + 1}</span>`);
      if (drums && M.st && !out) [M.st.low[k], M.st.mid[k], M.st.high[k]].forEach((v, q) => dr.push(`<i style="left:${x - 7 + q * 5}px;height:${Math.max(1, 10 * (v || 0)).toFixed(1)}px"></i>`));
      if ((snapHalf || M.cuts.some(c => halfOff(c) <= ON && Math.abs(fracBeat(BT, c) - (k + 0.5)) < 0.1)) && t + 0.01 < M.e && BT[k + 1] !== undefined) dots.push(`<i class="bb-hd" style="left:${x + 18.5}px"></i>`);
    }
    const x0 = Math.max(0, Math.min(W, xIn(j, M.s0))), x1 = Math.max(0, Math.min(W, xIn(j, M.e)));
    const hatch = (x0 > 0.5 ? `<i class="bb-hatch" style="left:0;width:${x0}px"></i>` : "") + (x1 < W - 0.5 ? `<i class="bb-hatch" style="left:${x1}px;width:${W - x1}px"></i>` : "");
    const call = drop && !M.cuts.some(c => Math.abs(c - b.t0) <= ON) && M.R.shots.length ? `<span class="bb-call">No cut on the drop · <button data-cuthere="${b.t0}">Cut here</button></span>` : "";
    const isStart = M.parts.some(p => p.a === j);
    const x = j > 0 ? `<span class="x" data-split="${j}" title="${isStart ? "Join this part with the one before" : "Start a new part at this bar"}">${isStart ? "Join with previous" : "✂ Split here"}</span>` : "";
    return `<div class="bb-bar${drop ? " bb-drop" : ""}" data-j="${j}" style="width:${W}px">${call}<div class="bb-lab${drop ? " bb-ldrop" : ""}"><span class="l">bar ${j + 1}${drop ? " · DROP" : ""}</span>${x}</div>
<div class="bb-box"><div class="bb-dots">${hatch}${dots.join("")}</div><div class="bb-nums">${nums.join("")}</div>${drums && M.st ? `<div class="bb-drums">${dr.join("")}</div>` : ""}</div>
<div class="bb-strip">${hatch}${stripHtml(j)}</div><div class="bb-ov"></div></div>`;
  }
  function stripHtml(j) {
    const R = M.R, P = M.P, a = boxT0(j), b = boxT1(j), W = M.bars[j].n * 40, out = [];
    if (!R.shots.length) return `<div class="e">${j === M.parts.find(p => p.a <= j && j < p.b).a ? (SB.PICKED.length ? "Pick a pattern to fill this part from your picks" : `<a href="picks.html">Pick clips first</a>`) : ""}</div>`;
    R.shots.forEach((x, k) => {
      const st = M.s0 + P[k], en = M.s0 + P[k + 1]; if (en <= a + 1e-6 || st >= b - 1e-6) return;
      const xa = Math.max(0, xIn(j, Math.max(st, a))), xb = Math.min(W, xIn(j, Math.min(en, b))); if (xb - xa < 0.5) return;
      const first = st >= a - 1e-6;
      out.push(`<div class="bb-sh" data-k="${k}" style="left:${xa}px;width:${xb - xa}px"><span class="n">${first ? k + 1 : "…" + (k + 1)}</span>${first && xb - xa > 58 ? `<span class="d">${x.dur.toFixed(2)} s</span>` : ""}</div>`);
    });
    return out.join("");
  }
  const TH = {};
  function loadThumbs() {
    const R = M.R;
    R.shots.forEach((x, k) => {
      const key = [x.file, x.in, x.x, x.y, x.scale, x.turn, x.flip].join("|"), set = u => document.querySelectorAll(`.bb-sh[data-k="${k}"]`).forEach(e => e.style.backgroundImage = `url("${u}")`);
      if (TH[key]) { set(TH[key]); return; }
      const img = new Image(); img.onload = () => { TH[key] = img.src; if (M.R.shots[k] === x) set(img.src); }; SB.thumb(img, x);
    });
  }
  // cut lines, rings, diamonds, the end, previews; and the taps of a take
  function renderMarks(pv) {
    if (!M) return;
    document.querySelectorAll(".bb-ov").forEach(o => o.innerHTML = ""); document.querySelectorAll(".bb-lab.taps").forEach(l => l.classList.remove("taps"));
    const ovs = {}; document.querySelectorAll(".bb-bar").forEach(b => ovs[b.dataset.j] = b.querySelector(".bb-ov"));
    const dotsTop = 18 + 1, dotC = dotsTop + 20, boxH = 40 + 13 + (drums && M.st ? 14 : 0) + 2, stripBot = 18 + boxH + 4 + 56;
    const dotSize = k => { const el = document.querySelector(`.bb-dot[data-b="${k}"]`); return el ? el.offsetWidth : 18; };
    const add = (j, html) => { const o = ovs[j]; if (o) o.insertAdjacentHTML("beforeend", html); };
    const gone = new Set((pv && pv.removed) || []);
    const cutsNow = drag ? drag.cuts : M.cuts;
    cutsNow.forEach((t, i) => {
      const k = i + 1, j = boxOf(t), x = xIn(j, t), on = onBeatT(t), hf = !on && halfOff(t) <= ON;
      const cls = `bb-cut${on || hf ? "" : " off"}${selCut === k ? " sel" : ""}${hoverTick === k ? " hl" : ""}${pv && pv.moves && pv.moves.some(m => Math.abs(m.from - t) < 1e-4) || gone.has(k) ? " gone" : ""}`;
      add(j, `<i class="${cls}" data-k="${k}" style="left:${x - 1}px;top:${on || hf ? dotC : dotsTop + 4}px;height:${stripBot - (on || hf ? dotC : dotsTop + 4)}px"></i>`);
      if (on) { const bi = nearest(M.BT, t), jb = boxOf(M.BT[bi]), d = dotSize(bi) + 6; add(jb, `<i class="bb-ring" style="left:${xIn(jb, M.BT[bi]) - d / 2}px;top:${dotC - d / 2}px;width:${d}px;height:${d}px"></i>`); }
      else if (hf) add(j, `<i class="bb-ring" style="left:${x - 6}px;top:${dotC - 6}px;width:12px;height:12px"></i>`);
      else add(j, `<i class="bb-dia bb-hit" data-k="${k}" title="Cut ${k} · ${whereTx(t, true)} · drag to move, click to select" style="left:${x - 4}px;top:${dotsTop + 1}px"></i>`);
      // below the dots: a dot itself adds or removes its cut, so the cut's own handle starts under the dot row
      add(j, `<i class="bb-hit" data-k="${k}" title="Cut ${k} · ${whereTx(t, true)} · drag to move, click to select" style="left:${x - 6}px;top:${dotsTop + 40}px;height:${stripBot - dotsTop - 40}px"></i>`);
    });
    const je = boxOf(M.e - 1e-6), xe = xIn(je, M.e); add(je, `<i class="bb-end" style="left:${xe - 1}px;top:${dotsTop}px;height:${stripBot - dotsTop}px"><span>end ${fmt2(M.e)}</span></i>`);
    if (pv && pv.after) {
      const before = new Set(M.cuts.map(t => t.toFixed(4)));
      pv.after.forEach(t => { if (before.has(t.toFixed(4))) return; const j = boxOf(t), x = xIn(j, t); add(j, `<i class="bb-cut ghost" style="left:${x - 1}px;top:${dotC}px;height:${stripBot - dotC}px"></i>`); });
      (pv.moves || []).forEach(m => { const j = boxOf(m.to), xa = xIn(j, m.from), xb = xIn(j, m.to), l = Math.max(0, Math.min(xa, xb)), w = Math.abs(xb - xa), d = m.to - m.from;
        if (w > 2) add(j, `<i class="bb-arrow ${d > 0 ? "r" : "l"}" style="left:${l}px;width:${w}px;top:${dotsTop + 5}px"><span>${ms(Math.abs(d))} ms ${d > 0 ? "later" : "earlier"}</span></i>`); });
      if (pv.after.length !== M.cuts.length || (pv.moves && pv.moves.length)) M.cuts.forEach((t, i) => { if (!pv.after.some(a => Math.abs(a - t) < 1e-4)) { const el = document.querySelector(`.bb-cut[data-k="${i + 1}"]`); if (el) el.classList.add("gone"); } });
    }
    if (take) tapsOf(take).forEach(x => { const j = boxOf(x.t), xx = xIn(j, x.t), lab = document.querySelector(`.bb-bar[data-j="${j}"] .bb-lab`); if (lab) lab.classList.add("taps");
      add(j, `<i class="bb-tap ${x.ignored ? "ig" : x.on ? "on" : "ex"}" style="left:${xx - 5}px;top:${dotsTop - 17}px" title="${x.ignored ? "too close to the tap before" : x.on ? "on the beat" : `${ms(Math.abs(x.off))} ms ${x.off > 0 ? "after" : "before"} the beat`}"></i>`); });
    wireMarks();
  }
  function preview(pv) { hoverPrev = pv && pv.ok ? pv : null; renderMarks(hoverPrev); renderMeter(hoverPrev ? hoverPrev.after : null);
    if (pv) say(pv.ok ? [pv.text, ...(pv.notes || [])].filter(Boolean).join(" · ") : pv.why, pv.bad); else say(""); }
  function renderBottom() {
    const R = M.R, el = $("sum"); if (!el) return;
    const sh = R.shots.length ? Math.min(...R.shots.map(x => x.dur)) : 0;
    el.textContent = R.shots.length ? ` ${R.shots.length} shots · ${M.T.toFixed(2)} s · shortest ${sh.toFixed(2)} s` : ` no shots · ${M.T.toFixed(2)} s`;
    if (!$("bbStat")) { const s = document.createElement("span"); s.id = "bbStat"; el.parentElement.appendChild(s); }
  }
  function renderSub() {
    const u0 = fracBeat(M.BT, M.s0), u1 = fracBeat(M.BT, M.e), beats = u1 - u0, bars = Math.floor(beats / 4 + 1e-6), rem = beats - bars * 4;
    $("songname").innerHTML = `<b style="color:var(--tx);font-weight:600">${Q(M.D.song || "")}</b> · ${Math.round(M.G.bpm * 100) / 100} BPM · reel ${fmt2(M.s0)}–${fmt2(M.e)} · ${M.T.toFixed(2)} s = ${bars} bars${rem > 0.05 ? ` + ${rem.toFixed(1)} beats` : ""} · ${M.R.shots.length} shots`;
  }
  function render() {
    if (!active || !SB) return;
    M = model();
    if (selPart != null && selPart >= M.parts.length) selPart = null;
    if (selCut != null && (selCut < 1 || selCut > M.cuts.length)) selCut = null;
    renderSub(); renderTools(); renderNotes(); renderCounter(); renderLeft(); renderGrid(); renderMarks(hoverPrev); renderMeter(); renderBottom();
  }

  // ---- wiring the board
  function tPoint(e) {   // the song time under the pointer (on the nearest bar box), and that box
    let best = null, bd = Infinity;
    document.querySelectorAll(".bb-bar").forEach(el => { const r = el.getBoundingClientRect(), dy = e.clientY < r.top ? r.top - e.clientY : e.clientY > r.bottom ? e.clientY - r.bottom : 0, dx = e.clientX < r.left ? r.left - e.clientX : e.clientX > r.right ? e.clientX - r.right : 0, d = dy * 4 + dx; if (d < bd) { bd = d; best = { el, r }; } });
    if (!best) return null; const j = +best.el.dataset.j, u = (e.clientX - best.r.left - 20) / 40 + M.bars[j].b0;
    return { j, u, t: timeAt(M.BT, u) };
  }
  function wireGrid(g) {
    if ($("bbResetParts")) $("bbResetParts").onclick = () => setParts(null);
    g.querySelectorAll(".bb-card").forEach(c => c.onclick = e => { if (e.target.closest("button,a")) return; selPart = selPart === +c.dataset.p ? null : +c.dataset.p; render(); });
    g.querySelectorAll(".bb-chip[data-pat]").forEach(b => {
      const k = +b.dataset.p, pat = b.dataset.pat;
      b.onmouseenter = () => { const pl = planPattern(k, pat); preview(pl.ok ? pl : Object.assign({}, pl, { ok: false })); b.classList.toggle("no", !pl.ok); if (!pl.ok && pl.bad) b.title = pl.why; };
      b.onmouseleave = () => { preview(null); b.classList.remove("no"); };
      b.onclick = () => { selPart = k; apply(planPattern(k, pat)); };
    });
    g.querySelectorAll("[data-tap]").forEach(b => b.onclick = () => { selPart = +b.dataset.tap; startTake(selPart); });
    g.querySelectorAll("[data-end]").forEach(a => a.onclick = () => { const t = +a.dataset.end; SB.setLen(t - M.s0, true); undo = []; redo = []; toast(`The reel now ends on the beat at ${fmt2(t)}`); });   // a section edit, like Song section's End buttons (not on the board's undo)
    g.querySelectorAll("[data-cuthere]").forEach(b => b.onclick = e => { e.stopPropagation(); apply(planSplit(+b.dataset.cuthere)); });
    g.querySelectorAll("[data-split]").forEach(x => x.onclick = e => { e.stopPropagation(); splitJoin(+x.dataset.split); });
    g.querySelectorAll(".bb-dot").forEach(d => {
      const k = +d.dataset.b, t = M.BT[k];
      d.onmouseenter = e => { const w = where(t), hits = M.st ? [["kick", M.st.low[k]], ["clap", M.st.mid[k]], ["hat", M.st.high[k]]].filter(x => (x[1] || 0) >= 0.4).map(x => x[0]) : [];
        const c = M.cuts.findIndex(c => Math.abs(c - t) <= ON);
        tip(e, `Bar ${w.bar}, beat ${Math.round(w.beat)} · ${fmt2(t)}${hits.length ? " · hard hit: " + hits.join(" + ") : ""}${c >= 0 ? ` · cut ${c + 1}: click to remove` : " · click to cut here"}`);
        const pl = c >= 0 ? planJoin(c + 1) : planSplit(t); if (pl.ok) { pl.removed = c >= 0 ? [c + 1] : []; preview(pl); } else say(pl.why); };
      d.onmousemove = e => { const el = $("bbTip"); if (el) { el.style.left = Math.min(innerWidth - el.offsetWidth - 8, e.clientX + 12) + "px"; el.style.top = (e.clientY + 16) + "px"; } };
      d.onmouseleave = () => { tip(); preview(null); };
      d.onpointerdown = e => { const c = M.cuts.findIndex(c => Math.abs(c - t) <= ON); if (c >= 0) startDrag(e, c + 1, d); };
      d.onclick = () => { if (drag && drag.moved) return; tip(); const c = M.cuts.findIndex(c => Math.abs(c - t) <= ON); apply(c >= 0 ? planJoin(c + 1) : planSplit(t)); };
    });
    g.querySelectorAll(".bb-sh").forEach(s => {
      const k = +s.dataset.k;
      s.onmouseenter = () => { if (SB.playing) return; const P = M.P, a = M.s0 + P[k], b = M.s0 + P[k + 1], wa = where(a), wb = where(b);
        say(`Shot ${k + 1} · ${M.R.shots[k].file} · bar ${wa.bar} beat ${wa.beat.toFixed(1)} → bar ${wb.bar} beat ${wb.beat.toFixed(1)} · ${(b - a).toFixed(2)} s`); hoverPlay(k); };
      s.onmouseleave = () => { hoverPlay(null); say(""); };
      s.onclick = () => { SB.selectShot(k); };
    });
  }
  function wireMarks() {
    document.querySelectorAll(".bb-hit").forEach(h => { const k = +h.dataset.k;
      h.onpointerdown = e => startDrag(e, k, h);
      h.onclick = () => { if (drag && drag.moved) return; selCut = selCut === k ? null : k; renderMarks(hoverPrev); say(selCut ? `Cut ${k} selected · ← → move it a beat (Shift ½ beat, Alt 10 ms) · Delete removes it` : ""); };
    });
  }
  function startDrag(e, k, el) {
    if (e.button !== 0) return; const t0 = M.cuts[k - 1];
    drag = { k, x0: e.clientX, moved: false, cuts: M.cuts.slice(), t0 };
    const mv = ev => {
      if (!drag) return; if (!drag.moved && Math.abs(ev.clientX - drag.x0) < 4) return; drag.moved = true;
      const p = tPoint(ev); if (!p) return;
      let t = ev.altKey ? p.t : timeAt(M.BT, snapHalf ? Math.round(p.u * 2) / 2 : Math.round(p.u));
      const lo = (k > 1 ? M.cuts[k - 2] : M.s0) + MIN, hi = (k < M.cuts.length ? M.cuts[k] : M.e) - MIN;
      t = Math.max(lo, Math.min(hi, t)); drag.cuts[k - 1] = t; drag.t = t;
      tip(ev, `${whereTx(t)}${ev.altKey ? "" : " · Alt: move freely"}`); renderMarks(null); renderMeter(drag.cuts);
    };
    const up = () => { removeEventListener("pointermove", mv); removeEventListener("pointerup", up); tip();
      const d = drag; setTimeout(() => { drag = null; }, 0);
      if (d && d.moved && d.t != null && Math.abs(d.t - d.t0) > 1e-4) { drag = null; apply(planMove(k, d.t)); }
      else if (d && d.moved) { drag = null; renderMarks(hoverPrev); renderMeter(); } };
    addEventListener("pointermove", mv); addEventListener("pointerup", up);
  }
  function setParts(starts) {
    let o = {}; try { o = JSON.parse(LS.get("beat_parts") || "{}") || {}; } catch (e) {}
    if (starts) o[M.pkey] = starts; else delete o[M.pkey];
    LS.set("beat_parts", JSON.stringify(o)); render();
  }
  function splitJoin(j) {
    const st = M.parts.map(p => p.a);
    const ns = st.includes(j) ? st.filter(a => a !== j) : [...st, j].sort((a, b) => a - b);
    setParts(ns.map(a => a + 1)); toast(st.includes(j) ? `Joined the part at bar ${j + 1} with the one before` : `New part from bar ${j + 1}`);
  }

  // ---- the preview: hover a shot to play it (muted); while playing, the reel
  let hovRaf = 0;
  function hoverPlay(k) {
    cancelAnimationFrame(hovRaf); hoverShot = k;
    document.querySelectorAll(".bb-sh.hov").forEach(e => e.classList.remove("hov"));
    const P = SB.player();
    if (k == null || !P) { if (P && !SB.playing) { P.pause(); SB.drawIdle(); } pvText(); return; }
    document.querySelectorAll(`.bb-sh[data-k="${k}"]`).forEach(e => e.classList.add("hov"));
    const st = M.P[k], d = M.R.shots[k].dur, t0 = performance.now();
    const loop = () => { if (hoverShot !== k || SB.playing) return; const t = st + ((performance.now() - t0) / 1000) % d; P.frame(t, true); hovRaf = requestAnimationFrame(loop); };
    pvText(M.s0 + st); $("bbPvT").textContent = `Shot ${k + 1} of ${M.R.shots.length} · ${d.toFixed(2)} s · ${M.R.shots[k].file}`; loop();
  }

  // ---- playback: counter, playhead, current bar, clicks
  let lastBeat = -1, lastJ = -1;
  function tick(p) {
    if (!active || !M) return;
    const BT = M.BT, bi = nearest(BT, p), b = BT[bi] <= p + 0.01 ? bi : bi - 1;
    const j = Math.max(0, Math.min(M.bars.length - 1, boxOf(Math.max(p, M.s0 - 0.001)))), bar = M.bars[j];
    const ready = take && take.running && take.part != null && p < take.from - 0.01;
    const beatIn = Math.max(0, Math.min(bar.n - 1, b - bar.b0));
    if (b !== lastBeat || j !== lastJ) {
      renderCounter({ j, beat: p >= M.s0 - 0.5 * M.beat || ready ? (ready ? ((b - nearest(BT, take.from)) % 4 + 4) % 4 : beatIn) : -1, t: Math.max(p, M.s0), ready });
      document.querySelectorAll(".bb-bar.now").forEach(e => e.classList.remove("now"));
      const be = document.querySelector(`.bb-bar[data-j="${j}"]`); if (be && p >= M.s0 - 0.05) be.classList.add("now");
      if (!reduceMotion()) { const d = document.querySelector(`.bb-dot[data-b="${b}"]`); if (d) { d.classList.add("beat"); setTimeout(() => d.classList.remove("beat"), 100); } }
      if (be && j !== lastJ && !userScrolled) { const r = be.getBoundingClientRect(); if (r.top < 70 || r.bottom > innerHeight - 50) { autoScrolling = true; be.scrollIntoView({ block: "center", behavior: "smooth" }); setTimeout(() => autoScrolling = false, 700); } }
      lastBeat = b; lastJ = j; if (!take || !take.running) pvText(p);
    }
    let ph = $("bbPh"); const ov = document.querySelector(`.bb-bar[data-j="${j}"] .bb-ov`);
    if (ov && p >= M.s0 - 0.001 && p <= M.e) { if (!ph) { ph = document.createElement("i"); ph.id = "bbPh"; ph.className = "bb-ph"; } if (ph.parentElement !== ov) ov.appendChild(ph);
      const boxH = 40 + 13 + (drums && M.st ? 14 : 0) + 2; ph.style.left = (xIn(j, p) - 1) + "px"; ph.style.top = "19px"; ph.style.height = (boxH + 60) + "px"; }
    else if (ph) ph.remove();
    if (take && take.running && p >= take.to - 0.005) { SB.stopAll(); }
  }
  function onPlay() { userScrolled = false; lastBeat = -1; lastJ = -1; scheduleClicks(); if (active) renderTools(); }
  function onStop() { clicks.forEach(o => { try { o.stop(); } catch (e) {} }); clicks = []; const ph = $("bbPh"); if (ph) ph.remove();
    document.querySelectorAll(".bb-bar.now").forEach(e => e.classList.remove("now"));
    if (take && take.running) { take.running = false; if (active) { renderNotes(); renderMarks(hoverPrev); } }
    if (active && M) { renderCounter(); renderTools(); pvText(); } }
  function beep(at, one, gain) {
    const AC = SB.AC, o = AC.createOscillator(), g = AC.createGain();
    o.frequency.value = one ? 1760 : 1100; g.gain.setValueAtTime(0, at); g.gain.linearRampToValueAtTime(gain * (one ? 1 : 0.6), at + 0.002); g.gain.exponentialRampToValueAtTime(0.0001, at + 0.015);
    o.connect(g); g.connect(AC.destination); o.start(at); o.stop(at + 0.02); clicks.push(o);
  }
  // clicks at the beats' song times on the audio clock (the song plays song time t at t0ctx + t)
  function scheduleClicks() {
    clicks.forEach(o => { try { o.stop(); } catch (e) {} }); clicks = [];
    if (!SB.playing || !M) return;
    const AC = SB.AC, t0 = SB.t0ctx, now = AC.currentTime, until = SB.stopAt != null ? SB.stopAt : SB.pos() + 60, bp = M.G.bar_pos || [];
    const countIn = take && take.running && take.part != null ? take.from : -Infinity;
    for (let i = 0; i < M.BT.length; i++) { const t = M.BT[i], at = t0 + t; if (at < now + 0.005 || t > until + 0.01) continue;
      if (clickOn || t < countIn - 0.01) beep(at, bp[i] === 0, 0.35); if (clicks.length > 400) break; }
  }
  function playToggle() { if (SB.playing) { SB.stopAll(); return; } take = take && !take.running && take.taps.length ? take : null; SB.playFrom(M.s0, "shots", M.e); }

  // ---- tap to cut
  function tapsOf(tk) { return snapTaps(tk.taps, M.BT, { snap: tk.snap }); }
  function startTake(k) {
    if (tapDelay() == null && !skipMeasure) { measure(true, () => startTake(k)); return; }
    hoverPlay(null);
    let from, to, part = k;
    if (k == null && SB.playing) { from = SB.pos(); to = M.e; part = null; take = { part, from, to, taps: [], snap: take ? take.snap !== false : true, running: true }; render(); return; }
    if (k == null) { from = M.s0; to = M.e; } else { from = M.parts[k].t0; to = M.parts[k].t1; }
    take = { part: k == null ? -1 : k, from, to, taps: [], snap: take ? take.snap !== false : true, running: false };
    run(from - 4 * M.beat, to);   // a bar of count-in, with clicks
  }
  // play for a take: playFrom stops what plays first (onStop), so the take runs from here on
  function run(t, until) { SB.playFrom(t, "shots", until); take.running = true; scheduleClicks(); render(); }
  function tapKey(e, button) {
    if (!SB.playing) { startTake(selPart); return; }
    if (!take || !take.running) { startTake(null); return; }
    const now = SB.pos();
    if (e && e.repeat) return;
    if (now - lastKey < KEY_GAP) return; lastKey = now;
    const t = now - (tapDelay() || 0);
    if (t < take.from - 0.25 || t > take.to + 0.05) return;
    take.taps.push(t); renderMarks(hoverPrev); renderNotes();
  }
  function takeBar() {
    const x = tapsOf(take), kept = x.filter(y => !y.ignored), on = kept.filter(y => y.on), ex = kept.filter(y => !y.on), ig = x.filter(y => y.ignored);
    const ks = [...new Set(kept.map(y => partOf(y.t)))], rng = ks.length ? `bars ${M.parts[Math.min(...ks)].a + 1}–${M.parts[Math.max(...ks)].b}` : "";
    const repl = ks.reduce((n, k) => n + partCuts(M.parts[k]).filter(t => t > M.parts[k].t0 + 0.005).length, 0);
    const exTx = ex.length ? ` (${ex.slice(0, 2).map(y => whereTx(y.raw, true)).join("; ")}${ex.length > 2 ? "; …" : ""})` : "";
    const state = take.running ? (SB.pos() < take.from ? "<b>Get ready</b> · " : "<b>Recording</b> · ") : "";
    return `<div class="bb-take" id="bbTake"><span class="t">${state}${kept.length ? `<b>${kept.length} tap${kept.length > 1 ? "s" : ""}</b> in ${rng} → replace ${repl} cut${repl === 1 ? "" : "s"} · ${on.length} on a beat, ${ex.length} exact${exTx}${ig.length ? ` · ${ig.length} too close` : ""}` : `Tap <kbd>T</kbd> (or click the preview) on each cut you want while the music plays${take.part != null && take.part >= 0 ? ` · ${Q(M.parts[take.part].name)}, bars ${M.parts[take.part].a + 1}–${M.parts[take.part].b}` : ""}`}</span>
<label title="Taps within 80 ms of a beat go onto it"><input type="checkbox" id="bbTSnap"${take.snap !== false ? " checked" : ""}>Snap to beats</label>
<button class="btn" id="bbRetake">Retake <kbd>R</kbd></button><button class="btn" id="bbTDis">Discard</button><button class="btn primary" id="bbTUse"${kept.length && !take.running ? "" : " disabled"}>Use taps</button></div>`;
  }
  function wireTake() {
    $("bbTSnap").onchange = e => { take.snap = e.target.checked; renderNotes(); renderMarks(hoverPrev); };
    $("bbRetake").onclick = retake; $("bbTDis").onclick = () => { if (SB.playing) SB.stopAll(); take = null; render(); };
    const u = $("bbTUse"); u.onmouseenter = () => preview(planTake()); u.onmouseleave = () => preview(null);
    u.onclick = () => { const pl = planTake(); if (apply(pl)) { take = null; render(); } };
  }
  function retake() { if (!take) return; take.taps = []; if (SB.playing) SB.stopAll(); run(take.from - 4 * M.beat, take.to); }

  // ---- tap delay: 16 clicks at the song's tempo; the delay is the median of (tap - click) over the last 12
  function measure(first, then) {
    const old = $("bbPop"); if (old) old.remove();
    const el = document.createElement("div"); el.id = "bbPop";
    el.innerHTML = `<div class="bx"><h3>Measure your tap delay</h3><p>${first ? "Before your first take: everyone taps a little late, and the Studio takes that off your taps. " : ""}Press <b>Start</b>, then tap <kbd>T</kbd> (or the button) with the clicks. 16 clicks.</p>
<div class="big" id="bbMv">–</div><div id="bbMm" class="bb-hint" style="text-align:center;min-height:18px"></div>
<div class="row2"><button class="btn" id="bbMSkip">${first ? "Skip" : "Close"}</button><button class="btn" id="bbMTap" disabled>Tap</button><button class="btn primary" id="bbMGo">Start</button></div></div>`;
    document.body.appendChild(el);
    const AC = SB.AC, per = 60 / (M.G.bpm || 120), N = 16; let t0 = 0, taps = [], osc = [], done = false;
    const close = () => { osc.forEach(o => { try { o.stop(); } catch (e) {} }); el.remove(); removeEventListener("keydown", key, true); };
    const tap = () => { if (!t0) return; const t = AC.currentTime - (AC.outputLatency || 0); if (taps.length && t - taps[taps.length - 1] < KEY_GAP) return; taps.push(t); $("bbMv").textContent = `${taps.length} / ${N}`; };
    const key = e => { if (e.key === "t" || e.key === "T" || e.key === " ") { e.preventDefault(); e.stopPropagation(); if (!e.repeat) tap(); } else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); } };
    addEventListener("keydown", key, true);
    $("bbMSkip").onclick = () => { if (first) { skipMeasure = true; close(); if (then) then(); } else close(); };
    $("bbMTap").onclick = tap;
    $("bbMGo").onclick = () => {
      AC.resume(); taps = []; done = false; t0 = AC.currentTime + 0.6; osc.forEach(o => { try { o.stop(); } catch (e) {} }); osc = [];
      for (let i = 0; i < N; i++) { const at = t0 + i * per, o = AC.createOscillator(), g = AC.createGain(); o.frequency.value = i % 4 ? 1100 : 1760; g.gain.setValueAtTime(0, at); g.gain.linearRampToValueAtTime(0.4, at + 0.002); g.gain.exponentialRampToValueAtTime(0.0001, at + 0.015); o.connect(g); g.connect(AC.destination); o.start(at); o.stop(at + 0.02); osc.push(o); }
      $("bbMTap").disabled = false; $("bbMv").textContent = `0 / ${N}`; $("bbMm").textContent = "Tap with the clicks"; $("bbMGo").textContent = "Again";
      setTimeout(() => { if (done || !el.isConnected) return; done = true; const r = tapDelayFrom(taps, Array.from({ length: N }, (_, i) => t0 + i * per), per);
        if (r.ok) { LS.set("beat_tap_delay", r.delay.toFixed(4)); $("bbMv").textContent = `${ms(r.delay)} ms`; $("bbMm").textContent = `Saved: your taps come ${ms(r.delay)} ms after the beat (spread ${ms(r.mad)} ms).`; $("bbMSkip").textContent = then ? "Continue" : "Close"; $("bbMSkip").onclick = () => { close(); if (then) then(); else render(); }; render(); }
        else { $("bbMv").innerHTML = `<span class="bad">${Q(r.why)}</span>`; $("bbMm").textContent = ""; } }, (0.6 + N * per + 0.6) * 1000);
    };
  }

  // ---- keys (Count & cut only; the page's own keys stay for Song section)
  function onKey(e) {
    if (!active || $("bbPop")) return;
    const tg = e.target; if (tg && tg.closest && (/^(INPUT|SELECT|TEXTAREA)$/.test(tg.tagName) || tg.isContentEditable || tg.closest("#studioPop,#studioConflict"))) return;
    const k = e.key, ctrl = e.ctrlKey || e.metaKey;
    if (ctrl && (k === "z" || k === "Z") && !e.shiftKey) { e.preventDefault(); restore(undo, redo); return; }
    if (ctrl && (k === "y" || k === "Y" || ((k === "z" || k === "Z") && e.shiftKey))) { e.preventDefault(); restore(redo, undo); return; }
    if (ctrl || e.altKey && !/Arrow/.test(k)) return;
    if (k === " ") { e.preventDefault(); if (SB.playing) SB.stopAll(); else playToggle(); }
    else if (k === "t" || k === "T") { e.preventDefault(); if (e.repeat) return; tapKey(e); }
    else if (k === "r" || k === "R") { e.preventDefault(); if (take) retake(); else SB.playFrom(M.s0 - 2, "shots", M.e); }
    else if (k === "ArrowUp" || k === "ArrowDown") { e.preventDefault(); const n = M.parts.length; selPart = selPart == null ? (k === "ArrowUp" ? n - 1 : 0) : (selPart + (k === "ArrowUp" ? -1 : 1) + n) % n; render();
      const c = document.querySelector(`.bb-row[data-p="${selPart}"]`); if (c) c.scrollIntoView({ block: "nearest", behavior: "smooth" }); }
    else if (/^[1-6]$/.test(k) && selPart != null) { e.preventDefault(); if (k === "6") startTake(selPart); else apply(planPattern(selPart, PATTERNS[+k - 1])); }
    else if (k === "s" || k === "S") { e.preventDefault(); snapHalf = e.shiftKey; apply(planSnap(snapHalf)); }
    else if ((k === "ArrowLeft" || k === "ArrowRight") && selCut != null) { e.preventDefault();
      const t = M.cuts[selCut - 1], dir = k === "ArrowLeft" ? -1 : 1;
      let nt; if (e.altKey) nt = t + dir * 0.01; else { const step = e.shiftKey ? 0.5 : 1, u = fracBeat(M.BT, t), g = Math.round(u / step) * step; nt = timeAt(M.BT, Math.abs(u - g) < 0.02 ? g + dir * step : (dir > 0 ? Math.ceil(u / step) : Math.floor(u / step)) * step); }
      apply(planMove(selCut, nt)); }
    else if ((k === "Delete" || k === "Backspace") && selCut != null) { e.preventDefault(); const c = selCut; selCut = null; apply(planJoin(c)); }
    else if (k === "d" || k === "D") { if (M.st) { drums = !drums; LS.set("beat_drums", drums ? "1" : "0"); render(); } }
    else if (k === "Escape") { if (drag) { drag = null; renderMarks(hoverPrev); renderMeter(); } else if (SB.playing) SB.stopAll(); else if (selCut != null || selPart != null) { selCut = null; selPart = null; render(); } }
  }

  // ---- the view switch and mounting
  function setView(v, keep) {
    active = v === "cut" && !!SB;
    $("secView").hidden = active; $("cutView").hidden = !active;
    const pv = document.querySelector(".top .pv"); if (pv) pv.style.display = active ? "none" : "";
    document.querySelectorAll("#bbSw button").forEach(b => b.classList.toggle("on", b.dataset.v === v));
    if (!keep) sessionStorage.setItem(viewKey, v);
    if (!active) { const cv = $("cv"), home = document.querySelector(".top .pv"); if (cv && home && cv.parentElement !== home) home.insertBefore(cv, home.firstChild);
      $("songname").textContent = SB ? SB.D.song || "" : ""; if (SB && !keep) SB.render(); return; }
    if (SB.playing) SB.stopAll();
    render();
  }
  function mount(sb) {
    SB = sb;
    const st = document.createElement("style"); st.textContent = CSS; document.head.appendChild(st);
    const tools = document.querySelector(".ph .tools");
    const sw = document.createElement("div"); sw.id = "bbSw"; sw.innerHTML = `<button data-v="sec">Song section</button><button data-v="cut">Count &amp; cut</button>`; tools.appendChild(sw);
    sw.querySelectorAll("button").forEach(b => b.onclick = () => setView(b.dataset.v));
    const cv = document.createElement("div"); cv.id = "cutView"; cv.hidden = true;
    cv.innerHTML = `<div class="help" hidden><b>Count &amp; cut.</b> Each dot is a beat: count along, 1 2 3 4, one box per bar. A bigger, darker dot is a harder hit. The pictures under the dots are your shots, and each accent line is a cut: solid with a ring when it is on the beat, dashed with a diamond when it is off it.<br>
<b>Pattern</b>: one click per part of the song puts its cuts every beat, every 2 beats, every bar, every 2 bars, or speeds up (build-up). Hover first to see the result. <b>Click a dot</b> to cut on that beat, or click a dot with a cut to remove it; <b>drag a cut</b> along the beats. <b>Snap</b> moves every cut onto its nearest beat. <b>Tap</b>: play a part and tap <kbd>T</kbd> on each cut you want.<br>
<b>Keys</b>: <kbd>Space</kbd> play/stop &middot; <kbd>R</kbd> play with run-up (Retake during a take) &middot; <kbd>T</kbd> tap &middot; <kbd>&uarr;</kbd><kbd>&darr;</kbd> select a part &middot; <kbd>1</kbd>&ndash;<kbd>6</kbd> its pattern (6 taps it) &middot; <kbd>S</kbd> snap to the beat, <kbd>Shift</kbd>+<kbd>S</kbd> to the ½ beat &middot; <kbd>&larr;</kbd><kbd>&rarr;</kbd> move the selected cut a beat (<kbd>Shift</kbd> ½ beat, <kbd>Alt</kbd> 10 ms) &middot; <kbd>Delete</kbd> remove it &middot; <kbd>Ctrl</kbd>+<kbd>Z</kbd> undo, <kbd>Ctrl</kbd>+<kbd>Y</kbd> redo &middot; <kbd>D</kbd> drum lanes &middot; <kbd>Esc</kbd> stop, deselect</div>
<div class="bb-tools" id="bbTools"></div><div class="bb-notes" id="bbNotes"></div>
<div class="bb-main"><div class="bb-left"><div class="bb-count" id="bbCount"></div><div class="bb-pv" id="bbPv"><div class="ov" id="bbPvT"></div></div><div class="bb-delay" id="bbDelay"></div></div>
<div class="bb-grid" id="bbGrid"></div></div>`;
    const reelH = [...document.querySelectorAll("#sbbody > h2")].find(h => /Reel/.test(h.textContent));
    document.getElementById("sbbody").insertBefore(cv, reelH);
    $("bbPv").onclick = () => { if (take && take.running) tapKey(null, true); };
    if (sessionStorage.getItem("studio_help") === "1") cv.querySelectorAll(".help").forEach(h => h.hidden = false);
    addEventListener("keydown", onKey);
    addEventListener("wheel", () => { if (SB.playing) userScrolled = true; }, { passive: true });
    addEventListener("resize", () => { if (active) { clearTimeout(mount.rz); mount.rz = setTimeout(render, 120); } });
    addEventListener("studio-theme", () => { if (active) render(); });
    const want = sessionStorage.getItem(viewKey) || (SB.REEL.shots.length ? "cut" : "sec");
    setView(want, true);
  }
  // the section start moved under the cuts (Song section): say what that did to them
  function slid() {
    if (!SB || !SB.REEL.shots.length) return; const m = model(), n = m.cuts.filter(t => Math.abs(offBeat(m.BT, t)) <= ON).length;
    if (n < m.cuts.length) toast(`The music slid under your cuts: ${n} of ${m.cuts.length} now on the beat.`, false, ["Snap them", () => { setView("cut"); apply(planSnap(false)); }]);
  }
  function external() { undo = []; redo = []; take = null; }
  root.BB = { mount, render: () => render(), tick, onPlay, onStop, active: () => active, slid, external, PURE,
    _test: { tapAt: t => { if (!take) return false; take.taps.push(t); renderMarks(hoverPrev); renderNotes(); return true; }, take: () => take, plan: { pattern: planPattern, snap: planSnap, split: planSplit, join: planJoin, move: planMove, take: planTake }, apply, model: () => M, undo: () => restore(undo, redo), redo: () => restore(redo, undo), startTake: k => startTake(k), setTake: o => { take = o; render(); }, view: setView } };
})(typeof window !== "undefined" ? window : globalThis);
